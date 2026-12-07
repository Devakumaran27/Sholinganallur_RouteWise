"""
Tests: tests/test_rag_embedding_performance.py
Purpose: Focused B6.1 tests verifying non-blocking asyncio.to_thread query embedding,
         precomputation before pooled DB checkout, single-embedding guarantee,
         backward-compatible 3-arg fallback, caller-owned connection non-closure,
         and unchanged retrieval/keyword behavior.
"""

from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from pgvector import Vector

from app.ai.rag.embeddings.embedding_service import RateLimitError
from app.graph.nodes.rag_node import create_rag_node
from app.schemas.rag import RAGChunkItem, RAGSearchResponse
from app.services.chat_service import ChatService
from app.services.rag_service import RAGService


class TestRAGServiceNonBlockingEmbedding(unittest.IsolatedAsyncioTestCase):
    """Tests RAGService.search() thread offloading and precomputed query_embedding support."""

    def setUp(self) -> None:
        self.mock_embedding_service = MagicMock()
        self.dummy_vector = [0.02] * 768
        self.mock_embedding_service.embed_query.return_value = self.dummy_vector
        self.rag_service = RAGService(embedding_service=self.mock_embedding_service)

        self.mock_conn = MagicMock()
        self.mock_cursor = AsyncMock()
        self.mock_cursor.fetchall.return_value = [
            {
                "chunk_id": "chunk-1",
                "document_id": "doc-1",
                "chunk_type": "corridor_guide",
                "title": "Route 19",
                "content": "Direct bus 19.",
                "metadata": {},
                "similarity": 0.9,
            }
        ]
        cm = AsyncMock()
        cm.__aenter__.return_value = self.mock_cursor
        cm.__aexit__.return_value = None
        self.mock_conn.cursor.return_value = cm

    async def test_1_search_offloads_embedding_via_asyncio_to_thread_when_omitted(self) -> None:
        """1. RAGService.search() offloads embed_query via asyncio.to_thread when query_embedding is omitted."""
        with patch("app.services.rag_service.asyncio.to_thread", new_callable=AsyncMock) as mock_to_thread:
            mock_to_thread.return_value = self.dummy_vector
            resp = await self.rag_service.search(
                conn=self.mock_conn,
                query="Which bus to T Nagar?",
                top_k=3,
            )

        mock_to_thread.assert_awaited_once_with(
            self.mock_embedding_service.embed_query,
            "Which bus to T Nagar?",
        )
        self.assertEqual(resp.retrieved_count, 1)

    async def test_2_and_3_supplying_query_embedding_skips_embed_and_passes_vector(self) -> None:
        """2 & 3. Supplying query_embedding skips embed_query and passes pgvector.Vector to SQL."""
        precomputed = [0.05] * 768
        resp = await self.rag_service.search(
            conn=self.mock_conn,
            query="Which bus to T Nagar?",
            top_k=2,
            query_embedding=precomputed,
        )

        self.mock_embedding_service.embed_query.assert_not_called()
        params = self.mock_cursor.execute.call_args[0][1]
        self.assertIsInstance(params["vector"], Vector)
        self.assertEqual(len(params["vector"].to_list()), 768)
        self.assertEqual(resp.retrieved_count, 1)
        self.assertEqual(resp.chunks[0].chunk_id, "chunk-1")


