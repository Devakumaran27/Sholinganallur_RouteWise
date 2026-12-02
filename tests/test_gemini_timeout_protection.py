"""
Tests: tests/test_gemini_timeout_protection.py
Purpose: Focused B6.2 tests verifying bounded Gemini HTTP timeouts via google-genai
         HttpOptions, httpx/httpx2 timeout exception handling, transit retry & exhaustion
         to HTTP 503, GitHub tool-loop timeout without duplicate MCP calls, GitHub
         post-5-iteration fallback preservation, and ChatService._build_graph() wiring.
"""

from __future__ import annotations

import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import status
from fastapi.testclient import TestClient
from google.genai import types
import httpx
import httpx2

from app.ai.rag.embeddings.embedding_service import TransientServerError
from app.api.v1.endpoints.chat import get_chat_service
from app.core.auth import get_current_user
from app.core.config import settings
from app.core.rate_limiter import rate_limit_chat_dependency
from app.graph.nodes.github_tool_node import create_github_tool_node
from app.graph.nodes.transit_synthesis_node import create_transit_synthesis_node
from app.main import app
from app.mcp.server import create_mcp_server
from app.schemas.rag import RAGSearchResponse
from app.services.chat_service import ChatService
from app.services.rag_service import RAGService

USER_ALICE_ID = "11111111-1111-1111-1111-111111111111"


def _make_fc_response(tool_name: str, args: dict) -> types.GenerateContentResponse:
    fc = types.FunctionCall(name=tool_name, args=args)
    part = types.Part(function_call=fc)
    content = types.Content(role="model", parts=[part])
    candidate = types.Candidate(content=content)
    return types.GenerateContentResponse(candidates=[candidate])


def _make_text_response(text: str) -> types.GenerateContentResponse:
    part = types.Part.from_text(text=text)
    content = types.Content(role="model", parts=[part])
    candidate = types.Candidate(content=content)
    return types.GenerateContentResponse(candidates=[candidate])


