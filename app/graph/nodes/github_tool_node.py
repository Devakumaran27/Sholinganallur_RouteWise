"""
Module: app.graph.nodes.github_tool_node
Purpose: Factory-based asynchronous LangGraph node for authenticated GitHub
         repository inspection via Gemini function calling and MCP tools.
         Reuses shared helpers from app.services.github_chat_helpers and enforces
         per-user ContextVar isolation without importing ChatService.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional

from google.genai import errors, types
import httpx

from app.ai.rag.embeddings.embedding_service import InvalidRequestError, TransientServerError
from app.core.config import settings
from app.core.user_context import authenticated_user_scope
from app.graph.state import RouteWiseState
from app.schemas.rag import ChatGroundingSource
from app.services.github_chat_helpers import (
    GITHUB_SYSTEM_INSTRUCTION,
    build_gemini_github_tools,
    classify_and_raise_gemini_api_error,
    extract_github_grounding_sources,
    parse_mcp_call_result,
)
from app.services.github_service import github_service

logger = logging.getLogger(__name__)

ConnectionStatusChecker = Callable[[str], Awaitable[Dict[str, Any]]]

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


def create_github_tool_node(
    client: Any,
    mcp_server: Any,
    model_name: Optional[str] = None,
    github_status_checker: Optional[ConnectionStatusChecker] = None,
    max_iterations: int = 5,
    timeout_ms: Optional[int] = None,
) -> Callable[[RouteWiseState], Awaitable[Dict[str, Any]]]:
    """
    Factory creating a testable, asynchronous GitHub tool-calling LangGraph node.

    Args:
        client: Google GenAI client instance (e.g., genai.Client).
        mcp_server: Registered MCPServer instance exposing github_* tools.
        model_name: Optional Gemini model override (defaults to settings.GEMINI_CHAT_MODEL).
        github_status_checker: Optional async callable checking GitHub connection status
                               for a user_id (defaults to github_service.get_connection_status).
        max_iterations: Maximum Gemini function-calling rounds (default: 5).
        timeout_ms: Optional HTTP request timeout in milliseconds (defaults to settings.GEMINI_GITHUB_TIMEOUT_MS).

    Returns:
        Callable[[RouteWiseState], Awaitable[Dict[str, Any]]]: Async LangGraph node function.
    """
    if client is None:
        raise ValueError("client must be provided to create_github_tool_node.")
    if mcp_server is None:
        raise ValueError("mcp_server must be provided to create_github_tool_node.")

    resolved_model = model_name or settings.GEMINI_CHAT_MODEL
    status_checker = github_status_checker or github_service.get_connection_status
    resolved_timeout_ms = settings.GEMINI_GITHUB_TIMEOUT_MS if timeout_ms is None else timeout_ms
    if resolved_timeout_ms <= 0:
        raise ValueError("timeout_ms must be a positive integer.")

    async def _github_tool_node(state: RouteWiseState) -> Dict[str, Any]:
        """
        Orchestrates GitHub question answering via Gemini function calling and MCP tools.
        Enforces strict server-side user identity, ContextVar scoping, and 5-iteration bound.
        """
        question = state.get("question", "")
        user_id = state.get("user_id")

        # 1. Verify server-side user authentication
        if not user_id:
            return {
                "answer": (
                    "Authentication is required to access your GitHub repositories. "
                    "Please sign in to RouteWise."
                ),
                "grounding_sources": [],
                "structured_context": None,
                "limitations": ["Authentication required."],
                "tool_calls": [],
                "tool_results": [],
                "tool_iterations": 0,
            }

        # 2. Verify GitHub integration connection status
        try:
            status_data = await status_checker(user_id)
        except Exception as exc:
            logger.warning("[GitHub Node] Connection status check failed for user %s: %s", user_id, exc)
            status_data = {"connected": False}

        if not status_data.get("connected", False):
            return {
                "answer": (
                    "You have not connected your GitHub account to RouteWise yet. "
                    "Please navigate to the Plugins page (/plugins) and click 'Add' on the GitHub plugin "
                    "to authorize RouteWise to access your permitted repositories."
                ),
                "grounding_sources": [],
                "structured_context": {"github_status": "not_connected"},
                "limitations": ["Requires active GitHub OAuth connection under the Plugins page."],
                "tool_calls": [],
                "tool_results": [],
                "tool_iterations": 0,
            }

        # 3. Discover and format registered GitHub MCP tools for Gemini
        try:
            all_tools = await mcp_server.list_tools()
        except Exception as exc:
            logger.error("[GitHub Node] Could not list MCP tools: %s", exc)
            all_tools = []

        registered_github_tool_names = {
            t.name for t in all_tools if getattr(t, "name", "").startswith("github_")
        }
        gemini_tools = build_gemini_github_tools(all_tools)

        # 4. Configure Gemini with existing GitHub system instruction and bounded HTTP timeout
        config_params: Dict[str, Any] = {
            "system_instruction": GITHUB_SYSTEM_INSTRUCTION,
            "temperature": 0.2,
            "max_output_tokens": 2048,
            "tools": gemini_tools,
            "http_options": types.HttpOptions(timeout=resolved_timeout_ms),
        }
        if "lite" not in resolved_model.lower():
            try:
                config_params["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
            except Exception:
                pass

        config = types.GenerateContentConfig(**config_params)

        # Keep Gemini SDK conversation history strictly local to node execution
        contents: List[types.Content] = [
            types.Content(
                role="user",
                parts=[types.Part.from_text(text=question)],
            )
        ]

        iterations = 0
        tools_executed: List[Dict[str, Any]] = []
        tool_calls_log: List[Dict[str, Any]] = []
        tool_results_log: List[Dict[str, Any]] = []
        grounding_sources: List[ChatGroundingSource] = []
        final_answer = ""

        # 5. Execute function-calling loop inside authenticated user scope
        async with authenticated_user_scope(user_id):
            while iterations < max_iterations:
                iterations += 1

                try:
                    response = await asyncio.to_thread(
                        client.models.generate_content,
                        model=resolved_model,
                        contents=contents,
                        config=config,
                    )
                except errors.APIError as api_err:
                    classify_and_raise_gemini_api_error(api_err)
                except _TIMEOUT_EXCEPTION_TYPES as timeout_err:
                    logger.error(
                        "[GitHub Node] Gemini transport timeout failure: %s",
                        type(timeout_err).__name__,
                    )
                    raise TransientServerError(
                        "Network transport timeout during GitHub chat generation.",
                        original_error=timeout_err,
                    )
                except Exception as exc:
                    logger.error("[GitHub Node] Gemini generation failure: %s", exc)
                    raise

                if not response:
                    raise InvalidRequestError("Gemini returned an empty response.")

                function_calls = getattr(response, "function_calls", None)
                if not function_calls:
                    final_answer = (response.text or "").strip()
                    break

                if response.candidates and response.candidates[0].content:
                    contents.append(response.candidates[0].content)

                response_parts: List[types.Part] = []
                for fc in function_calls:
                    tool_name = fc.name
                    raw_args = dict(fc.args) if fc.args else {}

                    # Sanitize arguments: remove model-supplied user_id, inject trusted user_id
                    sanitized_args = {k: v for k, v in raw_args.items() if k != "user_id"}
                    tool_args = dict(sanitized_args)
                    tool_args["user_id"] = user_id

                    tool_calls_log.append({
                        "tool": tool_name,
                        "args": sanitized_args,
                    })

                    # Validate requested tool against registered GitHub MCP tool set
                    if tool_name not in registered_github_tool_names:
                        logger.warning(
                            "[GitHub Node] Rejected unregistered or unauthorized tool '%s'",
                            tool_name,
                        )
                        parsed_res: Dict[str, Any] = {
                            "status": "error",
                            "message": f"Unknown or unauthorized GitHub tool: {tool_name}",
                        }
                    else:
                        try:
                            call_res = await mcp_server.call_tool(tool_name, tool_args)
                            parsed_res = parse_mcp_call_result(call_res)
                        except Exception as tool_exc:
                            logger.error("[GitHub Node] MCP tool '%s' error: %s", tool_name, tool_exc)
                            parsed_res = {"status": "error", "message": str(tool_exc)}

                    tool_results_log.append(parsed_res)
                    tools_executed.append({
                        "tool": tool_name,
                        "args": sanitized_args,
                        "status": parsed_res.get("status", "unknown"),
                    })

                    grounding_sources.extend(
                        extract_github_grounding_sources(tool_name, tool_args, parsed_res)
                    )

                    response_parts.append(
                        types.Part.from_function_response(
                            name=tool_name,
                            response={"result": parsed_res},
                        )
                    )

                contents.append(
                    types.Content(
                        role="user",
                        parts=response_parts,
                    )
                )
            else:
                logger.warning("[GitHub Node] Exceeded max tool-calling iterations (%d)", max_iterations)
                try:
                    summary_resp = await asyncio.to_thread(
                        client.models.generate_content,
                        model=resolved_model,
                        contents=contents,
                        config=config,
                    )
                    final_answer = (summary_resp.text or "").strip()
                except Exception:
                    final_answer = "Completed maximum tool execution steps. Information was retrieved from GitHub."

        if not final_answer:
            final_answer = (
                "I retrieved the requested information from your GitHub account, "
                "but could not synthesize a detailed answer."
            )

        return {
            "answer": final_answer,
            "grounding_sources": grounding_sources,
            "structured_context": {"github_tools_executed": tools_executed} if tools_executed else None,
            "limitations": [
                "Information retrieved live from authenticated user's GitHub integration.",
                "Repository access is restricted to permissions authorized by the user.",
            ],
            "tool_calls": tool_calls_log,
            "tool_results": tool_results_log,
            "tool_iterations": iterations,
        }

    return _github_tool_node
