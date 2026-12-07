"""
Module: app.services.crowd.providers.groq_provider
Purpose: Groq LLM provider integration via OpenAI-compatible API.
         Phase 10 full implementation.
"""

from __future__ import annotations

import json
import logging
import httpx
from typing import AsyncGenerator, Optional

from app.core.config import settings
from app.services.crowd.providers.base import BaseLLMProvider

logger = logging.getLogger("uvicorn.error")


class GroqProvider(BaseLLMProvider):
    """
    Groq LLM provider using OpenAI-compatible chat completions API.
    """

    def __init__(self, api_key: Optional[str] = None):
        # Load API key and configuration from settings
        if api_key is not None:
            self._api_key = api_key.strip()
        else:
            self._api_key = (settings.GROQ_API_KEY or "").strip()
        # Model identifier (default set in config)
        self._model = (settings.GROQ_CHAT_MODEL or "openai/gpt-oss-20b").strip()
        # Base URL for Groq API
        self._base_url = (settings.GROQ_BASE_URL or "https://api.groq.com/openai/v1").rstrip('/')
        # Timeout in seconds
        self._timeout = int(getattr(settings, "GROQ_TIMEOUT_SECONDS", 30))

    @property
    def provider_name(self) -> str:
        return "groq"

    @property
    def is_configured(self) -> bool:
        return bool(self._api_key)

    async def generate(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        **kwargs: Any,
    ) -> str:
        """Generate a full response using Groq's chat completion endpoint.
        The request follows the OpenAI-compatible schema. If the provider is
        unconfigured, a RuntimeError is raised (the orchestrator will skip).
        """
        if not self.is_configured:
            raise RuntimeError("Groq provider is not configured.")

        # Build messages respecting the optional system prompt
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        payload = {
            "model": self._model,
            "messages": messages,
            "temperature": 0.2,
        }

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            try:
                response = await client.post(
                    f"{self._base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    json=payload,
                )
                response.raise_for_status()
                data = response.json()
                # OpenAI style response
                return data["choices"][0]["message"]["content"]
            except Exception as exc:
                # Let orchestrator handle sanitization and fallback
                raise RuntimeError(str(exc)) from exc

    async def stream(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
    ) -> AsyncGenerator[str, None]:
        """Stream token chunks from Groq.
        Yields each `delta` content string as it arrives.
        """
        if not self.is_configured:
            raise RuntimeError("Groq provider is not configured.")

        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        payload = {
            "model": self._model,
            "messages": messages,
            "temperature": 0.2,
            "stream": True,
        }

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            async with client.stream(
                "POST",
                f"{self._base_url}/chat/completions",
                headers={"Authorization": f"Bearer {self._api_key}"},
                json=payload,
            ) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line:
                        continue
                    # Each line starts with "data: " according to OpenAI streaming
                    if line.startswith("data:"):
                        try:
                            chunk = json.loads(line[5:].strip())
                        except Exception:
                            continue
                        choices = chunk.get("choices")
                        if not choices:
                            continue
                        delta = choices[0].get("delta", {})
                        if "content" in delta and delta["content"]:
                            yield delta["content"]
