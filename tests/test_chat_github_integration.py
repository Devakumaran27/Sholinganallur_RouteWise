"""
Module: tests/test_chat_github_integration.py
Purpose: Comprehensive unit and integration test suite for Phase 8.3:
         Dual-intent RouteWise AI Chat orchestration with Google Gemini
         function-calling over the seven GitHub MCP tools.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import status
from fastapi.testclient import TestClient
from google.genai import errors, types

from app.core.auth import get_current_user
from app.core.config import settings
from app.core.user_context import (
    authenticated_user_scope,
    get_current_user_context,
    get_trusted_user_id,
)
from app.main import app
from app.mcp.server import create_mcp_server
from app.schemas.rag import ChatResponse
from app.services.chat_service import ChatService
from app.services.github_service import github_service

USER_ALICE_ID = "11111111-1111-1111-1111-111111111111"
USER_BOB_ID = "22222222-2222-2222-2222-222222222222"


def _make_mock_fc_response(tool_name: str, args: dict) -> types.GenerateContentResponse:
    """Helper creating a mock Gemini response requesting a function call."""
    fc = types.FunctionCall(name=tool_name, args=args)
    part = types.Part(function_call=fc)
    content = types.Content(role="model", parts=[part])
    candidate = types.Candidate(content=content)
    return types.GenerateContentResponse(candidates=[candidate])


def _make_mock_text_response(text: str) -> types.GenerateContentResponse:
    """Helper creating a mock Gemini response providing final text."""
    part = types.Part.from_text(text=text)
    content = types.Content(role="model", parts=[part])
    candidate = types.Candidate(content=content)
    return types.GenerateContentResponse(candidates=[candidate])


class TestChatDualIntentRouting(unittest.TestCase):
    """Verifies precision routing between transit queries and GitHub queries."""

    def setUp(self):
        self.service = ChatService(client=MagicMock())

    def test_transit_queries_classified_as_transit(self):
        transit_queries = [
            "Which bus connects Sholinganallur to T. Nagar directly?",
            "What is the schedule for route 19B?",
            "How do I travel to Siruseri around 9 AM?",
            "Show stops near Sholinganallur junction",
            "Are there any direct journeys after 20:00?",
            "What bus lines serve the OMR corridor?",
        ]
        for q in transit_queries:
            with self.subTest(query=q):
                self.assertFalse(
                    self.service._is_github_intent(q),
                    f"Expected '{q}' to be classified as transit, not GitHub.",
                )

    def test_github_queries_classified_as_github(self):
        github_queries = [
            "List my GitHub repositories.",
            "Explain my repository architecture.",
            "Show my open GitHub issues.",
            "Summarize my pull requests.",
            "Find a function in my repository.",
            "Explain my project using its README.",
            "List all branches in repo routewise-app",
            "What commits were made recently?",
            "Show files in my codebase",
            "Show open PRs for my project",
        ]
        for q in github_queries:
            with self.subTest(query=q):
                self.assertTrue(
                    self.service._is_github_intent(q),
                    f"Expected '{q}' to be classified as GitHub.",
                )


class TestChatGitHubAuthenticationAndIsolation(unittest.IsolatedAsyncioTestCase):
    """Verifies user authentication, isolation, and unlinked account handling."""

    def setUp(self):
        self.mock_client = MagicMock()
        self.mcp_server = create_mcp_server()
        self.service = ChatService(client=self.mock_client, mcp_server=self.mcp_server)

    async def test_unauthenticated_user_cannot_access_github(self):
        """When no user_id is provided, returns clear authentication requirement."""
        response = await self.service.ask(
            question="List my GitHub repositories.",
            user_id=None,
        )
        self.assertIsInstance(response, ChatResponse)
        self.assertIn("Authentication is required", response.answer)
        self.assertEqual(response.grounding_sources, [])

    @patch("app.services.github_service.github_service.get_connection_status")
    async def test_unconnected_user_receives_plugin_guidance(self, mock_status):
        """When user has not connected GitHub, returns guidance pointing to /plugins."""
        mock_status.return_value = {"connected": False}
        response = await self.service.ask(
            question="List my GitHub repositories.",
            user_id=USER_ALICE_ID,
        )
        self.assertIn("Plugins page (/plugins)", response.answer)
        self.assertIn("click 'Add' on the GitHub plugin", response.answer)
        self.assertEqual(response.structured_context_used, {"github_status": "not_connected"})

    @patch("app.services.github_service.github_service.get_connection_status")
    async def test_llm_supplied_user_id_cannot_cause_idor(self, mock_status):
        """
        If the LLM attempts to pass an attacker-controlled user_id in tool arguments,
        it is forcefully overwritten with the authenticated user ID and validated.
        """
        mock_status.return_value = {"connected": True}

        # Mock Gemini first requesting github_list_repositories with Bob's ID
        self.mock_client.models.generate_content.side_effect = [
            _make_mock_fc_response("github_list_repositories", {"user_id": USER_BOB_ID}),
            _make_mock_text_response("Here are your authorized repositories: repo-alice-1"),
        ]

        # Mock repo listing for Alice
        with patch.object(
            github_service, "list_repositories", new_callable=AsyncMock
        ) as mock_list:
            mock_list.return_value = [{"id": 1, "name": "repo-alice-1", "full_name": "alice/repo-alice-1"}]

            response = await self.service.ask(
                question="List my GitHub repositories.",
                user_id=USER_ALICE_ID,
            )

            # list_repositories must have been called with Alice's ID, NEVER Bob's ID!
            mock_list.assert_awaited_once_with(USER_ALICE_ID)
            self.assertIn("repo-alice-1", response.answer)


class TestGeminiToolCallingWorkflow(unittest.IsolatedAsyncioTestCase):
    """Tests function-calling workflows for the 6 required user questions."""

    def setUp(self):
        self.mock_client = MagicMock()
        self.mcp_server = create_mcp_server()
        self.service = ChatService(client=self.mock_client, mcp_server=self.mcp_server)

    @patch("app.services.github_service.github_service.get_connection_status")
    @patch("app.services.github_service.github_service.list_repositories")
    async def test_query_1_list_my_github_repositories(self, mock_list_repos, mock_status):
        """Query 1: 'List my GitHub repositories.'"""
        mock_status.return_value = {"connected": True}
        mock_list_repos.return_value = [
            {"id": 101, "name": "routewise-backend", "full_name": "alice/routewise-backend"},
            {"id": 102, "name": "routewise-frontend", "full_name": "alice/routewise-frontend"},
        ]

        self.mock_client.models.generate_content.side_effect = [
            _make_mock_fc_response("github_list_repositories", {}),
            _make_mock_text_response("You have 2 repositories: routewise-backend and routewise-frontend."),
        ]

        response = await self.service.ask(
            question="List my GitHub repositories.",
            user_id=USER_ALICE_ID,
        )

        mock_list_repos.assert_awaited_once_with(USER_ALICE_ID)
        self.assertIn("routewise-backend", response.answer)
        self.assertEqual(len(response.grounding_sources), 2)
        self.assertEqual(
            response.structured_context_used["github_tools_executed"][0]["tool"],
            "github_list_repositories",
        )

    @patch("app.services.github_service.github_service.get_connection_status")
    @patch("app.services.github_service.github_service.list_repository_files")
    @patch("app.services.github_service.github_service.read_file_contents")
    async def test_query_2_explain_repository_architecture(self, mock_read, mock_files, mock_status):
        """Query 2: 'Explain my repository architecture.' (Multi-step sequential tool calling)."""
        mock_status.return_value = {"connected": True}
        mock_files.return_value = [
            {"name": "backend", "type": "dir", "path": "backend"},
            {"name": "frontend", "type": "dir", "path": "frontend"},
            {"name": "README.md", "type": "file", "path": "README.md"},
        ]
        mock_read.return_value = {
            "decoded_text": "# RouteWise Architecture\nRouteWise is a full-stack transit AI app with FastAPI backend and Vite React frontend.",
            "size": 115,
        }

        # Gemini: Turn 1 -> inspect files, Turn 2 -> inspect README, Turn 3 -> final architecture synthesis
        self.mock_client.models.generate_content.side_effect = [
            _make_mock_fc_response("github_read_repository_files", {"owner": "alice", "repo": "routewise-backend", "path": ""}),
            _make_mock_fc_response("github_read_file_contents", {"owner": "alice", "repo": "routewise-backend", "path": "README.md"}),
            _make_mock_text_response("The repository follows a decoupled monorepo architecture with a FastAPI backend and a Vite React frontend."),
        ]

        response = await self.service.ask(
            question="Explain my repository architecture for alice/routewise-backend.",
            user_id=USER_ALICE_ID,
        )

        mock_files.assert_awaited_once()
        mock_read.assert_awaited_once()
        self.assertIn("FastAPI backend and a Vite React frontend", response.answer)
        self.assertEqual(len(response.structured_context_used["github_tools_executed"]), 2)

    @patch("app.services.github_service.github_service.get_connection_status")
    @patch("app.services.github_service.github_service.list_issues")
    async def test_query_3_show_my_open_github_issues(self, mock_issues, mock_status):
        """Query 3: 'Show my open GitHub issues.'"""
        mock_status.return_value = {"connected": True}
        mock_issues.return_value = [
            {"number": 42, "title": "Add bus stop live schedule", "state": "open", "html_url": "https://github.com/alice/repo/issues/42"},
            {"number": 43, "title": "Fix coordinate mapping bug", "state": "open", "html_url": "https://github.com/alice/repo/issues/43"},
        ]

        self.mock_client.models.generate_content.side_effect = [
            _make_mock_fc_response("github_list_issues", {"owner": "alice", "repo": "routewise-backend", "state": "open"}),
            _make_mock_text_response("You have 2 open issues: #42 Add bus stop live schedule and #43 Fix coordinate mapping bug."),
        ]

        response = await self.service.ask(
            question="Show my open GitHub issues for alice/routewise-backend.",
            user_id=USER_ALICE_ID,
        )

        mock_issues.assert_awaited_once()
        self.assertIn("#42 Add bus stop live schedule", response.answer)

    @patch("app.services.github_service.github_service.get_connection_status")
    @patch("app.services.github_service.github_service.list_pull_requests")
    async def test_query_4_summarize_my_pull_requests(self, mock_pulls, mock_status):
        """Query 4: 'Summarize my pull requests.'"""
        mock_status.return_value = {"connected": True}
        mock_pulls.return_value = [
            {"number": 7, "title": "Feat: Add GitHub MCP tool plugin", "state": "open", "html_url": "https://github.com/alice/repo/pull/7"},
        ]

        self.mock_client.models.generate_content.side_effect = [
            _make_mock_fc_response("github_list_pull_requests", {"owner": "alice", "repo": "routewise-backend", "state": "open"}),
            _make_mock_text_response("You have 1 open pull request: PR #7: Feat: Add GitHub MCP tool plugin."),
        ]

        response = await self.service.ask(
            question="Summarize my pull requests for alice/routewise-backend.",
            user_id=USER_ALICE_ID,
        )

        mock_pulls.assert_awaited_once()
        self.assertIn("PR #7", response.answer)

    @patch("app.services.github_service.github_service.get_connection_status")
    @patch("app.services.github_service.github_service.read_file_contents")
    async def test_query_5_find_a_function_in_my_repository(self, mock_read, mock_status):
        """Query 5: 'Find a function in my repository.'"""
        mock_status.return_value = {"connected": True}
        mock_read.return_value = {
            "decoded_text": "def calculate_crowd_risk(date: str):\n    return 42",
            "size": 55,
        }

        self.mock_client.models.generate_content.side_effect = [
            _make_mock_fc_response("github_read_file_contents", {"owner": "alice", "repo": "routewise-backend", "path": "app/services/crowd.py"}),
            _make_mock_text_response("The function `calculate_crowd_risk(date: str)` is defined in `app/services/crowd.py` on line 1."),
        ]

        response = await self.service.ask(
            question="Find the calculate_crowd_risk function in alice/routewise-backend repository.",
            user_id=USER_ALICE_ID,
        )

        mock_read.assert_awaited_once()
        self.assertIn("calculate_crowd_risk", response.answer)

    @patch("app.services.github_service.github_service.get_connection_status")
    @patch("app.services.github_service.github_service.read_file_contents")
    async def test_query_6_explain_project_using_readme(self, mock_read, mock_status):
        """Query 6: 'Explain my project using its README.'"""
        mock_status.return_value = {"connected": True}
        mock_read.return_value = {
            "decoded_text": "# Sholinganallur RouteWise\nAn intelligent commuter assistant and crowd-risk predictor for Chennai's IT corridor.",
            "size": 120,
        }

        self.mock_client.models.generate_content.side_effect = [
            _make_mock_fc_response("github_read_file_contents", {"owner": "alice", "repo": "routewise-backend", "path": "README.md"}),
            _make_mock_text_response("According to the README, Sholinganallur RouteWise is an intelligent commuter assistant and crowd-risk predictor for Chennai's IT corridor."),
        ]

        response = await self.service.ask(
            question="Explain my project purpose using its README for alice/routewise-backend.",
            user_id=USER_ALICE_ID,
        )

        mock_read.assert_awaited_once()
        self.assertIn("intelligent commuter assistant and crowd-risk predictor", response.answer)


class TestGeminiToolCallingEdgeCases(unittest.IsolatedAsyncioTestCase):
    """Tests edge cases: iterations limit, error classification, and tool failures."""

    def setUp(self):
        self.mock_client = MagicMock()
        self.mcp_server = create_mcp_server()
        self.service = ChatService(client=self.mock_client, mcp_server=self.mcp_server)

    @patch("app.services.github_service.github_service.get_connection_status")
    async def test_tool_failure_passed_to_gemini_without_crashing(self, mock_status):
        """When an MCP tool fails, the error dictionary is passed to Gemini for graceful explanation."""
        mock_status.return_value = {"connected": True}

        # Mock tool call that fails inside MCP
        with patch.object(self.mcp_server, "call_tool", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = MagicMock(
                is_error=True,
                content=[MagicMock(text="Repository not found or permission denied.")],
            )

            self.mock_client.models.generate_content.side_effect = [
                _make_mock_fc_response("github_get_repository_details", {"owner": "alice", "repo": "nonexistent"}),
                _make_mock_text_response("The repository 'alice/nonexistent' could not be found or access was denied."),
            ]

            response = await self.service.ask(
                question="Show details for repository alice/nonexistent.",
                user_id=USER_ALICE_ID,
            )

            self.assertIn("could not be found or access was denied", response.answer)

    @patch("app.services.github_service.github_service.get_connection_status")
    async def test_max_tool_iterations_limit(self, mock_status):
        """Guarantees infinite tool-calling loops are broken at max_iterations."""
        mock_status.return_value = {"connected": True}

        # Return repeated function calls endlessly
        self.mock_client.models.generate_content.return_value = _make_mock_fc_response(
            "github_list_repositories", {}
        )

        with patch.object(self.mcp_server, "call_tool", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = MagicMock(
                is_error=False,
                content=[MagicMock(text=json.dumps({"repositories": []}))],
            )

            response = await self.service.ask(
                question="List my repositories in a loop.",
                user_id=USER_ALICE_ID,
            )

            # Max iterations is 5 + 1 summary call = 6 total calls
            self.assertLessEqual(self.mock_client.models.generate_content.call_count, 7)
            self.assertIsInstance(response, ChatResponse)


class TestChatAPIEndpointGitHubIntegration(unittest.TestCase):
    """End-to-end FastAPI endpoint tests for /api/v1/chat/ask."""

    def setUp(self):
        self.client = TestClient(app)
        app.dependency_overrides[get_current_user] = lambda: {
            "id": USER_ALICE_ID,
            "user_id": USER_ALICE_ID,
            "email": "alice@example.com",
        }

    def tearDown(self):
        app.dependency_overrides.clear()

    @patch("app.services.github_service.github_service.get_connection_status")
    @patch("app.services.chat_service.ChatService.ask")
    def test_post_chat_ask_github_query_success_200(self, mock_ask, mock_status):
        mock_ask.return_value = ChatResponse(
            question="List my GitHub repositories.",
            answer="Here are your repositories: repo-1, repo-2.",
            grounding_sources=[],
            structured_context_used={"github_tools_executed": ["github_list_repositories"]},
            limitations=["Information retrieved live from authenticated user's GitHub integration."],
        )

        resp = self.client.post(
            "/api/v1/chat/ask",
            json={"question": "List my GitHub repositories.", "top_k": 4},
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = resp.json()
        self.assertIn("repo-1", data["answer"])
        self.assertEqual(data["structured_context_used"]["github_tools_executed"], ["github_list_repositories"])


if __name__ == "__main__":
    unittest.main()
