"""
Module: app.services.crowd.providers.base
Purpose: Abstract base class for multi-LLM provider abstraction.
         Prepares standard interfaces for Gemini, Groq, and NVIDIA.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import AsyncGenerator, Optional


class BaseLLMProvider(ABC):
    """Common interface for LLM providers used in the Crowd Advisor orchestrator."""

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Identifier for the provider (e.g., 'gemini', 'groq', 'nvidia')."""
        pass

    @property
    @abstractmethod
    def is_configured(self) -> bool:
        """Check whether the necessary API keys and credentials are present."""
        pass

    @abstractmethod
    async def generate(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        **kwargs: Any,
    ) -> str:
        """Generate a complete text response asynchronously."""
        pass

    @abstractmethod
    async def stream(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
    ) -> AsyncGenerator[str, None]:
        """Stream response tokens as an asynchronous generator."""
        pass