class TestRAGNodeEmbeddingBeforeCheckout(unittest.IsolatedAsyncioTestCase):
    """Tests rag_node pre-checkout embedding, single-call guarantee, and fallback compatibility."""

    async def test_4_and_6_embedding_generated_before_pooled_checkout_and_only_once(self) -> None:
        """4 & 6. Embedding runs via asyncio.to_thread BEFORE pool.connection() and only once."""
        events = []
        mock_embedding_service = MagicMock()
        precomputed_vec = [0.03] * 768

        def _embed_query(q: str):
            events.append(("embed_query", q))
            return precomputed_vec

        mock_embedding_service.embed_query.side_effect = _embed_query
        real_rag_service = RAGService(embedding_service=mock_embedding_service)

        mock_conn = MagicMock()
        mock_cursor = AsyncMock()
        mock_cursor.fetchall.return_value = [
            {
                "chunk_id": "c-19",
                "document_id": "d-19",
                "chunk_type": "route_profile",
                "title": "Route 19",
                "content": "Direct bus 19.",
                "metadata": {},
                "similarity": 0.88,
            }
        ]
        cm = AsyncMock()
        cm.__aenter__.return_value = mock_cursor
        cm.__aexit__.return_value = None
        mock_conn.cursor.return_value = cm

        class MockPoolCM:
            async def __aenter__(cm_self):
                events.append(("pool_enter", None))
                return mock_conn

            async def __aexit__(cm_self, exc_type, exc_val, exc_tb):
                events.append(("pool_exit", exc_type))

        mock_pool = MagicMock()
        mock_pool.connection.return_value = MockPoolCM()

        async def _context_fetcher(ts, q):
            events.append(("gtfs_context", q))
            return {"verified_direct_routes_to_t_nagar": [{"route_number": "19"}]}

        node = create_rag_node(
            rag_service=real_rag_service,
            pool_getter=lambda: mock_pool,
            structured_context_fetcher=_context_fetcher,
            query_embedder=real_rag_service.embedding_service.embed_query,
        )

        updates = await node({"question": "  Which bus to T Nagar?  ", "top_k": 4})

        # Embedding ran strictly before pool checkout, and only once
        self.assertEqual(mock_embedding_service.embed_query.call_count, 1)
        self.assertEqual(events[0], ("embed_query", "Which bus to T Nagar?"))
        self.assertEqual(events[1], ("pool_enter", None))
        self.assertEqual(events[2], ("gtfs_context", "Which bus to T Nagar?"))
        self.assertEqual(events[3], ("pool_exit", None))
        self.assertEqual(len(updates["retrieved_chunks"]), 1)
        self.assertIn("verified_direct_routes_to_t_nagar", updates["structured_context"])

    async def test_5_embedding_failure_prevents_database_connection_checkout(self) -> None:
        """5. When query_embedder raises, pool.connection() is never entered."""
        mock_embedding_service = MagicMock()
        mock_embedding_service.embed_query.side_effect = RateLimitError("Quota exceeded")
        real_rag_service = RAGService(embedding_service=mock_embedding_service)

        mock_pool = MagicMock()
        node = create_rag_node(
            rag_service=real_rag_service,
            pool_getter=lambda: mock_pool,
            structured_context_fetcher=AsyncMock(return_value={}),
            query_embedder=real_rag_service.embedding_service.embed_query,
        )

        with self.assertRaises(RateLimitError):
            await node({"question": "Which bus to T Nagar?", "top_k": 4})

        mock_pool.connection.assert_not_called()

    async def test_7_no_injected_embedder_preserves_three_arg_search_invocation(self) -> None:
        """7. When query_embedder is omitted, rag_node calls search(conn=..., query=..., top_k=...) with 3 args."""
        mock_conn = MagicMock()
        mock_pool = MagicMock()
        cm = AsyncMock()
        cm.__aenter__.return_value = mock_conn
        cm.__aexit__.return_value = None
        mock_pool.connection.return_value = cm

        mock_rag = MagicMock(spec=RAGService)
        mock_rag.search = AsyncMock(
            return_value=RAGSearchResponse(query="Bus?", retrieved_count=0, chunks=[])
        )

        node = create_rag_node(
            rag_service=mock_rag,
            pool_getter=lambda: mock_pool,
            structured_context_fetcher=AsyncMock(return_value={}),
        )
        await node({"question": "Bus?", "top_k": 5})

        mock_rag.search.assert_awaited_once_with(
            conn=mock_conn,
            query="Bus?",
            top_k=5,
        )

    async def test_8_caller_owned_connection_not_closed(self) -> None:
        """8. Caller-owned conn_override is never closed even when query_embedder is injected."""
        mock_embedding_service = MagicMock()
        mock_embedding_service.embed_query.return_value = [0.01] * 768
        real_rag_service = RAGService(embedding_service=mock_embedding_service)

        mock_conn = MagicMock()
        mock_cursor = AsyncMock()
        mock_cursor.fetchall.return_value = []
        cm = AsyncMock()
        cm.__aenter__.return_value = mock_cursor
        cm.__aexit__.return_value = None
        mock_conn.cursor.return_value = cm

        node = create_rag_node(
            rag_service=real_rag_service,
            pool_getter=lambda: None,
            structured_context_fetcher=AsyncMock(return_value={}),
            conn_override=mock_conn,
            query_embedder=real_rag_service.embedding_service.embed_query,
        )
        await node({"question": "Bus?", "top_k": 4})

        mock_conn.close.assert_not_called()

    async def test_9_chat_service_wires_embedder_and_preserves_retrieval_and_keyword_fallback(self) -> None:
        """9. ChatService.ask() with real RAGService embeds once before DB checkout and preserves retrieval."""
        events = []
        mock_embedding_service = MagicMock()

        def _embed(q: str):
            events.append("embed")
            return [0.04] * 768

        mock_embedding_service.embed_query.side_effect = _embed
        real_rag_service = RAGService(embedding_service=mock_embedding_service)

        mock_conn = MagicMock()
        mock_cursor = AsyncMock()
        mock_cursor.fetchall.return_value = [
            {
                "chunk_id": "c-1",
                "document_id": "d-1",
                "chunk_type": "corridor_guide",
                "title": "OMR Guide",
                "content": "Direct bus 19.",
                "metadata": {},
                "similarity": 0.85,
            }
        ]
        cm = AsyncMock()
        cm.__aenter__.return_value = mock_cursor
        cm.__aexit__.return_value = None
        mock_conn.cursor.return_value = cm

        class MockPoolCM:
            async def __aenter__(cm_self):
                events.append("pool_enter")
                return mock_conn

            async def __aexit__(cm_self, exc_type, exc_val, exc_tb):
                events.append("pool_exit")

        mock_pool = MagicMock()
        mock_pool.connection.return_value = MockPoolCM()

        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.text = "Route 19 connects Sholinganallur to T. Nagar."
        mock_client.models.generate_content.return_value = mock_resp

        service = ChatService(client=mock_client, rag_service=real_rag_service)
        with patch("app.services.chat_service.get_db_pool", return_value=mock_pool):
            resp = await service.ask(question="Fastest bus?", top_k=4)

        self.assertEqual(mock_embedding_service.embed_query.call_count, 1)
        self.assertEqual(events, ["embed", "pool_enter", "pool_exit"])
        self.assertEqual(resp.answer, "Route 19 connects Sholinganallur to T. Nagar.")
        self.assertEqual(len(resp.grounding_sources), 1)


if __name__ == "__main__":
    unittest.main()
