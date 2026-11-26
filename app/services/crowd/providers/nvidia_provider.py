"""
Module: app.services.crowd.providers.nvidia_provider
Purpose: NVIDIA NIM LLM provider integration via OpenAI-compatible API.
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


class NvidiaProvider(BaseLLMProvider):
    """
    NVIDIA NIM LLM provider using OpenAI-compatible chat completions API.
    """

    def __init__(self, api_key: Optional[str] = None):
        # Load API key and configuration from settings
        if api_key is not None:
            self._api_key = api_key.strip()
        else:
            self._api_key = (settings.NVIDIA_API_KEY or "").strip()
        # Model identifier (default set in config)
        self._model = (settings.NVIDIA_CHAT_MODEL or "nvidia/nemotron-3.5-bolt-e4b").strip()
        # Base URL for NVIDIA NIM API
        self._base_url = (settings.NVIDIA_BASE_URL or "https://integrate.api.nvidia.com/v1").rstrip('/')
        # Timeout in seconds
        self._timeout = int(getattr(settings, "NVIDIA_TIMEOUT_SECONDS", 30))

    @property
    def provider_name(self) -> str:
        return "nvidia"

    @property
    def is_configured(self) -> bool:
        return bool(self._api_key)

    async def generate(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
    ) -> str:
        """Generate a full response using NVIDIA NIM chat completion endpoint.
        Uses OpenAI-compatible schema. Raises RuntimeError if not configured.
        """
        if not self.is_configured:
            raise RuntimeError("NVIDIA provider is not configured.")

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
                return data["choices"][0]["message"]["content"]
            except Exception as exc:
                raise RuntimeError(str(exc)) from exc

    async def stream(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
    ) -> AsyncGenerator[str, None]:
        """Stream token chunks from NVIDIA NIM.
        Yields each `delta` content string.
        """
        if not self.is_configured:
            raise RuntimeError("NVIDIA provider is not configured.")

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
