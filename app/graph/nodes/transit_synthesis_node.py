"""
Module: app.graph.nodes.transit_synthesis_node
Purpose: Factory-based asynchronous LangGraph node for grounded Chennai transit
         answer synthesis via Google Gemini. Runs strictly after rag_node has
         completed and released its database connection.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Dict, Optional

from google.genai import errors, types
import httpx

from app.ai.prompts.transit_qa import TRANSIT_SYSTEM_INSTRUCTION, build_qa_prompt
from app.ai.rag.embeddings.embedding_service import (
    InvalidRequestError,
    TransientServerError,
)
from app.core.config import settings
from app.graph.state import RouteWiseState
from app.services.github_chat_helpers import classify_and_raise_gemini_api_error

logger = logging.getLogger(__name__)

_TIMEOUT_EXCEPTION_TYPES: tuple[type[BaseException], ...] = (
    TimeoutError,
    ConnectionError,
    httpx.TimeoutException,
    httpx.ConnectError,
)
try:
    import httpx2  # type: ignore[import-not-found]
    _TIMEOUT_EXCEPTION_TYPES = _TIMEOUT_EXCEPTION_TYPES + (
        httpx2.TimeoutException,
        httpx2.ConnectError,
    )
except ImportError:
    pass

TRANSIT_LIMITATIONS = (
    "Static GTFS schedule feed only; does not provide real-time GPS vehicle tracking or live arrival delays.",
    "Trip travel times on the OMR corridor vary based on peak-hour Chennai traffic conditions.",
    "Stops outside verified Greater Chennai bounds have quarantined coordinates and are excluded from map rendering.",
)


def create_transit_synthesis_node(
    client: Any,
    model_name: Optional[str] = None,
    temperature: Optional[float] = None,
    max_output_tokens: Optional[int] = None,
    max_retries: Optional[int] = None,
    timeout_ms: Optional[int] = None,
) -> Callable[[RouteWiseState], Awaitable[Dict[str, Any]]]:
    """
    Factory creating a testable, asynchronous transit answer synthesis node.

    Args:
        client: Google GenAI client instance (e.g., genai.Client).
        model_name: Optional Gemini model override (defaults to settings.GEMINI_CHAT_MODEL).
        temperature: Optional temperature override (defaults to settings.GEMINI_CHAT_TEMPERATURE).
        max_output_tokens: Optional max output tokens override (defaults to settings.GEMINI_CHAT_MAX_TOKENS).
        max_retries: Optional transient retry count override (defaults to settings.MAX_RETRY_ATTEMPTS).
        timeout_ms: Optional HTTP request timeout in milliseconds (defaults to settings.GEMINI_CHAT_TIMEOUT_MS).

    Returns:
        Callable[[RouteWiseState], Awaitable[Dict[str, Any]]]: Async LangGraph node function.
    """
    if client is None:
        raise ValueError("client must be provided to create_transit_synthesis_node.")

    resolved_model = model_name or settings.GEMINI_CHAT_MODEL
    resolved_temperature = settings.GEMINI_CHAT_TEMPERATURE if temperature is None else temperature
    resolved_max_tokens = settings.GEMINI_CHAT_MAX_TOKENS if max_output_tokens is None else max_output_tokens
    resolved_max_retries = settings.MAX_RETRY_ATTEMPTS if max_retries is None else max_retries
    resolved_timeout_ms = settings.GEMINI_CHAT_TIMEOUT_MS if timeout_ms is None else timeout_ms
    if resolved_timeout_ms <= 0:
        raise ValueError("timeout_ms must be a positive integer.")

    async def _generate_answer(prompt: str) -> str:
        """Executes Gemini generate_content asynchronously with bounded HTTP timeout, retries, and error mapping."""
        config_params: Dict[str, Any] = {
            "system_instruction": TRANSIT_SYSTEM_INSTRUCTION,
            "temperature": resolved_temperature,
            "max_output_tokens": resolved_max_tokens,
            "http_options": types.HttpOptions(timeout=resolved_timeout_ms),
        }
        if "lite" not in resolved_model.lower():
            try:
                config_params["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
            except Exception:
                pass

        config = types.GenerateContentConfig(**config_params)

        for attempt in range(resolved_max_retries + 1):
            try:
                response = await asyncio.to_thread(
                    client.models.generate_content,
                    model=resolved_model,
                    contents=prompt,
                    config=config,
                )
                if not response or not response.text:
                    raise InvalidRequestError("Gemini returned an empty response.")
                return response.text.strip()
            except errors.APIError as exc:
                status_code = getattr(exc, "code", None)
                if status_code in (500, 502, 503, 504) and attempt < resolved_max_retries:
                    wait_time = 2.0 * (attempt + 1)
                    logger.warning(
                        "Transient Gemini %s error on attempt %d/%d. Retrying in %.1fs...",
                        status_code,
                        attempt + 1,
                        resolved_max_retries,
                        wait_time,
                    )
                    await asyncio.sleep(wait_time)
                    continue
                classify_and_raise_gemini_api_error(exc)
            except _TIMEOUT_EXCEPTION_TYPES as exc:
                if attempt < resolved_max_retries:
                    wait_time = 2.0 * (attempt + 1)
                    logger.warning(
                        "Network timeout on attempt %d/%d. Retrying in %.1fs...",
                        attempt + 1,
                        resolved_max_retries,
                        wait_time,
                    )
                    await asyncio.sleep(wait_time)
                    continue
                raise TransientServerError(
                    f"Network transport timeout during chat generation: {exc}",
                    original_error=exc,
                )
            except Exception as exc:
                exc_str = str(exc).lower()
                if ("timeout" in exc_str or "connection" in exc_str) and attempt < resolved_max_retries:
                    wait_time = 2.0 * (attempt + 1)
                    logger.warning(
                        "Connection failure on attempt %d/%d. Retrying in %.1fs...",
                        attempt + 1,
                        resolved_max_retries,
                        wait_time,
                    )
                    await asyncio.sleep(wait_time)
                    continue
                raise

        raise TransientServerError("Gemini generation failed after exhausting retry attempts.")

    async def _transit_synthesis_node(state: RouteWiseState) -> Dict[str, Any]:
        """
        Builds the grounded transit prompt from RAG chunks and GTFS structured context,
        invokes Gemini synthesis, and returns only answer and limitations.
        """
        question = state.get("question", "")
        retrieved_chunks = state.get("retrieved_chunks") or []
        structured_context = state.get("structured_context")

        user_prompt = build_qa_prompt(
            question=question,
            rag_chunks=retrieved_chunks,
            structured_context=structured_context,
        )

        answer = await _generate_answer(user_prompt)

        return {
            "answer": answer,
            "limitations": list(TRANSIT_LIMITATIONS),
        }

    return _transit_synthesis_node
