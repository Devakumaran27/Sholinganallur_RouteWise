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
        tools: Optional[list] = None,
        tool_executor: Optional[Any] = None,
        **kwargs: Any,
    ) -> str:
        """Generate a full response using NVIDIA NIM chat completion endpoint.
        Uses OpenAI-compatible schema and supports native tool-calling with MCP tools.
        Raises RuntimeError if not configured.
        """
        if not self.is_configured:
            raise RuntimeError("NVIDIA provider is not configured.")

        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        payload: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "temperature": 0.2,
        }

        # Format tools if provided
        if tools:
            formatted_tools = []
            for t in tools:
                if isinstance(t, dict) and "type" in t and "function" in t:
                    formatted_tools.append(t)
                elif isinstance(t, dict):
                    formatted_tools.append({
                        "type": "function",
                        "function": {
                            "name": t.get("name", ""),
                            "description": t.get("description", ""),
                            "parameters": t.get("parameters") or t.get("input_schema") or {},
                        }
                    })
            if formatted_tools:
                payload["tools"] = formatted_tools
                payload["tool_choice"] = "auto"

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            try:
                response = await client.post(
                    f"{self._base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    json=payload,
                )
                response.raise_for_status()
                data = response.json()
                choice = data["choices"][0]
                message = choice["message"]

                # Handle tool calls if selected by NVIDIA model
                tool_calls = message.get("tool_calls")
                if tool_calls and tool_executor:
                    messages.append(message)
                    for tc in tool_calls:
                        fn = tc.get("function", {})
                        t_name = fn.get("name", "")
                        raw_args = fn.get("arguments", "{}")
                        try:
                            t_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                        except Exception:
                            t_args = {}

                        tool_res = await tool_executor(t_name, t_args)
                        if isinstance(tool_res, str):
                            res_str = tool_res
                        elif hasattr(tool_res, "content") and tool_res.content:
                            res_str = tool_res.content[0].text if hasattr(tool_res.content[0], "text") else str(tool_res.content[0])
                        else:
                            res_str = json.dumps(tool_res)

                        messages.append({
                            "role": "tool",
                            "tool_call_id": tc.get("id", ""),
                            "content": res_str,
                        })

                    # Second turn: Generate final natural language advisory grounded in tool results
                    followup_payload = {
                        "model": self._model,
                        "messages": messages,
                        "temperature": 0.2,
                    }
                    followup_resp = await client.post(
                        f"{self._base_url}/chat/completions",
                        headers={"Authorization": f"Bearer {self._api_key}"},
                        json=followup_payload,
                    )
                    followup_resp.raise_for_status()
                    followup_data = followup_resp.json()
                    return followup_data["choices"][0]["message"].get("content", "") or ""

                return message.get("content", "") or ""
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
