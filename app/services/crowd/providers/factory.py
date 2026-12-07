"""
Module: app.services.crowd.providers.factory
Purpose: Provider registry, bounded retry executor, and multi-LLM fallback orchestration.
         Handles primary (Gemini) -> fallback (Groq -> NVIDIA) -> deterministic fallback.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncGenerator, Dict, List, Optional, Tuple

from app.core.config import settings
from app.services.crowd.providers.base import BaseLLMProvider
from app.services.crowd.providers.gemini_provider import GeminiProvider
from app.services.crowd.providers.groq_provider import GroqProvider
from app.services.crowd.providers.nvidia_provider import NvidiaProvider

logger = logging.getLogger("uvicorn.error")

# Regex patterns for sanitizing sensitive credentials from logs and error messages
_RE_KEY_PARAM = re.compile(r"([?&](?:key|api_key|token)=)[^&]+", re.IGNORECASE)
_RE_BEARER = re.compile(r"(Bearer\s+)[A-Za-z0-9\._\-]{10,}", re.IGNORECASE)
_RE_GEMINI_KEY = re.compile(r"AIza[0-9A-Za-z\-_]{35}")
_RE_GROQ_KEY = re.compile(r"gsk_[0-9A-Za-z]{20,}")
_RE_NVIDIA_KEY = re.compile(r"nvapi-[0-9A-Za-z\-_]{20,}")


def sanitize_error_message(message: str) -> str:
    """Sanitize any API keys, tokens, or bearer headers from error strings."""
    if not message:
        return ""
    sanitized = _RE_KEY_PARAM.sub(r"\1[REDACTED]", message)
    sanitized = _RE_BEARER.sub(r"\1[REDACTED]", sanitized)
    sanitized = _RE_GEMINI_KEY.sub("[REDACTED_GEMINI_KEY]", sanitized)
    sanitized = _RE_GROQ_KEY.sub("[REDACTED_GROQ_KEY]", sanitized)
    sanitized = _RE_NVIDIA_KEY.sub("[REDACTED_NVIDIA_KEY]", sanitized)
    return sanitized


class MultiLLMOrchestrator:
    """
    Manages provider execution with bounded exponential backoff retries
    and sequential fallback over configured providers.
    """

    def __init__(
        self,
        primary_provider: Optional[str] = None,
        fallback_providers: Optional[List[str]] = None,
        max_retries_per_provider: Optional[int] = None,
        providers: Optional[Dict[str, BaseLLMProvider]] = None,
    ):
        self.primary_name = (primary_provider or settings.PRIMARY_LLM_PROVIDER or "gemini").lower()
        if fallback_providers is not None:
            self.fallback_names = [f.strip().lower() for f in fallback_providers]
        else:
            raw_fallbacks = settings.FALLBACK_LLM_PROVIDERS or "groq,nvidia"
            self.fallback_names = [f.strip().lower() for f in raw_fallbacks.split(",") if f.strip()]

        self.max_retries = (
            max_retries_per_provider
            if max_retries_per_provider is not None
            else getattr(settings, "CROWD_RETRY_ATTEMPTS", 3)
        )
        self._provider_registry: Dict[str, BaseLLMProvider] = providers if providers is not None else {
            "gemini": GeminiProvider(),
            "groq": GroqProvider(),
            "nvidia": NvidiaProvider(),
        }

    def register_provider(self, name: str, provider: BaseLLMProvider) -> None:
        """Register or override a provider implementation."""
        self._provider_registry[name.lower()] = provider

    def get_provider(self, name: str) -> Optional[BaseLLMProvider]:
        return self._provider_registry.get(name.lower())

    def get_provider_chain(self) -> List[BaseLLMProvider]:
        """Ordered list of providers starting with primary, followed by fallbacks."""
        chain: List[BaseLLMProvider] = []
        primary = self.get_provider(self.primary_name)
        if primary:
            chain.append(primary)

        for name in self.fallback_names:
            if name != self.primary_name:
                provider = self.get_provider(name)
                if provider and provider not in chain:
                    chain.append(provider)

        return chain

    @staticmethod
    def is_non_retryable_error(exc: Exception) -> bool:
        """
        Identify errors that must NOT be retried (e.g. 401/403 Auth, 422 Invalid Payload).
        Immediately transitions to fallback instead of burning retries.
        """
        msg = str(exc).lower()
        non_retryable_indicators = [
            "401",
            "403",
            "422",
            "unauthorized",
            "unauthenticated",
            "forbidden",
            "permission_denied",
            "invalid api key",
            "invalid_api_key",
            "api key not valid",
            "key not valid",
            "unprocessable",
            "invalid argument",
        ]
        return any(indicator in msg for indicator in non_retryable_indicators)

    async def generate_with_fallback(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_executor: Optional[Any] = None,
    ) -> Tuple[str, str]:
        """
        Execute generation across provider chain with bounded retries per provider.
        Returns Tuple of (response_text, provider_name_used).
        Falls back to deterministic advisory if all external LLMs fail or are unconfigured.
        """
        chain = self.get_provider_chain()

        for provider in chain:
            if not provider.is_configured:
                logger.info(
                    "[MultiLLM] Provider '%s' is not configured or in Phase 10 preparation. Skipping safely.",
                    provider.provider_name,
                )
                continue

            # Attempt bounded retries for this provider
            for attempt in range(1, self.max_retries + 1):
                try:
                    logger.info(
                        "[MultiLLM] Calling provider '%s' (attempt %d/%d)...",
                        provider.provider_name,
                        attempt,
                        self.max_retries,
                    )
                    if tools is not None:
                        try:
                            text = await provider.generate(
                                prompt=prompt,
                                system_prompt=system_prompt,
                                tools=tools,
                                tool_executor=tool_executor,
                            )
                        except TypeError:
                            text = await provider.generate(
                                prompt=prompt,
                                system_prompt=system_prompt,
                            )
                    else:
                        text = await provider.generate(
                            prompt=prompt,
                            system_prompt=system_prompt,
                        )
                    return text, provider.provider_name

                except Exception as exc:
                    err_msg = sanitize_error_message(str(exc))
                    logger.warning(
                        "[MultiLLM] Provider '%s' failed on attempt %d: %s",
                        provider.provider_name,
                        attempt,
                        err_msg,
                    )

                    # Check if error is non-retryable (e.g. 401/403 auth or 422 bad payload)
                    if self.is_non_retryable_error(exc):
                        logger.error(
                            "[MultiLLM] Non-retryable error from '%s' (%s). Advancing immediately to fallback.",
                            provider.provider_name,
                            err_msg,
                        )
                        break

                    # Exponential backoff for temporary failures
                    if attempt < self.max_retries:
                        backoff = min(0.2 * (2 ** (attempt - 1)), 2.0)
                        await asyncio.sleep(backoff)

            logger.warning(
                "[MultiLLM] Provider '%s' exhausted %d retries. Advancing to next fallback in chain.",
                provider.provider_name,
                self.max_retries,
            )

        # All LLM providers exhausted or unavailable -> deterministic rule-based template
        logger.info("[MultiLLM] All LLM providers unavailable or unconfigured. Employing deterministic template advisory.")
        return self._generate_deterministic_fallback(prompt), "deterministic_rule_engine"

    async def stream_with_fallback(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
    ) -> AsyncGenerator[Tuple[str, str], None]:
        """
        Stream output tokens across provider chain.
        Yields Tuples of (text_chunk, provider_name).
        Falls back to next provider if stream fails prior to yielding tokens.
        Falls back to deterministic advisory if all external LLMs fail.
        """
        chain = self.get_provider_chain()

        for provider in chain:
            if not provider.is_configured:
                continue

            try:
                logger.info("[MultiLLM] Initiating streaming with provider '%s'...", provider.provider_name)
                stream_gen = provider.stream(prompt=prompt, system_prompt=system_prompt)
                has_tokens = False
                async for chunk in stream_gen:
                    has_tokens = True
                    yield chunk, provider.provider_name
                if has_tokens:
                    return
            except Exception as exc:
                sanitized_msg = sanitize_error_message(str(exc))
                logger.warning(
                    "[MultiLLM] Streaming failed on provider '%s': %s. Attempting fallback.",
                    provider.provider_name,
                    sanitized_msg,
                )

        # Deterministic fallback stream if all LLMs fail or yield nothing
        logger.info("[MultiLLM] Streaming from deterministic rule engine fallback.")
        fallback_text = self._generate_deterministic_fallback(prompt)
        words = fallback_text.split(" ")
        for i, word in enumerate(words):
            token = word + (" " if i < len(words) - 1 else "")
            yield token, "deterministic_rule_engine"
            await asyncio.sleep(0.01)

    def _generate_deterministic_fallback(self, prompt: str) -> str:
        return (
            "RouteWise Deterministic Advisory: Event, holiday, and corridor transit indicators have been evaluated "
            "directly via the mathematical risk calculation engine. Plan departures during non-peak windows to avoid "
            "potential crowding at key interchange points."
        )
