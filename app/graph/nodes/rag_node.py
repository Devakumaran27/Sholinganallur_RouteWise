"""
Module: app.graph.nodes.rag_node
Purpose: Factory-based asynchronous LangGraph node for transit RAG retrieval.
         Coordinates non-blocking query embedding generation prior to pooled
         database connection checkout, semantic pgvector retrieval via RAGService,
         and structured GTFS fact extraction via TransitService.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional

import psycopg
from psycopg_pool import AsyncConnectionPool

from app.graph.state import RouteWiseState
from app.schemas.rag import ChatGroundingSource, RAGChunkItem, RAGSearchResponse
from app.services.rag_service import RAGService
from app.services.transit_service import TransitService

logger = logging.getLogger(__name__)

# Type aliases for injected dependencies
PoolGetter = Callable[[], Optional[AsyncConnectionPool]]
StructuredContextFetcher = Callable[[TransitService, str], Awaitable[Dict[str, Any]]]
QueryEmbedder = Callable[[str], List[float]]


def create_rag_node(
    rag_service: RAGService,
    pool_getter: PoolGetter,
    structured_context_fetcher: StructuredContextFetcher,
    conn_override: Optional[psycopg.AsyncConnection] = None,
    query_embedder: Optional[QueryEmbedder] = None,
) -> Callable[[RouteWiseState], Awaitable[Dict[str, Any]]]:
    """
    Factory creating a testable, asynchronous RAG node for RouteWise LangGraph.

    Args:
        rag_service: Pre-configured RAGService instance.
        pool_getter: Callable returning the active AsyncConnectionPool (e.g. app.db.pool.get_db_pool).
        structured_context_fetcher: Async callable reusing ChatService._fetch_structured_context.
        conn_override: Optional caller-owned connection override for tests (never closed by this node).
        query_embedder: Optional synchronous query-embedding callable (e.g., EmbeddingService.embed_query).
                        When supplied, executed via asyncio.to_thread() before pooled DB checkout.

    Returns:
        Callable[[RouteWiseState], Awaitable[Dict[str, Any]]]: Async LangGraph node function.
    """
    if rag_service is None:
        raise ValueError("rag_service must be provided to create_rag_node.")
    if pool_getter is None and conn_override is None:
        raise ValueError("pool_getter must be provided when conn_override is not set.")
    if structured_context_fetcher is None:
        raise ValueError("structured_context_fetcher must be provided to create_rag_node.")

    async def _execute_retrieval(
        conn: psycopg.AsyncConnection,
        question: str,
        top_k: int,
        query_embedding: Optional[List[float]] = None,
    ) -> tuple[List[RAGChunkItem], Optional[Dict[str, Any]], List[ChatGroundingSource]]:
        """Executes RAG search, TransitService construction, and structured context fetch."""
        # 1. RAG semantic search (called exactly once)
        if query_embedding is not None:
            rag_response: RAGSearchResponse = await rag_service.search(
                conn=conn,
                query=question,
                top_k=top_k,
                query_embedding=query_embedding,
            )
        else:
            rag_response = await rag_service.search(
                conn=conn,
                query=question,
                top_k=top_k,
            )
        chunks = rag_response.chunks if rag_response and rag_response.chunks else []

        # 2. Structured GTFS fact retrieval using the same connection (called exactly once)
        transit_service = TransitService(conn)
        structured_context = await structured_context_fetcher(transit_service, question)

        # 3. Grounding sources mapping
        grounding_sources = [
            ChatGroundingSource(
                chunk_id=c.chunk_id,
                document_id=c.document_id,
                title=c.title,
                similarity=c.similarity,
            )
            for c in chunks
        ]

        return chunks, structured_context, grounding_sources

    async def _rag_node(state: RouteWiseState) -> Dict[str, Any]:
        """
        Executes non-blocking query embedding (when embedder is injected) before
        acquiring a pooled DB connection, then runs RAG retrieval and GTFS lookup.
        """
        clean_q = state.get("question", "").strip()
        top_k = state.get("top_k", 4)

        precomputed_embedding: Optional[List[float]] = None
        if query_embedder is not None:
            precomputed_embedding = await asyncio.to_thread(query_embedder, clean_q)

        if conn_override is not None:
            # Caller-owned connection: do not close or release
            chunks, structured_ctx, sources = await _execute_retrieval(
                conn_override,
                clean_q,
                top_k,
                query_embedding=precomputed_embedding,
            )
        else:
            pool = pool_getter()
            if pool is None:
                raise RuntimeError("Database connection pool is not initialized or unavailable.")

            # Pooled connection lifecycle: guaranteed release via async context manager
            async with pool.connection() as pooled_conn:
                chunks, structured_ctx, sources = await _execute_retrieval(
                    pooled_conn,
                    clean_q,
                    top_k,
                    query_embedding=precomputed_embedding,
                )

        logger.debug(
            "rag_node completed: question='%s', chunks=%d, structured_keys=%s",
            clean_q[:60],
            len(chunks),
            list(structured_ctx.keys()) if structured_ctx else [],
        )

        return {
            "retrieved_chunks": chunks,
            "structured_context": structured_ctx if structured_ctx else None,
            "grounding_sources": sources,
        }

    return _rag_node
