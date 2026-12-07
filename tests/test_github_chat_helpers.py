"""
Tests: tests/test_github_chat_helpers.py
Purpose: Focused unit tests for app.services.github_chat_helpers verifying schema
         normalization, user_id stripping, MCP result parsing, GitHub grounding-source
         extraction, Gemini API error classification, ChatService delegation,
         and circular-import safety across chat_service and app.graph.
"""

from __future__ import annotations

import json
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from google.genai import errors, types

from app.ai.rag.embeddings.embedding_service import (
    AuthenticationError,
    InvalidRequestError,
    RateLimitError,
    TransientServerError,
)
from app.schemas.rag import ChatGroundingSource
from app.services.chat_service import ChatService
from app.services.github_chat_helpers import (
    GITHUB_SYSTEM_INSTRUCTION,
    build_gemini_github_tools,
    classify_and_raise_gemini_api_error,
    clean_schema_for_gemini,
    extract_github_grounding_sources,
    parse_mcp_call_result,
)


class TestGitHubChatHelpers(unittest.TestCase):
    """Verifies shared GitHub chat helper functions match legacy ChatService behavior."""

    def test_clean_schema_normalizes_types_and_strips_user_id(self) -> None:
        """1 & 2. Verifies Gemini schema normalization and exclusion of user_id."""
        raw_schema = {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "title": "User Id"},
                "owner": {"type": "string", "title": "Owner", "description": "Repo owner"},
                "repo": {"type": "string", "title": "Repo"},
                "path": {"anyOf": [{"type": "string"}, {"type": "null"}], "title": "Path"},
            },
            "required": ["owner", "repo", "user_id"],
        }

        cleaned = clean_schema_for_gemini(raw_schema)

        self.assertEqual(cleaned["type"], "OBJECT")
        self.assertNotIn("user_id", cleaned["properties"])
        self.assertEqual(cleaned["required"], ["owner", "repo"])
        self.assertEqual(
            cleaned["properties"]["owner"],
            {"type": "STRING", "description": "Repo owner"},
        )
        self.assertEqual(cleaned["properties"]["path"], {"type": "STRING"})

    def test_build_gemini_github_tools_filters_to_github_prefix(self) -> None:
        """Verifies build_gemini_github_tools only includes github_* MCP tools."""
        github_tool = SimpleNamespace(
            name="github_list_repositories",
            description="List repositories",
            input_schema={
                "properties": {"user_id": {"type": "string"}},
                "required": [],
            },
        )
        crowd_tool = SimpleNamespace(
            name="calculate_crowd_risk",
            description="Calculate crowd risk",
            input_schema={"properties": {"date": {"type": "string"}}, "required": ["date"]},
        )

        tools = build_gemini_github_tools([github_tool, crowd_tool])

        self.assertEqual(len(tools), 1)
        self.assertIsInstance(tools[0], types.Tool)
        declarations = tools[0].function_declarations
        self.assertEqual(len(declarations), 1)
        self.assertEqual(declarations[0].name, "github_list_repositories")
        self.assertEqual(declarations[0].description, "List repositories")
        self.assertEqual(declarations[0].parameters.type, types.Type.OBJECT)

    def test_parse_mcp_call_result_equivalence(self) -> None:
        """3. Verifies MCP CallToolResult parsing for JSON, raw text, error, and empty results."""
        # JSON payload
        json_res = SimpleNamespace(
            is_error=False,
            content=[SimpleNamespace(text=json.dumps({"status": "success", "count": 2}))],
        )
        self.assertEqual(parse_mcp_call_result(json_res), {"status": "success", "count": 2})

        # Non-JSON raw text
        text_res = SimpleNamespace(
            is_error=False,
            content=[SimpleNamespace(text="plain output")],
        )
        self.assertEqual(parse_mcp_call_result(text_res), {"status": "success", "raw_text": "plain output"})

        # Error result with content
        err_res = SimpleNamespace(
            is_error=True,
            content=[SimpleNamespace(text="Permission denied")],
        )
        self.assertEqual(parse_mcp_call_result(err_res), {"status": "error", "message": "Permission denied"})

        # Error result without content
        err_empty = SimpleNamespace(is_error=True, content=[])
        self.assertEqual(parse_mcp_call_result(err_empty), {"status": "error", "message": "Tool execution encountered an error."})

        # Empty non-error result
        empty_ok = SimpleNamespace(is_error=False, content=[])
        self.assertEqual(parse_mcp_call_result(empty_ok), {"status": "success"})

    def test_extract_github_grounding_sources_repositories(self) -> None:
        """4. Verifies repository list citations are truncated at 5 and preserve fields."""
        repos = [
            {"id": i, "name": f"repo-{i}", "full_name": f"alice/repo-{i}"}
            for i in range(1, 7)
        ]
        sources = extract_github_grounding_sources(
            "github_list_repositories",
            {"user_id": "user-1"},
            {"status": "success", "repositories": repos},
        )

        self.assertEqual(len(sources), 5)
        self.assertTrue(all(isinstance(s, ChatGroundingSource) for s in sources))
        self.assertEqual(sources[0].chunk_id, "1")
        self.assertEqual(sources[0].document_id, "alice/repo-1")
        self.assertEqual(sources[0].title, "GitHub Repository: repo-1")
        self.assertEqual(sources[0].similarity, 1.0)

    def test_extract_github_grounding_sources_owner_repo_file_and_dir(self) -> None:
        """5. Verifies owner/repo and file/directory path grounding sources are preserved."""
        # Without path (e.g., issues, PRs, branches, repo details)
        repo_sources = extract_github_grounding_sources(
            "github_list_issues",
            {"owner": "alice", "repo": "routewise", "state": "open"},
            {"status": "success", "issues": []},
        )
        self.assertEqual(len(repo_sources), 1)
        self.assertEqual(repo_sources[0].chunk_id, "alice/routewise")
        self.assertEqual(repo_sources[0].document_id, "github_list_issues")
        self.assertEqual(repo_sources[0].title, "github_list_issues: alice/routewise")
        self.assertEqual(repo_sources[0].similarity, 1.0)

        # With file/directory path
        file_sources = extract_github_grounding_sources(
            "github_read_file_contents",
            {"owner": "alice", "repo": "routewise", "path": "README.md"},
            {"status": "success", "decoded_text": "# RouteWise"},
        )
        self.assertEqual(len(file_sources), 1)
        self.assertEqual(file_sources[0].chunk_id, "alice/routewise")
        self.assertEqual(file_sources[0].document_id, "github_read_file_contents")
        self.assertEqual(file_sources[0].title, "github_read_file_contents: alice/routewise (README.md)")

    def test_classify_and_raise_gemini_api_error(self) -> None:
        """6. Verifies Gemini API error status codes map to expected domain exceptions."""
        cases = [
            (401, AuthenticationError),
            (403, AuthenticationError),
            (429, RateLimitError),
            (500, TransientServerError),
            (502, TransientServerError),
            (503, TransientServerError),
            (504, TransientServerError),
            (400, InvalidRequestError),
            (404, InvalidRequestError),
            (418, TransientServerError),
        ]
        for code, expected_exc in cases:
            with self.subTest(code=code):
                api_err = errors.APIError(code, f"Test error {code}")
                with self.assertRaises(expected_exc) as ctx:
                    classify_and_raise_gemini_api_error(api_err)
                self.assertEqual(ctx.exception.status_code, code)

    def test_chat_service_delegates_to_shared_helpers(self) -> None:
        """7. Verifies existing ChatService helper methods delegate correctly."""
        service = ChatService(client=MagicMock(), rag_service=MagicMock())

        self.assertIn("RouteWise AI's GitHub Assistant", GITHUB_SYSTEM_INSTRUCTION)

        schema_input = {"properties": {"user_id": {"type": "string"}, "repo": {"type": "string"}}, "required": ["repo", "user_id"]}
        with patch("app.services.chat_service.clean_schema_for_gemini", wraps=clean_schema_for_gemini) as spy_clean:
            cleaned = service._clean_schema_for_gemini(schema_input)
            spy_clean.assert_called_once_with(schema_input)
            self.assertEqual(cleaned, {"type": "OBJECT", "properties": {"repo": {"type": "STRING"}}, "required": ["repo"]})

        mcp_tools = [SimpleNamespace(name="github_list_repositories", description="List repos", input_schema=schema_input)]
        with patch("app.services.chat_service.build_gemini_github_tools", wraps=build_gemini_github_tools) as spy_build:
            tools = service._build_gemini_tools(mcp_tools)
            spy_build.assert_called_once_with(mcp_tools)
            self.assertEqual(len(tools), 1)

        call_result = SimpleNamespace(is_error=False, content=[SimpleNamespace(text='{"status": "ok"}')])
        with patch("app.services.chat_service.parse_mcp_call_result", wraps=parse_mcp_call_result) as spy_parse:
            parsed = ChatService._parse_mcp_call_result(call_result)
            spy_parse.assert_called_once_with(call_result)
            self.assertEqual(parsed, {"status": "ok"})

        api_err = errors.APIError(429, "Quota exceeded")
        with patch("app.services.chat_service.classify_and_raise_gemini_api_error", wraps=classify_and_raise_gemini_api_error) as spy_err:
            with self.assertRaises(RateLimitError):
                service._classify_and_raise_api_error(api_err)
            spy_err.assert_called_once_with(api_err)

    def test_no_circular_imports_across_chat_service_helpers_and_graph(self) -> None:
        """8. Verifies importing chat_service, github_chat_helpers, and app.graph in any order has no circular imports."""
        scripts = [
            "import app.services.github_chat_helpers, app.services.chat_service, app.graph",
            "import app.graph, app.services.chat_service, app.services.github_chat_helpers",
            "import app.services.chat_service, app.graph, app.services.github_chat_helpers",
        ]
        for script in scripts:
            with self.subTest(script=script):
                proc = subprocess.run(
                    [sys.executable, "-c", script],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"Import order failed ({script}): stdout={proc.stdout}, stderr={proc.stderr}",
                )


if __name__ == "__main__":
    unittest.main()
