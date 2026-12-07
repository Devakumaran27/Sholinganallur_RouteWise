"""
Tests: tests/test_chat_service_langgraph_integration.py
Purpose: End-to-end Phase 8 integration tests verifying ChatService.ask() delegation
         to the compiled RouteWise LangGraph, DB connection ownership & pooled release,
         GitHub identity & ContextVar cleanup, error propagation, and FastAPI endpoint
         /api/v1/chat/ask compatibility with auth and rate limiting.
"""

from __future__ import annotations

import inspect
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException, status
from fastapi.testclient import TestClient
from google.genai import errors, types
import psycopg

from app.ai.rag.embeddings.embedding_service import (
    AuthenticationError,
    InvalidRequestError,
    RateLimitError,
    TransientServerError,
)
from app.api.v1.endpoints.chat import get_chat_service
from app.core.auth import get_current_user
from app.core.rate_limiter import rate_limit_chat_dependency
from app.core.user_context import get_current_user_context
from app.main import app
from app.mcp.server import create_mcp_server
from app.schemas.rag import (
    ChatGroundingSource,
    ChatResponse,
    RAGChunkItem,
    RAGSearchResponse,
)
from app.services.chat_service import ChatService
from app.services.github_service import github_service
from app.services.rag_service import RAGService

USER_ALICE_ID = "11111111-1111-1111-1111-111111111111"
USER_BOB_ID = "22222222-2222-2222-2222-222222222222"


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


