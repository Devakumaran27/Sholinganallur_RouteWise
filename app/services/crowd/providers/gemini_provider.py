"""
Module: app.services.crowd.providers.gemini_provider
Purpose: Primary LLM provider implementing Google Gemini text generation and streaming
         for Crowd Advisor natural language explanations.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, AsyncGenerator, Dict, Optional

from google import genai
from google.genai import errors, types

from app.core.config import settings
from app.services.crowd.providers.base import BaseLLMProvider

logger = logging.getLogger("uvicorn.error")


class GeminiProvider(BaseLLMProvider):
    """
    Google Gemini LLM provider for RouteWise Crowd Advisor.
    Utilizes the modern google-genai SDK with thread-safe execution and streaming.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        model_name: Optional[str] = None,
    ):
        if api_key is not None:
            self._api_key = api_key.strip()
        else:
            self._api_key = (settings.GEMINI_API_KEY or "").strip()

        self._model_name = model_name or settings.GEMINI_CHAT_MODEL
        self._client: Optional[genai.Client] = None
        if self._api_key:
            try:
                self._client = genai.Client(api_key=self._api_key)
            except Exception as exc:
                logger.warning("[GeminiProvider] Client initialization note: %s", exc)

    @property
    def provider_name(self) -> str:
        return "gemini"

    @property
    def is_configured(self) -> bool:
        return bool(self._client and self._api_key)

    async def generate(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        **kwargs: Any,
    ) -> str:
        """Generate complete natural language text."""
        if not self.is_configured:
            raise RuntimeError("Gemini provider is not configured. Please supply a valid GEMINI_API_KEY.")

        config_params: Dict[str, Any] = {
            "temperature": 0.2,
            "max_output_tokens": 1024,
        }
        if system_prompt:
            config_params["system_instruction"] = system_prompt

        config = types.GenerateContentConfig(**config_params)

        try:
            response = await asyncio.to_thread(
                self._client.models.generate_content,
                model=self._model_name,
                contents=prompt,
                config=config,
            )
            if not response or not response.text:
                return "Crowd advisory generated without additional commentary."
            return response.text.strip()
        except errors.APIError as exc:
            from app.services.crowd.providers.factory import sanitize_error_message
            sanitized = sanitize_error_message(str(exc))
            logger.error("[GeminiProvider] API Error: %s", sanitized)
            raise RuntimeError(f"Gemini API Error: {sanitized}") from exc

    async def stream(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
    ) -> AsyncGenerator[str, None]:
        """Stream generated text chunks asynchronously."""
        if not self.is_configured:
            raise RuntimeError("Gemini provider is not configured for streaming.")

        config_params: Dict[str, Any] = {
            "temperature": 0.2,
            "max_output_tokens": 1024,
        }
        if system_prompt:
            config_params["system_instruction"] = system_prompt

        config = types.GenerateContentConfig(**config_params)

        def _get_stream():
            return self._client.models.generate_content_stream(
                model=self._model_name,
                contents=prompt,
                config=config,
            )

        stream_iterator = await asyncio.to_thread(_get_stream)

        # Iterate chunks non-blockingly
        for chunk in stream_iterator:
            if chunk.text:
                yield chunk.text
                await asyncio.sleep(0.01)
