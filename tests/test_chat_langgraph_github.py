"""
Tests: tests/test_chat_langgraph_github.py
Purpose: Isolated unit and graph-routing tests for app.graph.nodes.github_tool_node
         and conditional GitHub routing in app.graph.graph.
         Covers auth rejection, connection guidance, single/multi-turn MCP tool loops,
         IDOR prevention, invalid tool validation, 5-iteration exhaustion + synthesis,
         ContextVar cleanup on success and exception, and RAG/GitHub graph isolation.
"""

from __future__ import annotations

import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from google.genai import errors, types

from app.ai.rag.embeddings.embedding_service import RateLimitError
from app.core.user_context import get_current_user_context
from app.graph.graph import build_routewise_graph
from app.graph.nodes.github_tool_node import create_github_tool_node
from app.graph.state import RouteWiseState
from app.mcp.server import create_mcp_server
from app.services.github_service import github_service

USER_ALICE_ID = "11111111-1111-1111-1111-111111111111"
USER_BOB_ID = "22222222-2222-2222-2222-222222222222"


def _make_fc_response(tool_name: str, args: dict) -> types.GenerateContentResponse:
    """Helper creating a mock Gemini response requesting a function call."""
    fc = types.FunctionCall(name=tool_name, args=args)
    part = types.Part(function_call=fc)
    content = types.Content(role="model", parts=[part])
    candidate = types.Candidate(content=content)
    return types.GenerateContentResponse(candidates=[candidate])


def _make_text_response(text: str) -> types.GenerateContentResponse:
    """Helper creating a mock Gemini response providing final text."""
    part = types.Part.from_text(text=text)
    content = types.Content(role="model", parts=[part])
    candidate = types.Candidate(content=content)
    return types.GenerateContentResponse(candidates=[candidate])