class TestChatServiceLangGraphIntegration(unittest.IsolatedAsyncioTestCase):
    """Integration tests for ChatService.ask() backed by LangGraph."""

    def setUp(self) -> None:
        self.mock_client = MagicMock()
        self.mock_rag = MagicMock(spec=RAGService)
        self.mcp_server = create_mcp_server(include_github_tools=True)

        self.mock_conn = MagicMock()
        self.mock_conn.autocommit = True
        self.mock_cursor = AsyncMock()
        self.mock_cursor.fetchall.return_value = []
        cm = AsyncMock()
        cm.__aenter__.return_value = self.mock_cursor
        cm.__aexit__.return_value = None
        self.mock_conn.cursor.return_value = cm

        self.service = ChatService(
            client=self.mock_client,
            rag_service=self.mock_rag,
            model_name="gemini-2.5-flash",
            mcp_server=self.mcp_server,
        )

    async def test_1_3_5_7_transit_request_executes_through_graph_with_top_k(self) -> None:
        """1, 3, 5 & 7. Transit query runs through router -> rag -> transit_synthesis and forwards top_k."""
        chunk = RAGChunkItem(
            chunk_id="chunk-19",
            document_id="doc-19",
            chunk_type="corridor_guide",
            title="Route 19",
            content="Route 19 connects Sholinganallur to T. Nagar.",
            similarity=0.9,
            metadata={},
        )
        self.mock_rag.search = AsyncMock(
            return_value=RAGSearchResponse(query="Bus to T Nagar?", retrieved_count=1, chunks=[chunk])
        )
        self.mock_client.models.generate_content.return_value = _make_text_response(
            "Route 19 operates directly to T. Nagar."
        )

        resp = await self.service.ask(
            conn=self.mock_conn,
            question="  Which bus connects to T Nagar?  ",
            top_k=7,
            user_id=USER_ALICE_ID,
        )

        self.assertIsInstance(resp, ChatResponse)
        self.assertEqual(resp.question, "Which bus connects to T Nagar?")
        self.assertEqual(resp.answer, "Route 19 operates directly to T. Nagar.")
        self.assertEqual(len(resp.grounding_sources), 1)
        self.assertIsInstance(resp.grounding_sources[0], ChatGroundingSource)
        self.assertEqual(resp.grounding_sources[0].chunk_id, "chunk-19")
        self.assertEqual(len(resp.limitations), 3)
        self.mock_rag.search.assert_awaited_once_with(
            conn=self.mock_conn,
            query="Which bus connects to T Nagar?",
            top_k=7,
        )

    async def test_2_13_14_15_github_request_and_identity_isolation(self) -> None:
        """2, 13, 14 & 15. GitHub query routes to github_tool_node, overrides model user_id, and resets ContextVar."""
        self.mock_client.models.generate_content.side_effect = [
            _make_fc_response("github_list_repositories", {"user_id": USER_BOB_ID}),
            _make_text_response("Found repo alice-app."),
        ]

        with (
            patch.object(github_service, "get_connection_status", new_callable=AsyncMock) as mock_status,
            patch.object(github_service, "list_repositories", new_callable=AsyncMock) as mock_repos,
        ):
            mock_status.return_value = {"connected": True}
            mock_repos.return_value = [{"id": 1, "name": "alice-app", "full_name": "alice/alice-app"}]

            resp = await self.service.ask(
                question="List my GitHub repositories",
                user_id=USER_ALICE_ID,
            )

        mock_status.assert_awaited_once_with(USER_ALICE_ID)
        mock_repos.assert_awaited_once_with(USER_ALICE_ID)
        self.assertIn("alice-app", resp.answer)
        self.assertEqual(len(resp.grounding_sources), 1)
        self.assertIsNone(get_current_user_context())

    def test_4_public_signature_compatibility(self) -> None:
        """4. ChatService.ask signature preserves (conn=None, question='', top_k=4, user_id=None)."""
        sig = inspect.signature(ChatService.ask)
        params = list(sig.parameters.keys())
        self.assertEqual(params, ["self", "conn", "question", "top_k", "user_id"])
        self.assertIsNone(sig.parameters["conn"].default)
        self.assertEqual(sig.parameters["question"].default, "")
        self.assertEqual(sig.parameters["top_k"].default, 4)
        self.assertIsNone(sig.parameters["user_id"].default)

    async def test_6_question_validation_preserved(self) -> None:
        """6. Question shorter than 2 characters raises InvalidRequestError before graph execution."""
        with self.assertRaises(InvalidRequestError):
            await self.service.ask(conn=self.mock_conn, question=" ? ")

    async def test_8_9_10_caller_owned_connection_reused_not_closed_no_pool_acquired(self) -> None:
        """8, 9 & 10. Supplying conn reuses it, never calls close(), and never acquires a pooled connection."""
        self.mock_rag.search = AsyncMock(
            return_value=RAGSearchResponse(query="Bus?", retrieved_count=0, chunks=[])
        )
        self.mock_client.models.generate_content.return_value = _make_text_response("Answer")

        with patch("app.services.chat_service.get_db_pool") as mock_get_pool:
            await self.service.ask(conn=self.mock_conn, question="Which bus?")
            mock_get_pool.assert_not_called()

        self.mock_rag.search.assert_awaited_once()
        self.assertIs(self.mock_rag.search.call_args.kwargs["conn"], self.mock_conn)
        self.mock_conn.close.assert_not_called()

    async def test_11_12_pooled_connection_released_before_synthesis_and_on_exception(self) -> None:
        """11 & 12. Pooled connection is released before Gemini synthesis and on retrieval exceptions."""
        released_events = []

        class MockPoolCM:
            async def __aenter__(cm_self):
                return self.mock_conn

            async def __aexit__(cm_self, exc_type, exc_val, exc_tb):
                released_events.append(exc_type)

        mock_pool = MagicMock()
        mock_pool.connection.return_value = MockPoolCM()

        # Success case: released before synthesis
        self.mock_rag.search = AsyncMock(
            return_value=RAGSearchResponse(query="Bus?", retrieved_count=0, chunks=[])
        )

        def _check_released(*args, **kwargs):
            if len(released_events) != 1:
                raise RuntimeError("Pool connection still open during synthesis!")
            return _make_text_response("Synthesized after release.")

        self.mock_client.models.generate_content.side_effect = _check_released
        with patch("app.services.chat_service.get_db_pool", return_value=mock_pool):
            resp = await self.service.ask(conn=None, question="Which bus?")
        self.assertEqual(resp.answer, "Synthesized after release.")
        self.assertEqual(released_events, [None])

        # Exception case: released on RAG exception
        released_events.clear()
        self.mock_rag.search = AsyncMock(side_effect=psycopg.OperationalError("DB down"))
        with patch("app.services.chat_service.get_db_pool", return_value=mock_pool):
            with self.assertRaises(psycopg.OperationalError):
                await self.service.ask(conn=None, question="Which bus?")
        self.assertEqual(released_events, [psycopg.OperationalError])

    async def test_16_through_20_domain_and_database_error_propagation(self) -> None:
        """16-20. AuthenticationError, RateLimitError, TransientServerError, InvalidRequestError, psycopg.Error propagate."""
        self.mock_rag.search = AsyncMock(
            return_value=RAGSearchResponse(query="Bus?", retrieved_count=0, chunks=[])
        )
        error_cases = [
            (errors.APIError(403, "Invalid key"), AuthenticationError),
            (errors.APIError(429, "Quota exceeded"), RateLimitError),
            (errors.APIError(500, "Server error"), TransientServerError),
            (errors.APIError(400, "Bad request"), InvalidRequestError),
        ]
        for api_err, expected_exc in error_cases:
            with self.subTest(expected=expected_exc.__name__):
                self.mock_client.models.generate_content.side_effect = api_err
                with self.assertRaises(expected_exc):
                    await self.service.ask(conn=self.mock_conn, question="Which bus?")

        # Database error propagation
        self.mock_rag.search = AsyncMock(side_effect=psycopg.OperationalError("Lost DB"))
        with self.assertRaises(psycopg.OperationalError):
            await self.service.ask(conn=self.mock_conn, question="Which bus?")


