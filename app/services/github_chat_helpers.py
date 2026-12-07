"""
Module: app.services.github_chat_helpers
Purpose: Reusable GitHub chat helpers shared by ChatService and LangGraph nodes.
         Encapsulates Gemini function-calling schema normalization, MCP result
         parsing, grounding-source citation extraction, and Gemini API error
         classification without importing ChatService, RAGService, or app.graph.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

from google.genai import errors, types

from app.ai.rag.embeddings.embedding_service import (
    AuthenticationError,
    InvalidRequestError,
    RateLimitError,
    TransientServerError,
)
from app.schemas.rag import ChatGroundingSource

GITHUB_SYSTEM_INSTRUCTION = """You are RouteWise AI's GitHub Assistant.
You assist the authenticated RouteWise user by inspecting their connected GitHub repositories, source code, files, branches, issues, and pull requests using the provided GitHub tools.

CRITICAL OPERATIONAL RULES:
1. Tool-Grounded Facts: Base your responses strictly on actual data retrieved via the GitHub tools. Never hallucinate or fabricate repositories, branches, commits, file contents, issues, or pull requests.
2. Tool Selection:
   - When asked to list repositories, use `github_list_repositories`.
   - When asked about repository architecture, inspect the repository details, files, and key files (e.g., README.md, package.json, architecture docs) using `github_list_repositories`, `github_read_repository_files`, and `github_read_file_contents`.
   - When asked about issues, use `github_list_issues`.
   - When asked about pull requests, use `github_list_pull_requests`.
   - When asked to find a function or inspect code, use `github_read_repository_files` and `github_read_file_contents`.
   - When asked about project purpose or README, use `github_read_file_contents` for README.md.
3. Multi-turn Tool Usage: If you need to read multiple files or check repository files first to answer the user's question, execute the necessary tools sequentially.
4. User Context: Do NOT invent or guess user IDs. Tool calls run under the authenticated user's trusted context.
5. Error Handling: If a repository, file, or branch is not found or inaccessible, clearly explain the issue to the user.
6. Tone: Be concise, clear, structured, and developer-friendly with markdown formatting.
"""


def clean_schema_for_gemini(input_schema: Dict[str, Any]) -> Dict[str, Any]:
    """
    Sanitizes an MCP Pydantic input schema for Google Gemini function declarations.
    Strips user_id to enforce trusted context and normalizes types.
    """
    props = {}
    for k, v in input_schema.get("properties", {}).items():
        if k == "user_id":
            continue
        p = dict(v)
        if "anyOf" in p:
            p["type"] = "STRING"
            p.pop("anyOf", None)
        else:
            p["type"] = p.get("type", "STRING").upper()
        p.pop("title", None)
        props[k] = p
    req = [r for r in input_schema.get("required", []) if r != "user_id"]
    return {"type": "OBJECT", "properties": props, "required": req}


def build_gemini_github_tools(mcp_tools: List[Any]) -> List[types.Tool]:
    """Builds Gemini types.Tool declarations from registered GitHub MCP tools."""
    function_declarations = []
    for t in mcp_tools:
        if t.name.startswith("github_"):
            cleaned_schema = clean_schema_for_gemini(t.input_schema)
            fd = types.FunctionDeclaration(
                name=t.name,
                description=t.description,
                parameters=cleaned_schema,
            )
            function_declarations.append(fd)
    return [types.Tool(function_declarations=function_declarations)]


def parse_mcp_call_result(call_result: Any) -> Dict[str, Any]:
    """Parses the MCP CallToolResult content into a dictionary."""
    if getattr(call_result, "is_error", False):
        error_msg = "Tool execution encountered an error."
        if getattr(call_result, "content", None) and hasattr(call_result.content[0], "text"):
            error_msg = call_result.content[0].text
        return {"status": "error", "message": error_msg}

    if getattr(call_result, "content", None) and len(call_result.content) > 0:
        first_content = call_result.content[0]
        if hasattr(first_content, "text"):
            text_data = first_content.text
            try:
                return json.loads(text_data)
            except Exception:
                return {"status": "success", "raw_text": text_data}
    return {"status": "success"}


def extract_github_grounding_sources(
    tool_name: str,
    tool_args: Dict[str, Any],
    parsed_result: Dict[str, Any],
) -> List[ChatGroundingSource]:
    """Extracts ChatGroundingSource citations from an executed GitHub MCP tool result."""
    grounding_sources: List[ChatGroundingSource] = []
    if tool_name == "github_list_repositories" and "repositories" in parsed_result:
        for repo in parsed_result.get("repositories", [])[:5]:
            repo_name = repo.get("name") or repo.get("full_name") or "repo"
            grounding_sources.append(
                ChatGroundingSource(
                    chunk_id=str(repo.get("id", repo_name)),
                    document_id=repo.get("full_name", repo_name),
                    title=f"GitHub Repository: {repo_name}",
                    similarity=1.0,
                )
            )
    elif "owner" in tool_args and "repo" in tool_args:
        ref_title = f"{tool_name}: {tool_args['owner']}/{tool_args['repo']}"
        if "path" in tool_args and tool_args["path"]:
            ref_title += f" ({tool_args['path']})"
        grounding_sources.append(
            ChatGroundingSource(
                chunk_id=f"{tool_args['owner']}/{tool_args['repo']}",
                document_id=tool_name,
                title=ref_title,
                similarity=1.0,
            )
        )
    return grounding_sources


def classify_and_raise_gemini_api_error(exc: errors.APIError) -> None:
    """Classifies Google GenAI APIError into domain-specific exception types."""
    status_code = getattr(exc, "code", None)
    msg = f"Gemini API error during chat generation: {exc}"

    if status_code in (401, 403):
        raise AuthenticationError(msg, original_error=exc, status_code=status_code)
    elif status_code == 429:
        raise RateLimitError(msg, original_error=exc, status_code=status_code)
    elif status_code in (500, 502, 503, 504):
        raise TransientServerError(msg, original_error=exc, status_code=status_code)
    elif status_code in (400, 404):
        raise InvalidRequestError(msg, original_error=exc, status_code=status_code)
    else:
        raise TransientServerError(msg, original_error=exc, status_code=status_code)