class TestGitHubToolNode(unittest.IsolatedAsyncioTestCase):
    """Unit tests for create_github_tool_node."""

    def setUp(self) -> None:
        self.mock_client = MagicMock()
        self.mcp_server = create_mcp_server(include_github_tools=True)
        self.mock_status_checker = AsyncMock(return_value={"connected": True})

    async def test_1_missing_user_id_rejects_github_execution(self) -> None:
        """1. Missing user_id rejects GitHub access before checking status or calling Gemini."""
        node = create_github_tool_node(
            client=self.mock_client,
            mcp_server=self.mcp_server,
            github_status_checker=self.mock_status_checker,
        )
        updates = await node({"question": "List my GitHub repositories", "user_id": None})

        self.assertIn("Authentication is required", updates["answer"])
        self.assertEqual(updates["grounding_sources"], [])
        self.assertEqual(updates["tool_iterations"], 0)
        self.mock_status_checker.assert_not_called()
        self.mock_client.models.generate_content.assert_not_called()

    async def test_2_unconnected_github_account_returns_guidance(self) -> None:
        """2. Unconnected GitHub account returns /plugins connection guidance."""
        self.mock_status_checker = AsyncMock(return_value={"connected": False})
        node = create_github_tool_node(
            client=self.mock_client,
            mcp_server=self.mcp_server,
            github_status_checker=self.mock_status_checker,
        )
        updates = await node({"question": "List my repos", "user_id": USER_ALICE_ID})

        self.assertIn("Plugins page (/plugins)", updates["answer"])
        self.assertEqual(updates["structured_context"], {"github_status": "not_connected"})
        self.assertEqual(updates["tool_iterations"], 0)
        self.mock_client.models.generate_content.assert_not_called()

    async def test_3_direct_gemini_answer_without_function_calls(self) -> None:
        """3. Direct Gemini text answer without function calls completes in 1 iteration."""
        self.mock_client.models.generate_content.return_value = _make_text_response(
            "You can ask me about your repositories, issues, or pull requests."
        )
        node = create_github_tool_node(
            client=self.mock_client,
            mcp_server=self.mcp_server,
            model_name="gemini-2.5-flash",
            github_status_checker=self.mock_status_checker,
        )
        updates = await node({"question": "What GitHub actions can you perform?", "user_id": USER_ALICE_ID})

        self.assertIn("repositories, issues, or pull requests", updates["answer"])
        self.assertEqual(updates["tool_iterations"], 1)
        self.assertEqual(updates["tool_calls"], [])
        self.assertEqual(updates["tool_results"], [])
        self.assertIsNone(updates["structured_context"])

    async def test_4_single_successful_mcp_tool_call(self) -> None:
        """4. Single MCP tool call executes, extracts grounding sources, and synthesizes answer."""
        self.mock_client.models.generate_content.side_effect = [
            _make_fc_response("github_list_repositories", {}),
            _make_text_response("You have 1 repository: alice/routewise."),
        ]
        node = create_github_tool_node(
            client=self.mock_client,
            mcp_server=self.mcp_server,
            github_status_checker=self.mock_status_checker,
        )

        with patch.object(github_service, "list_repositories", new_callable=AsyncMock) as mock_repos:
            mock_repos.return_value = [
                {"id": 101, "name": "routewise", "full_name": "alice/routewise"}
            ]
            updates = await node({"question": "List my GitHub repos", "user_id": USER_ALICE_ID})

        mock_repos.assert_awaited_once_with(USER_ALICE_ID)
        self.assertIn("alice/routewise", updates["answer"])
        self.assertEqual(updates["tool_iterations"], 2)
        self.assertEqual(len(updates["tool_calls"]), 1)
        self.assertEqual(updates["tool_calls"][0]["tool"], "github_list_repositories")
        self.assertEqual(updates["tool_results"][0]["status"], "success")
        self.assertEqual(len(updates["grounding_sources"]), 1)
        self.assertEqual(updates["grounding_sources"][0].document_id, "alice/routewise")

    async def test_5_multiple_sequential_tool_call_rounds(self) -> None:
        """5. Multiple sequential tool rounds execute and accumulate calls, results, and citations."""
        self.mock_client.models.generate_content.side_effect = [
            _make_fc_response(
                "github_read_repository_files",
                {"owner": "alice", "repo": "routewise", "path": ""},
            ),
            _make_fc_response(
                "github_read_file_contents",
                {"owner": "alice", "repo": "routewise", "path": "README.md"},
            ),
            _make_text_response("The repository contains README.md describing RouteWise."),
        ]
        node = create_github_tool_node(
            client=self.mock_client,
            mcp_server=self.mcp_server,
            github_status_checker=self.mock_status_checker,
        )

        with (
            patch.object(github_service, "list_repository_files", new_callable=AsyncMock) as mock_files,
            patch.object(github_service, "read_file_contents", new_callable=AsyncMock) as mock_read,
        ):
            mock_files.return_value = [{"name": "README.md", "type": "file", "path": "README.md"}]
            mock_read.return_value = {"decoded_text": "# RouteWise", "size": 11}
            updates = await node({"question": "Explain repo architecture", "user_id": USER_ALICE_ID})

        self.assertEqual(updates["tool_iterations"], 3)
        self.assertEqual(len(updates["tool_calls"]), 2)
        self.assertEqual(len(updates["tool_results"]), 2)
        self.assertEqual(len(updates["grounding_sources"]), 2)
        self.assertEqual(len(updates["structured_context"]["github_tools_executed"]), 2)

    async def test_6_and_7_trusted_user_id_replaces_model_generated_user_id(self) -> None:
        """6 & 7. Model-generated user_id is stripped and replaced with trusted server user_id."""
        self.mock_client.models.generate_content.side_effect = [
            _make_fc_response("github_list_repositories", {"user_id": USER_BOB_ID}),
            _make_text_response("Listed Alice's repositories."),
        ]
        node = create_github_tool_node(
            client=self.mock_client,
            mcp_server=self.mcp_server,
            github_status_checker=self.mock_status_checker,
        )

        with patch.object(github_service, "list_repositories", new_callable=AsyncMock) as mock_repos:
            mock_repos.return_value = [{"id": 1, "name": "alice-repo", "full_name": "alice/alice-repo"}]
            updates = await node({"question": "List my repos", "user_id": USER_ALICE_ID})

        # Service must be called strictly with Alice's trusted ID, never Bob's
        mock_repos.assert_awaited_once_with(USER_ALICE_ID)
        # Logged args must not retain user_id
        self.assertNotIn("user_id", updates["tool_calls"][0]["args"])

    async def test_8_invalid_tool_name_handled_safely_without_mcp_execution(self) -> None:
        """8. Unregistered or non-GitHub tool names are rejected before mcp_server.call_tool."""
        self.mock_client.models.generate_content.side_effect = [
            _make_fc_response("calculate_crowd_risk", {"date": "2026-12-01"}),
            _make_text_response("That tool is not available for GitHub queries."),
        ]
        node = create_github_tool_node(
            client=self.mock_client,
            mcp_server=self.mcp_server,
            github_status_checker=self.mock_status_checker,
        )

        with patch.object(self.mcp_server, "call_tool", new_callable=AsyncMock) as spy_call:
            updates = await node({"question": "Check my repos", "user_id": USER_ALICE_ID})
            spy_call.assert_not_called()

        self.assertEqual(updates["tool_results"][0]["status"], "error")
        self.assertIn("Unknown or unauthorized GitHub tool", updates["tool_results"][0]["message"])

    async def test_9_mcp_tool_execution_errors_preserve_behavior(self) -> None:
        """9. MCP tool errors are serialized to error dicts and passed back to Gemini."""
        self.mock_client.models.generate_content.side_effect = [
            _make_fc_response("github_get_repository_details", {"owner": "alice", "repo": "missing"}),
            _make_text_response("Repository alice/missing could not be found."),
        ]
        node = create_github_tool_node(
            client=self.mock_client,
            mcp_server=self.mcp_server,
            github_status_checker=self.mock_status_checker,
        )

        with patch.object(self.mcp_server, "call_tool", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = MagicMock(
                is_error=True,
                content=[MagicMock(text="Not Found")],
            )
            updates = await node({"question": "Inspect alice/missing repo", "user_id": USER_ALICE_ID})

        self.assertEqual(updates["tool_results"][0], {"status": "error", "message": "Not Found"})
        self.assertIn("could not be found", updates["answer"])

    async def test_10_and_11_five_iteration_limit_and_final_synthesis(self) -> None:
        """10 & 11. Loop stops after 5 tool iterations and executes 1 final synthesis call."""
        self.mock_client.models.generate_content.side_effect = [
            _make_fc_response("github_list_repositories", {}),
            _make_fc_response("github_list_repositories", {}),
            _make_fc_response("github_list_repositories", {}),
            _make_fc_response("github_list_repositories", {}),
            _make_fc_response("github_list_repositories", {}),
            _make_text_response("Final summary after 5 iterations."),
        ]
        node = create_github_tool_node(
            client=self.mock_client,
            mcp_server=self.mcp_server,
            github_status_checker=self.mock_status_checker,
        )

        with patch.object(self.mcp_server, "call_tool", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = MagicMock(
                is_error=False,
                content=[MagicMock(text=json.dumps({"status": "success", "repositories": []}))],
            )
            updates = await node({"question": "List repos", "user_id": USER_ALICE_ID})

        self.assertEqual(updates["tool_iterations"], 5)
        self.assertEqual(self.mock_client.models.generate_content.call_count, 6)
        self.assertEqual(updates["answer"], "Final summary after 5 iterations.")

    async def test_12_contextvar_cleanup_after_success(self) -> None:
        """12. ContextVar current_user_id is cleanly reset to None after successful execution."""
        observed_contexts = []

        async def _capture_context_and_list(user_id: str):
            observed_contexts.append(get_current_user_context())
            return []

        self.mock_client.models.generate_content.side_effect = [
            _make_fc_response("github_list_repositories", {}),
            _make_text_response("Done."),
        ]
        node = create_github_tool_node(
            client=self.mock_client,
            mcp_server=self.mcp_server,
            github_status_checker=self.mock_status_checker,
        )

        self.assertIsNone(get_current_user_context())
        with patch.object(github_service, "list_repositories", side_effect=_capture_context_and_list):
            await node({"question": "List repos", "user_id": USER_ALICE_ID})

        self.assertEqual(observed_contexts, [USER_ALICE_ID])
        self.assertIsNone(get_current_user_context())

    async def test_13_contextvar_cleanup_after_exceptions(self) -> None:
        """13. ContextVar current_user_id is cleanly reset to None even when Gemini raises."""
        api_err = errors.APIError(429, "Quota exceeded")
        self.mock_client.models.generate_content.side_effect = api_err
        node = create_github_tool_node(
            client=self.mock_client,
            mcp_server=self.mcp_server,
            github_status_checker=self.mock_status_checker,
        )

        self.assertIsNone(get_current_user_context())
        with self.assertRaises(RateLimitError):
            await node({"question": "List repos", "user_id": USER_ALICE_ID})

        self.assertIsNone(get_current_user_context())

    async def test_14_unrelated_state_fields_are_preserved(self) -> None:
        """14. Node does not mutate input state and returns only GitHub update keys."""
        self.mock_client.models.generate_content.return_value = _make_text_response("Answer")
        node = create_github_tool_node(
            client=self.mock_client,
            mcp_server=self.mcp_server,
            github_status_checker=self.mock_status_checker,
        )
        state: RouteWiseState = {
            "question": "List my repos",
            "user_id": USER_ALICE_ID,
            "top_k": 7,
            "request_id": "req-abc-123",
            "intent": "github_tool",
            "routing_reason": "Matched GitHub keywords",
        }
        snapshot = dict(state)
        updates = await node(state)

        self.assertEqual(state, snapshot)
        self.assertNotIn("question", updates)
        self.assertNotIn("user_id", updates)
        self.assertNotIn("top_k", updates)
        self.assertNotIn("request_id", updates)
        self.assertNotIn("intent", updates)
        self.assertNotIn("retrieved_chunks", updates)


class TestGitHubGraphRouting(unittest.IsolatedAsyncioTestCase):
    """Integration tests for router_node -> conditional -> rag_node / github_tool_node."""

    def setUp(self) -> None:
        self.mock_rag_node = AsyncMock(
            return_value={
                "retrieved_chunks": [],
                "structured_context": {"verified_direct_routes_to_t_nagar": []},
                "grounding_sources": [],
            }
        )
        self.mock_github_node = AsyncMock(
            return_value={
                "answer": "GitHub answer",
                "grounding_sources": [],
                "structured_context": None,
                "tool_calls": [],
                "tool_results": [],
                "tool_iterations": 1,
            }
        )

        async def _rag_wrapper(state: RouteWiseState) -> dict:
            return await self.mock_rag_node(state)

        async def _github_wrapper(state: RouteWiseState) -> dict:
            return await self.mock_github_node(state)

        self.graph = build_routewise_graph(
            rag_node=_rag_wrapper,
            github_tool_node=_github_wrapper,
        )

    async def test_15_transit_queries_bypass_github_node_and_hit_rag_node(self) -> None:
        """15 & 17. Transit queries route to rag_node and bypass github_tool_node."""
        result = await self.graph.ainvoke(
            {
                "question": "Which bus connects Sholinganallur to T. Nagar?",
                "top_k": 4,
                "user_id": USER_ALICE_ID,
                "request_id": "req-transit-1",
            }
        )

        self.assertEqual(result["intent"], "transit_rag")
        self.assertEqual(result["request_id"], "req-transit-1")
        self.mock_rag_node.assert_awaited_once()
        self.mock_github_node.assert_not_called()

    async def test_16_github_queries_reach_github_node_and_bypass_rag_node(self) -> None:
        """16. GitHub queries route to github_tool_node and bypass rag_node."""
        result = await self.graph.ainvoke(
            {
                "question": "List my GitHub repositories and open pull requests",
                "top_k": 4,
                "user_id": USER_ALICE_ID,
                "request_id": "req-gh-1",
            }
        )

        self.assertEqual(result["intent"], "github_tool")
        self.assertEqual(result["answer"], "GitHub answer")
        self.assertEqual(result["request_id"], "req-gh-1")
        self.mock_github_node.assert_awaited_once()
        self.mock_rag_node.assert_not_called()


if __name__ == "__main__":
    unittest.main()