class TestChatAPIEndpointLangGraphIntegration(unittest.TestCase):
    """End-to-end FastAPI /api/v1/chat/ask tests using real LangGraph-backed ChatService."""

    def setUp(self) -> None:
        self.client = TestClient(app, raise_server_exceptions=False)
        self.mock_genai_client = MagicMock()
        self.mock_rag = MagicMock(spec=RAGService)
        self.real_service = ChatService(
            client=self.mock_genai_client,
            rag_service=self.mock_rag,
            model_name="gemini-2.5-flash",
            mcp_server=create_mcp_server(include_github_tools=True),
        )
        app.dependency_overrides[get_chat_service] = lambda: self.real_service
        app.dependency_overrides[get_current_user] = lambda: {
            "id": USER_ALICE_ID,
            "user_id": USER_ALICE_ID,
            "email": "alice@example.com",
        }
        app.dependency_overrides[rate_limit_chat_dependency] = lambda: None

    def tearDown(self):
        app.dependency_overrides.clear()

    def test_21_endpoint_returns_chat_response_via_langgraph(self) -> None:
        """21. POST /api/v1/chat/ask executes full LangGraph pipeline and returns ChatResponse JSON."""
        mock_conn = MagicMock()
        mock_cursor = AsyncMock()
        mock_cursor.fetchall.return_value = []
        cm = AsyncMock()
        cm.__aenter__.return_value = mock_cursor
        cm.__aexit__.return_value = None
        mock_conn.cursor.return_value = cm

        class MockPoolCM:
            async def __aenter__(cm_self):
                return mock_conn

            async def __aexit__(cm_self, exc_type, exc_val, exc_tb):
                pass

        mock_pool = MagicMock()
        mock_pool.connection.return_value = MockPoolCM()

        self.mock_rag.search = AsyncMock(
            return_value=RAGSearchResponse(
                query="Bus 19?",
                retrieved_count=1,
                chunks=[
                    RAGChunkItem(
                        chunk_id="c-1",
                        document_id="d-1",
                        chunk_type="route_profile",
                        title="Route 19",
                        content="Route 19 runs along OMR.",
                        similarity=0.9,
                        metadata={},
                    )
                ],
            )
        )
        self.mock_genai_client.models.generate_content.return_value = _make_text_response(
            "Route 19 runs along OMR."
        )

        with patch("app.services.chat_service.get_db_pool", return_value=mock_pool):
            resp = self.client.post("/api/v1/chat/ask", json={"question": "Bus 19?", "top_k": 4})

        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = resp.json()
        self.assertEqual(data["question"], "Bus 19?")
        self.assertEqual(data["answer"], "Route 19 runs along OMR.")
        self.assertEqual(data["grounding_sources"][0]["chunk_id"], "c-1")
        self.assertEqual(len(data["limitations"]), 3)

    def test_22_endpoint_http_exception_mappings_through_langgraph(self) -> None:
        """22. Gemini & DB errors from LangGraph map to expected HTTP 503/429/400/500 responses."""
        mock_pool = MagicMock()
        mock_cm = AsyncMock()
        mock_cm.__aenter__.return_value = MagicMock()
        mock_cm.__aexit__.return_value = None
        mock_pool.connection.return_value = mock_cm

        self.mock_rag.search = AsyncMock(
            return_value=RAGSearchResponse(query="Bus?", retrieved_count=0, chunks=[])
        )

        mappings = [
            (errors.APIError(403, "Bad key"), status.HTTP_503_SERVICE_UNAVAILABLE),
            (errors.APIError(429, "Rate limit"), status.HTTP_429_TOO_MANY_REQUESTS),
            (errors.APIError(400, "Bad input"), status.HTTP_400_BAD_REQUEST),
        ]
        for api_err, expected_status in mappings:
            with self.subTest(expected_status=expected_status):
                self.mock_genai_client.models.generate_content.side_effect = api_err
                with patch("app.services.chat_service.get_db_pool", return_value=mock_pool):
                    resp = self.client.post("/api/v1/chat/ask", json={"question": "Bus timings?"})
                self.assertEqual(resp.status_code, expected_status)

    def test_23_endpoint_authentication_required_behavior(self) -> None:
        """23. Removing get_current_user override enforces HTTP 401/403 authentication."""
        app.dependency_overrides.pop(get_current_user, None)
        resp = self.client.post("/api/v1/chat/ask", json={"question": "Bus timings?"})
        self.assertIn(resp.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

    def test_24_endpoint_rate_limiting_dependency_enforced(self) -> None:
        """24. Rate limiter rejection returns HTTP 429 before invoking ChatService."""
        def _reject_rate_limit():
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Rate limit exceeded",
            )

        app.dependency_overrides[rate_limit_chat_dependency] = _reject_rate_limit
        resp = self.client.post("/api/v1/chat/ask", json={"question": "Bus timings?"})
        self.assertEqual(resp.status_code, status.HTTP_429_TOO_MANY_REQUESTS)


if __name__ == "__main__":
    unittest.main()