class TestGeminiTimeoutProtection(unittest.IsolatedAsyncioTestCase):
    """Tests bounded Gemini HTTP timeouts across ChatService, Transit, and GitHub nodes."""

    def test_1_chat_service_constructs_client_with_bounded_default_timeout(self) -> None:
        """1. ChatService.__init__ passes HttpOptions(timeout=GEMINI_CHAT_TIMEOUT_MS) to genai.Client."""
        with patch("app.services.chat_service.genai.Client") as mock_client_cls:
            ChatService(
                rag_service=MagicMock(spec=RAGService),
                api_key="test-key-123",
            )

        mock_client_cls.assert_called_once()
        kwargs = mock_client_cls.call_args.kwargs
        self.assertEqual(kwargs["api_key"], "test-key-123")
        self.assertIsInstance(kwargs["http_options"], types.HttpOptions)
        self.assertEqual(kwargs["http_options"].timeout, settings.GEMINI_CHAT_TIMEOUT_MS)
        self.assertEqual(settings.GEMINI_CHAT_TIMEOUT_MS, 30000)
        self.assertEqual(settings.GEMINI_GITHUB_TIMEOUT_MS, 45000)

    async def test_2_transit_generation_receives_configured_timeout(self) -> None:
        """2. Transit synthesis node passes http_options.timeout in GenerateContentConfig."""
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = _make_text_response("Route 19.")

        node = create_transit_synthesis_node(client=mock_client, timeout_ms=25000)
        await node({"question": "Bus 19?", "retrieved_chunks": [], "structured_context": None})

        config = mock_client.models.generate_content.call_args.kwargs["config"]
        self.assertIsInstance(config.http_options, types.HttpOptions)
        self.assertEqual(config.http_options.timeout, 25000)

    async def test_3_transit_retries_httpx_and_httpx2_timeout_exceptions(self) -> None:
        """3. Transit synthesis retries httpx.ReadTimeout and httpx2.ReadTimeout and recovers."""
        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = [
            httpx.ReadTimeout(""),
            httpx2.ReadTimeout(""),
            _make_text_response("Recovered after transport timeouts."),
        ]

        node = create_transit_synthesis_node(client=mock_client, max_retries=2)
        with patch("app.graph.nodes.transit_synthesis_node.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            updates = await node({"question": "Bus 19?", "retrieved_chunks": [], "structured_context": None})

        self.assertEqual(updates["answer"], "Recovered after transport timeouts.")
        self.assertEqual(mock_client.models.generate_content.call_count, 3)
        self.assertEqual([c.args[0] for c in mock_sleep.await_args_list], [2.0, 4.0])

    async def test_4_transit_retry_exhaustion_raises_transient_server_error(self) -> None:
        """4. Transit timeout exhaustion raises TransientServerError."""
        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = httpx2.ReadTimeout("")

        node = create_transit_synthesis_node(client=mock_client, max_retries=2)
        with patch("app.graph.nodes.transit_synthesis_node.asyncio.sleep", new_callable=AsyncMock):
            with self.assertRaises(TransientServerError):
                await node({"question": "Bus 19?", "retrieved_chunks": [], "structured_context": None})

        self.assertEqual(mock_client.models.generate_content.call_count, 3)

    async def test_5_github_tool_generation_receives_configured_timeout(self) -> None:
        """5. GitHub tool node passes http_options.timeout in GenerateContentConfig."""
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = _make_text_response("GitHub info.")
        mcp_server = create_mcp_server(include_github_tools=True)

        node = create_github_tool_node(
            client=mock_client,
            mcp_server=mcp_server,
            github_status_checker=AsyncMock(return_value={"connected": True}),
            timeout_ms=45000,
        )
        await node({"question": "List repos", "user_id": USER_ALICE_ID})

        config = mock_client.models.generate_content.call_args.kwargs["config"]
        self.assertIsInstance(config.http_options, types.HttpOptions)
        self.assertEqual(config.http_options.timeout, 45000)

    async def test_6_github_tool_loop_timeout_does_not_repeat_mcp_call(self) -> None:
        """6. Timeout on GitHub generation raises TransientServerError without retrying or repeating MCP calls."""
        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = [
            _make_fc_response("github_list_repositories", {}),
            httpx.ReadTimeout("raw-internal-socket-detail"),
        ]
        mcp_server = create_mcp_server(include_github_tools=True)

        node = create_github_tool_node(
            client=mock_client,
            mcp_server=mcp_server,
            github_status_checker=AsyncMock(return_value={"connected": True}),
        )

        with patch.object(mcp_server, "call_tool", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = MagicMock(
                is_error=False,
                content=[MagicMock(text=json.dumps({"status": "success", "repositories": []}))],
            )
            with self.assertRaises(TransientServerError) as ctx:
                await node({"question": "List repos", "user_id": USER_ALICE_ID})

            # MCP tool was only called once for turn 1; turn 2 timeout did not repeat it
            mock_call.assert_awaited_once()
            self.assertNotIn("raw-internal-socket-detail", str(ctx.exception))

        self.assertEqual(mock_client.models.generate_content.call_count, 2)

    async def test_7_github_final_synthesis_timeout_preserves_deterministic_fallback(self) -> None:
        """7. Timeout on final synthesis after 5 iterations returns deterministic fallback string."""
        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = [
            _make_fc_response("github_list_repositories", {}),
            _make_fc_response("github_list_repositories", {}),
            _make_fc_response("github_list_repositories", {}),
            _make_fc_response("github_list_repositories", {}),
            _make_fc_response("github_list_repositories", {}),
            httpx2.ReadTimeout("Final synthesis timed out"),
        ]
        mcp_server = create_mcp_server(include_github_tools=True)

        node = create_github_tool_node(
            client=mock_client,
            mcp_server=mcp_server,
            github_status_checker=AsyncMock(return_value={"connected": True}),
        )

        with patch.object(mcp_server, "call_tool", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = MagicMock(
                is_error=False,
                content=[MagicMock(text=json.dumps({"status": "success", "repositories": []}))],
            )
            updates = await node({"question": "List repos", "user_id": USER_ALICE_ID})

        self.assertEqual(
            updates["answer"],
            "Completed maximum tool execution steps. Information was retrieved from GitHub.",
        )

    def test_8_chat_service_build_graph_passes_timeouts_to_both_nodes(self) -> None:
        """8. ChatService._build_graph() forwards GEMINI_CHAT_TIMEOUT_MS and GEMINI_GITHUB_TIMEOUT_MS."""
        service = ChatService(
            client=MagicMock(),
            rag_service=MagicMock(spec=RAGService),
            mcp_server=MagicMock(),
        )
        with (
            patch("app.graph.nodes.transit_synthesis_node.create_transit_synthesis_node") as spy_transit,
            patch("app.graph.nodes.github_tool_node.create_github_tool_node") as spy_github,
            patch("app.graph.graph.build_routewise_graph") as spy_graph,
        ):
            spy_transit.return_value = MagicMock()
            spy_github.return_value = MagicMock()
            service._build_graph()

        self.assertEqual(spy_transit.call_args.kwargs["timeout_ms"], settings.GEMINI_CHAT_TIMEOUT_MS)
        self.assertEqual(spy_github.call_args.kwargs["timeout_ms"], settings.GEMINI_GITHUB_TIMEOUT_MS)
        spy_graph.assert_called_once()


class TestGeminiTimeoutAPIMapping(unittest.TestCase):
    """Tests HTTP 503 mapping on /api/v1/chat/ask for transit timeout exhaustion."""

    def setUp(self) -> None:
        self.client = TestClient(app, raise_server_exceptions=False)
        self.mock_genai_client = MagicMock()
        self.mock_rag = MagicMock(spec=RAGService)
        self.service = ChatService(
            client=self.mock_genai_client,
            rag_service=self.mock_rag,
            model_name="gemini-2.5-flash",
            mcp_server=create_mcp_server(include_github_tools=True),
        )
        app.dependency_overrides[get_chat_service] = lambda: self.service
        app.dependency_overrides[get_current_user] = lambda: {
            "id": USER_ALICE_ID,
            "user_id": USER_ALICE_ID,
            "email": "alice@example.com",
        }
        app.dependency_overrides[rate_limit_chat_dependency] = lambda: None

    def tearDown(self) -> None:
        app.dependency_overrides.clear()

    def test_9_transit_timeout_exhaustion_returns_http_503(self) -> None:
        """9. Exhausting retries on httpx2.ReadTimeout maps to HTTP 503 on POST /api/v1/chat/ask."""
        mock_pool = MagicMock()
        cm = AsyncMock()
        cm.__aenter__.return_value = MagicMock()
        cm.__aexit__.return_value = None
        mock_pool.connection.return_value = cm

        self.mock_rag.search = AsyncMock(
            return_value=RAGSearchResponse(query="Bus?", retrieved_count=0, chunks=[])
        )
        self.mock_genai_client.models.generate_content.side_effect = httpx2.ReadTimeout("")

        with (
            patch("app.services.chat_service.get_db_pool", return_value=mock_pool),
            patch("app.graph.nodes.transit_synthesis_node.asyncio.sleep", new_callable=AsyncMock),
        ):
            resp = self.client.post("/api/v1/chat/ask", json={"question": "Bus timings?"})

        self.assertEqual(resp.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertIn("temporarily unavailable", resp.json()["detail"].lower())


if __name__ == "__main__":
    unittest.main()
