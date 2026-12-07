"""
Tests: tests/test_chat_langgraph_transit_synthesis.py
Purpose: Unit and graph-integration tests for app.graph.nodes.transit_synthesis_node
         and end-to-end transit branch (router_node -> rag_node -> transit_synthesis_node -> END).
         Covers prompt construction, Gemini config/model preservation, asyncio.to_thread,
         transient error retries and exhaustion, non-transient error classification,
         empty RAG evidence, GTFS limitations, grounding-source preservation, and
         DB connection release before synthesis begins.
"""

from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from google.genai import errors

from app.ai.prompts.transit_qa import TRANSIT_SYSTEM_INSTRUCTION
from app.ai.rag.embeddings.embedding_service import (
    AuthenticationError,
    InvalidRequestError,
    RateLimitError,
    TransientServerError,
)
from app.core.config import settings
from app.graph.graph import build_routewise_graph
from app.graph.nodes.rag_node import create_rag_node
from app.graph.nodes.transit_synthesis_node import (
    TRANSIT_LIMITATIONS,
    create_transit_synthesis_node,
)
from app.graph.state import RouteWiseState
from app.schemas.rag import ChatGroundingSource, RAGChunkItem, RAGSearchResponse
from app.services.rag_service import RAGService


class TestTransitSynthesisNode(unittest.IsolatedAsyncioTestCase):
    """Unit tests for create_transit_synthesis_node."""

    def setUp(self) -> None:
        self.mock_client = MagicMock()
        self.sample_chunk = RAGChunkItem(
            chunk_id="chunk-omr-19",
            document_id="doc-omr-guide",
            chunk_type="corridor_guide",
            title="OMR Route 19 Guide",
            content="Route 19 connects Sholinganallur to T. Nagar directly.",
            similarity=0.91,
            metadata={"corridor": "OMR"},
        )
        self.sample_source = ChatGroundingSource(
            chunk_id="chunk-omr-19",
            document_id="doc-omr-guide",
            title="OMR Route 19 Guide",
            similarity=0.91,
        )
        self.sample_structured = {
            "verified_direct_routes_to_t_nagar": [
                {"route_number": "19", "total_direct_trips": 115}
            ]
        }

    async def test_1_through_6_and_12_successful_synthesis_prompt_and_config(self) -> None:
        """1-6 & 12. Verifies answer generation, prompt contents, system instruction, model/config, and 3 GTFS limitations."""
        mock_resp = MagicMock()
        mock_resp.text = "  Route 19 connects Sholinganallur to T. Nagar directly.  "
        self.mock_client.models.generate_content.return_value = mock_resp

        node = create_transit_synthesis_node(client=self.mock_client)
        state: RouteWiseState = {
            "question": "Which bus connects Sholinganallur to T. Nagar?",
            "retrieved_chunks": [self.sample_chunk],
            "structured_context": self.sample_structured,
            "grounding_sources": [self.sample_source],
        }

        updates = await node(state)

        self.assertEqual(updates["answer"], "Route 19 connects Sholinganallur to T. Nagar directly.")
        self.assertEqual(updates["limitations"], list(TRANSIT_LIMITATIONS))
        self.assertEqual(len(updates["limitations"]), 3)

        call_kwargs = self.mock_client.models.generate_content.call_args.kwargs
        self.assertEqual(call_kwargs["model"], settings.GEMINI_CHAT_MODEL)

        prompt_sent = call_kwargs["contents"]
        self.assertIn("Which bus connects Sholinganallur to T. Nagar?", prompt_sent)
        self.assertIn("chunk-omr-19", prompt_sent)
        self.assertIn("Route 19 connects Sholinganallur to T. Nagar directly.", prompt_sent)
        self.assertIn("VERIFIED DIRECT ROUTES TO T NAGAR", prompt_sent)

        config = call_kwargs["config"]
        self.assertEqual(config.system_instruction, TRANSIT_SYSTEM_INSTRUCTION)
        self.assertEqual(config.temperature, settings.GEMINI_CHAT_TEMPERATURE)
        self.assertEqual(config.max_output_tokens, settings.GEMINI_CHAT_MAX_TOKENS)

    async def test_7_blocking_gemini_call_runs_through_asyncio_to_thread(self) -> None:
        """7. Verifies Gemini generate_content is offloaded via asyncio.to_thread."""
        mock_resp = MagicMock()
        mock_resp.text = "Grounded answer."
        self.mock_client.models.generate_content.return_value = mock_resp

        node = create_transit_synthesis_node(client=self.mock_client)
        with patch("app.graph.nodes.transit_synthesis_node.asyncio.to_thread", new_callable=AsyncMock) as mock_to_thread:
            mock_to_thread.return_value = mock_resp
            updates = await node({"question": "Bus 19?", "retrieved_chunks": [], "structured_context": None})

        mock_to_thread.assert_awaited_once()
        self.assertIs(mock_to_thread.call_args.args[0], self.mock_client.models.generate_content)
        self.assertEqual(updates["answer"], "Grounded answer.")

    async def test_8_transient_api_error_retry_and_recovery(self) -> None:
        """8. Verifies transient HTTP 503 APIError triggers exponential backoff retry and succeeds."""
        mock_resp = MagicMock()
        mock_resp.text = "Recovered after 503."
        self.mock_client.models.generate_content.side_effect = [
            errors.APIError(503, "Service unavailable"),
            mock_resp,
        ]

        node = create_transit_synthesis_node(client=self.mock_client, max_retries=2)
        with patch("app.graph.nodes.transit_synthesis_node.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            updates = await node({"question": "Bus 19?", "retrieved_chunks": [], "structured_context": None})

        self.assertEqual(updates["answer"], "Recovered after 503.")
        self.assertEqual(self.mock_client.models.generate_content.call_count, 2)
        mock_sleep.assert_awaited_once_with(2.0)

    async def test_9_transient_retry_exhaustion_raises_transient_server_error(self) -> None:
        """9. Verifies exhausting retries on HTTP 503 raises TransientServerError."""
        self.mock_client.models.generate_content.side_effect = errors.APIError(503, "Still down")

        node = create_transit_synthesis_node(client=self.mock_client, max_retries=2)
        with patch("app.graph.nodes.transit_synthesis_node.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            with self.assertRaises(TransientServerError):
                await node({"question": "Bus 19?", "retrieved_chunks": [], "structured_context": None})

        self.assertEqual(self.mock_client.models.generate_content.call_count, 3)
        self.assertEqual([c.args[0] for c in mock_sleep.await_args_list], [2.0, 4.0])

    async def test_10_non_transient_api_error_classification(self) -> None:
        """10. Verifies non-transient API errors map to AuthenticationError, RateLimitError, InvalidRequestError."""
        cases = [
            (403, AuthenticationError),
            (429, RateLimitError),
            (400, InvalidRequestError),
        ]
        for code, expected_exc in cases:
            with self.subTest(code=code):
                self.mock_client.models.generate_content.side_effect = errors.APIError(code, f"Err {code}")
                node = create_transit_synthesis_node(client=self.mock_client, max_retries=2)
                with self.assertRaises(expected_exc):
                    await node({"question": "Bus 19?", "retrieved_chunks": [], "structured_context": None})

    async def test_11_empty_rag_evidence_behavior(self) -> None:
        """11. Empty RAG chunks and None structured context still build valid prompt and synthesize answer."""
        mock_resp = MagicMock()
        mock_resp.text = "The Sholinganallur transit dataset does not contain information regarding Mars."
        self.mock_client.models.generate_content.return_value = mock_resp

        node = create_transit_synthesis_node(client=self.mock_client)
        updates = await node({"question": "How do I travel to Mars?", "retrieved_chunks": [], "structured_context": None})

        prompt_sent = self.mock_client.models.generate_content.call_args.kwargs["contents"]
        self.assertIn("(No matching knowledge documents retrieved.)", prompt_sent)
        self.assertIn("does not contain information", updates["answer"])

    async def test_13_unrelated_state_fields_unchanged_and_no_mutation(self) -> None:
        """13. Input state is not mutated and only answer + limitations are returned."""
        mock_resp = MagicMock()
        mock_resp.text = "Answer"
        self.mock_client.models.generate_content.return_value = mock_resp

        node = create_transit_synthesis_node(client=self.mock_client)
        state: RouteWiseState = {
            "question": "Bus 19?",
            "user_id": "user-123",
            "top_k": 4,
            "request_id": "req-99",
            "intent": "transit_rag",
            "retrieved_chunks": [self.sample_chunk],
            "grounding_sources": [self.sample_source],
            "structured_context": self.sample_structured,
        }
        snapshot = dict(state)
        updates = await node(state)

        self.assertEqual(state, snapshot)
        self.assertEqual(set(updates.keys()), {"answer", "limitations"})


class TestTransitEndToEndGraph(unittest.IsolatedAsyncioTestCase):
    """Tests router_node -> rag_node -> transit_synthesis_node -> END transition and DB lifecycle."""

    async def test_14_15_16_rag_before_synthesis_connection_released_and_sources_preserved(self) -> None:
        """14, 15 & 16. Verifies execution order, DB connection release before Gemini call, and grounding_sources survival."""
        execution_order = []
        connection_released = False
        mock_conn = MagicMock()

        class MockPoolCM:
            async def __aenter__(cm_self):
                execution_order.append("db_acquired")
                return mock_conn

            async def __aexit__(cm_self, exc_type, exc_val, exc_tb):
                nonlocal connection_released
                connection_released = True
                execution_order.append("db_released")

        mock_pool = MagicMock()
        mock_pool.connection.return_value = MockPoolCM()

        sample_chunk = RAGChunkItem(
            chunk_id="chunk-omr-01",
            document_id="doc-omr",
            chunk_type="corridor_guide",
            title="OMR Route 19",
            content="Direct route 19.",
            similarity=0.88,
            metadata={},
        )
        mock_rag = MagicMock(spec=RAGService)

        async def _rag_search(*args, **kwargs):
            execution_order.append("rag_search")
            return RAGSearchResponse(query="Bus 19?", retrieved_count=1, chunks=[sample_chunk])

        mock_rag.search = AsyncMock(side_effect=_rag_search)
        mock_context_fetcher = AsyncMock(return_value={"verified_direct_routes_to_t_nagar": [{"route_number": "19"}]})

        mock_client = MagicMock()

        def _gemini_check_released(*args, **kwargs):
            execution_order.append("gemini_synthesis")
            if not connection_released:
                raise RuntimeError("Database connection was still held during Gemini synthesis!")
            resp = MagicMock()
            resp.text = "Route 19 connects Sholinganallur to T. Nagar."
            return resp

        mock_client.models.generate_content.side_effect = _gemini_check_released

        rag_node = create_rag_node(
            rag_service=mock_rag,
            pool_getter=lambda: mock_pool,
            structured_context_fetcher=mock_context_fetcher,
        )
        synthesis_node = create_transit_synthesis_node(client=mock_client)
        graph = build_routewise_graph(
            rag_node=rag_node,
            transit_synthesis_node=synthesis_node,
        )

        result = await graph.ainvoke(
            {
                "question": "Which bus connects Sholinganallur to T. Nagar?",
                "top_k": 4,
                "user_id": "passenger-1",
                "request_id": "req-e2e-1",
            }
        )

        self.assertTrue(connection_released)
        self.assertEqual(execution_order, ["db_acquired", "rag_search", "db_released", "gemini_synthesis"])
        self.assertEqual(result["intent"], "transit_rag")
        self.assertEqual(result["answer"], "Route 19 connects Sholinganallur to T. Nagar.")
        self.assertEqual(len(result["grounding_sources"]), 1)
        self.assertEqual(result["grounding_sources"][0].chunk_id, "chunk-omr-01")
        self.assertEqual(result["limitations"], list(TRANSIT_LIMITATIONS))
        self.assertEqual(result["request_id"], "req-e2e-1")


if __name__ == "__main__":
    unittest.main()
