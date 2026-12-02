"""
Tests: tests/test_chat_langgraph_state.py
Purpose: Unit tests for RouteWise LangGraph execution state, pure routing classification,
         router_node execution, factory-based rag_node execution, conditional StateGraph
         compilation (START -> router_node -> [rag_node] -> END), and ChatService invariance.
"""

from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, MagicMock

from app.graph.graph import build_routewise_graph
from app.graph.nodes.rag_node import create_rag_node
from app.graph.nodes.router_node import router_node
from app.graph.router import classify_intent, is_github_intent
from app.graph.state import RouteWiseState
from app.schemas.rag import (
    ChatGroundingSource,
    RAGChunkItem,
    RAGSearchResponse,
)
from app.services.chat_service import ChatService
from app.services.rag_service import RAGService
from app.services.transit_service import TransitService


class TestRouteWiseLangGraphState(unittest.IsolatedAsyncioTestCase):
    """Verifies TypedDict RouteWiseState representations and contracts."""

    def test_state_represents_transit_rag_request(self) -> None:
        """1. Verifies RouteWiseState accurately models a transit RAG retrieval request."""
        sample_chunk = RAGChunkItem(
            chunk_id="chunk-omr-01",
            document_id="doc-omr-corridor",
            chunk_type="CORRIDOR_GUIDE",
            title="OMR Route 19 Guide",
            content="Route 19 connects Sholinganallur to T. Nagar directly with high frequency.",
            similarity=0.88,
            metadata={"corridor": "OMR", "agency": "MTC"},
        )
        sample_source = ChatGroundingSource(
            chunk_id="chunk-omr-01",
            document_id="doc-omr-corridor",
            title="OMR Route 19 Guide",
            similarity=0.88,
        )

        state: RouteWiseState = {
            "question": "Which bus connects Sholinganallur to T. Nagar directly?",
            "top_k": 4,
            "user_id": "authenticated-user-uuid-1",
            "intent": "transit_rag",
            "routing_reason": "Corridor transit query routed to semantic RAG search.",
            "retrieved_chunks": [sample_chunk],
            "structured_context": {
                "verified_direct_routes_to_t_nagar": [{"route_number": "19", "total_direct_trips": 42}]
            },
            "grounding_sources": [sample_source],
            "answer": "Bus route 19 operates directly from Sholinganallur to T. Nagar.",
            "limitations": ["Static GTFS schedule feed only."],
            "request_id": "req-trace-001",
        }

        self.assertEqual(state["question"], "Which bus connects Sholinganallur to T. Nagar directly?")
        self.assertEqual(state["top_k"], 4)
        self.assertEqual(state["user_id"], "authenticated-user-uuid-1")
        self.assertEqual(state["intent"], "transit_rag")
        self.assertEqual(len(state["retrieved_chunks"]), 1)
        self.assertEqual(state["retrieved_chunks"][0].chunk_id, "chunk-omr-01")
        self.assertEqual(len(state["grounding_sources"]), 1)
        self.assertIn("verified_direct_routes_to_t_nagar", state["structured_context"])
        self.assertIn("19", state["answer"])
        self.assertIsNone(state.get("error"))

    def test_state_represents_github_tool_request(self) -> None:
        """2. Verifies RouteWiseState accurately models a GitHub tool execution cycle."""
        state: RouteWiseState = {
            "question": "List my connected GitHub repositories and inspect the README",
            "top_k": 4,
            "user_id": "user-developer-uuid-99",
            "intent": "github_tool",
            "routing_reason": "Matched GitHub developer keywords.",
            "tool_calls": [
                {"tool": "github_list_repositories", "args": {}},
                {"tool": "github_read_file_contents", "args": {"owner": "test", "repo": "routewise", "path": "README.md"}},
            ],
            "tool_results": [
                {"status": "success", "repositories": [{"id": 1, "name": "routewise"}]},
                {"status": "success", "raw_text": "# RouteWise"},
            ],
            "tool_iterations": 2,
            "answer": "You have 1 repository named 'routewise' with a README file.",
            "limitations": ["Information retrieved live from authenticated user's GitHub integration."],
        }

        self.assertEqual(state["intent"], "github_tool")
        self.assertEqual(state["tool_iterations"], 2)
        self.assertEqual(len(state["tool_calls"]), 2)
        self.assertEqual(len(state["tool_results"]), 2)
        self.assertEqual(state["tool_calls"][0]["tool"], "github_list_repositories")
        self.assertEqual(state["tool_results"][0]["status"], "success")

    def test_state_represents_direct_request(self) -> None:
        """3. Verifies RouteWiseState schema permits direct intent when authorized."""
        state: RouteWiseState = {
            "question": "Hello!",
            "top_k": 4,
            "user_id": None,
            "intent": "direct",
            "routing_reason": "Reserved direct schema test.",
            "retrieved_chunks": [],
            "structured_context": None,
            "grounding_sources": [],
            "answer": "Hello! I am RouteWise AI. How can I help you navigate Chennai transit?",
            "limitations": [],
        }

        self.assertEqual(state["intent"], "direct")
        self.assertIsNone(state["user_id"])
        self.assertEqual(state["answer"], "Hello! I am RouteWise AI. How can I help you navigate Chennai transit?")
        self.assertEqual(state["retrieved_chunks"], [])
        self.assertIsNone(state["structured_context"])


class TestRouteWiseRouter(unittest.TestCase):
    """Verifies pure routing functions and semantic parity with ChatService."""

    def test_routing_helpers_preserve_existing_github_intent_detection(self) -> None:
        """4. Verifies 100% equivalence between router.is_github_intent and ChatService._is_github_intent."""
        test_queries = [
            ("What is in my github account?", True),
            ("Can you list my repos?", True),
            ("Show all repositories for this project", True),
            ("What branches exist on origin?", True),
            ("Are there open pull requests?", True),
            ("Check pending prs", True),
            ("How many open issues are there?", True),
            ("Read the README.md file in the root", True),
            ("Inspect the codebase architecture", True),
            ("Find functions in auth module", True),
            ("Show recent commits on branch", True),
            ("How do I clone this project?", True),
            ("Can I fork this repo?", True),
            ("Show repo status and git commits", True),
            ("Which bus connects Sholinganallur to T. Nagar directly?", False),
            ("What time does route 19 depart from Sholinganallur?", False),
            ("Where is the boarding platform for bus 570?", False),
            ("Is there live GPS vehicle tracking?", False),
            ("How frequent are buses along OMR corridor?", False),
            ("Which stops have missing coordinates?", False),
            ("Timetable after 08:00 AM", False),
            ("Hello RouteWise", False),
            ("", False),
        ]

        for query, expected_github in test_queries:
            with self.subTest(query=query):
                router_result = is_github_intent(query)
                chat_service_result = ChatService._is_github_intent(query)
                self.assertEqual(router_result, chat_service_result)
                self.assertEqual(router_result, expected_github)

    def test_classify_intent_preserves_legacy_chatservice_behavior(self) -> None:
        """Verifies classify_intent routes GitHub to github_tool and all other queries to transit_rag."""
        intent, reason = classify_intent("Show my github repos")
        self.assertEqual(intent, "github_tool")
        self.assertIn("GitHub", reason)

        intent, reason = classify_intent("Which bus goes to T. Nagar?")
        self.assertEqual(intent, "transit_rag")
        self.assertIn("transit", reason.lower())

        intent, reason = classify_intent("Hello")
        self.assertEqual(intent, "transit_rag")

        intent, reason = classify_intent("Good morning!")
        self.assertEqual(intent, "transit_rag")

        intent, reason = classify_intent("How far is Chennai from Bangalore?")
        self.assertEqual(intent, "transit_rag")

        intent, reason = classify_intent("   ")
        self.assertEqual(intent, "transit_rag")


class TestRouteWiseRouterNode(unittest.IsolatedAsyncioTestCase):
    """Verifies router_node execution, state updates, and isolation."""

    async def test_router_node_classifies_github_requests(self) -> None:
        """Verifies router_node classifies GitHub requests across repos, issues, PRs, branches, commits."""
        for query in ["List my repositories", "Are there any open pull requests?", "Show issues assigned to me"]:
            with self.subTest(query=query):
                state: RouteWiseState = {"question": query}
                updates = await router_node(state)
                self.assertEqual(updates.get("intent"), "github_tool")
                self.assertIn("GitHub", updates.get("routing_reason", ""))

    async def test_router_node_classifies_transit_requests(self) -> None:
        """Verifies router_node classifies bus route, stop, and timetable queries as transit_rag."""
        for query in ["Which bus connects Sholinganallur to T. Nagar directly?", "Scheduled departures after 8 AM"]:
            with self.subTest(query=query):
                state: RouteWiseState = {"question": query}
                updates = await router_node(state)
                self.assertEqual(updates.get("intent"), "transit_rag")

    async def test_router_node_returns_minimal_updates_without_polluting_state(self) -> None:
        """Verifies router_node returns only 'intent' and 'routing_reason' updates."""
        state: RouteWiseState = {
            "question": "Which bus to T Nagar?",
            "top_k": 4,
            "user_id": "auth-user-1234",
            "limitations": ["Prior limitation"],
        }
        updates = await router_node(state)
        self.assertEqual(set(updates.keys()), {"intent", "routing_reason"})
        self.assertEqual(updates["intent"], "transit_rag")


class TestRouteWiseRAGNode(unittest.IsolatedAsyncioTestCase):
    """Comprehensive unit tests for create_rag_node and transit retrieval lifecycle."""

    def setUp(self) -> None:
        self.mock_conn = MagicMock()
        self.connection_released = False

        # Async context manager for pooled connection
        class MockPoolCM:
            def __init__(outer_self):
                pass

            async def __aenter__(cm_self):
                return self.mock_conn

            async def __aexit__(cm_self, exc_type, exc_val, exc_tb):
                self.connection_released = True

        self.mock_pool = MagicMock()
        self.mock_pool.connection.return_value = MockPoolCM()
        self.pool_getter = lambda: self.mock_pool

        self.sample_chunk = RAGChunkItem(
            chunk_id="chunk-omr-01",
            document_id="doc-omr",
            chunk_type="corridor_guide",
            title="OMR Route 19 Guide",
            content="Direct bus 19 connects Sholinganallur to T. Nagar.",
            similarity=0.85,
            metadata={"corridor": "OMR"},
        )
        self.mock_rag_service = MagicMock(spec=RAGService)
        self.mock_rag_service.search = AsyncMock(
            return_value=RAGSearchResponse(
                query="Which bus to T Nagar?",
                retrieved_count=1,
                chunks=[self.sample_chunk],
            )
        )
        self.mock_context_fetcher = AsyncMock(
            return_value={"verified_direct_routes_to_t_nagar": [{"route": "19"}]}
        )

    async def test_rag_node_successful_retrieval(self) -> None:
        """1 & 3. Verifies successful RAG search and structured context retrieval."""
        node = create_rag_node(
            rag_service=self.mock_rag_service,
            pool_getter=self.pool_getter,
            structured_context_fetcher=self.mock_context_fetcher,
        )
        state: RouteWiseState = {
            "question": "Which bus to T Nagar?",
            "top_k": 5,
            "user_id": "test-uuid-1",
        }

        updates = await node(state)

        self.assertEqual(set(updates.keys()), {"retrieved_chunks", "structured_context", "grounding_sources"})
        self.assertEqual(len(updates["retrieved_chunks"]), 1)
        self.assertEqual(updates["retrieved_chunks"][0].chunk_id, "chunk-omr-01")
        self.assertIn("verified_direct_routes_to_t_nagar", updates["structured_context"])
        self.assertEqual(len(updates["grounding_sources"]), 1)
        self.assertEqual(updates["grounding_sources"][0].chunk_id, "chunk-omr-01")

    async def test_rag_node_empty_retrieval(self) -> None:
        """2. Empty RAG retrieval produces empty chunks and grounding sources without errors."""
        self.mock_rag_service.search = AsyncMock(
            return_value=RAGSearchResponse(query="Mars travel?", retrieved_count=0, chunks=[])
        )
        self.mock_context_fetcher = AsyncMock(return_value={})

        node = create_rag_node(
            rag_service=self.mock_rag_service,
            pool_getter=self.pool_getter,
            structured_context_fetcher=self.mock_context_fetcher,
        )
        state: RouteWiseState = {"question": "Mars travel?", "top_k": 4}

        updates = await node(state)

        self.assertEqual(updates["retrieved_chunks"], [])
        self.assertIsNone(updates["structured_context"])
        self.assertEqual(updates["grounding_sources"], [])

    async def test_call_counts_and_connection_sharing(self) -> None:
        """4, 5 & 6. Verifies search and context fetcher are called exactly once using the same connection."""
        node = create_rag_node(
            rag_service=self.mock_rag_service,
            pool_getter=self.pool_getter,
            structured_context_fetcher=self.mock_context_fetcher,
        )
        state: RouteWiseState = {"question": "Which bus to T Nagar?", "top_k": 3}

        await node(state)

        # Called exactly once
        self.assertEqual(self.mock_rag_service.search.await_count, 1)
        self.assertEqual(self.mock_context_fetcher.await_count, 1)

        # Same connection passed to RAGService and used to instantiate TransitService
        rag_conn = self.mock_rag_service.search.call_args.kwargs["conn"]
        self.assertIs(rag_conn, self.mock_conn)

        transit_service_arg = self.mock_context_fetcher.call_args.args[0]
        self.assertIsInstance(transit_service_arg, TransitService)
        self.assertIs(transit_service_arg.conn, self.mock_conn)

    async def test_pooled_connection_released_on_success(self) -> None:
        """7. Verifies pooled connection is cleanly released when retrieval succeeds."""
        node = create_rag_node(
            rag_service=self.mock_rag_service,
            pool_getter=self.pool_getter,
            structured_context_fetcher=self.mock_context_fetcher,
        )
        await node({"question": "Bus 19 timings?"})
        self.assertTrue(self.connection_released)

    async def test_pooled_connection_released_when_rag_search_raises(self) -> None:
        """8. Verifies pooled connection is cleanly released when RAG search raises an exception."""
        self.mock_rag_service.search = AsyncMock(side_effect=RuntimeError("Vector search failure"))
        node = create_rag_node(
            rag_service=self.mock_rag_service,
            pool_getter=self.pool_getter,
            structured_context_fetcher=self.mock_context_fetcher,
        )
        with self.assertRaises(RuntimeError):
            await node({"question": "Bus 19 timings?"})
        self.assertTrue(self.connection_released)

    async def test_pooled_connection_released_when_context_fetcher_raises(self) -> None:
        """9. Verifies pooled connection is cleanly released when structured context retrieval raises."""
        self.mock_context_fetcher = AsyncMock(side_effect=RuntimeError("GTFS DB failure"))
        node = create_rag_node(
            rag_service=self.mock_rag_service,
            pool_getter=self.pool_getter,
            structured_context_fetcher=self.mock_context_fetcher,
        )
        with self.assertRaises(RuntimeError):
            await node({"question": "Bus 19 timings?"})
        self.assertTrue(self.connection_released)

    async def test_unavailable_pool_raises_expected_error(self) -> None:
        """10. Verifies RuntimeError is raised when database pool is None/unavailable."""
        node = create_rag_node(
            rag_service=self.mock_rag_service,
            pool_getter=lambda: None,
            structured_context_fetcher=self.mock_context_fetcher,
        )
        with self.assertRaises(RuntimeError) as ctx:
            await node({"question": "Bus 19 timings?"})
        self.assertIn("Database connection pool is not initialized", str(ctx.exception))

    async def test_rag_node_preserves_state_fields(self) -> None:
        """11. Verifies node returns only delta dict without overwriting existing state keys."""
        node = create_rag_node(
            rag_service=self.mock_rag_service,
            pool_getter=self.pool_getter,
            structured_context_fetcher=self.mock_context_fetcher,
        )
        state: RouteWiseState = {
            "question": "Which bus to T Nagar?",
            "top_k": 4,
            "user_id": "passenger-uuid-555",
            "intent": "transit_rag",
            "routing_reason": "Classified transit query",
            "request_id": "req-trace-999",
            "limitations": ["Pre-existing caveat"],
        }
        updates = await node(state)
        self.assertEqual(set(updates.keys()), {"retrieved_chunks", "structured_context", "grounding_sources"})

    async def test_grounding_source_schema_matching(self) -> None:
        """12. Verifies grounding source items conform to ChatGroundingSource schema."""
        node = create_rag_node(
            rag_service=self.mock_rag_service,
            pool_getter=self.pool_getter,
            structured_context_fetcher=self.mock_context_fetcher,
        )
        updates = await node({"question": "Bus 19?"})
        sources = updates["grounding_sources"]
        self.assertEqual(len(sources), 1)
        source = sources[0]
        self.assertIsInstance(source, ChatGroundingSource)
        self.assertEqual(source.chunk_id, "chunk-omr-01")
        self.assertEqual(source.document_id, "doc-omr")
        self.assertEqual(source.title, "OMR Route 19 Guide")
        self.assertEqual(source.similarity, 0.85)

    async def test_structured_context_fetcher_reuses_chatservice_method(self) -> None:
        """Verifies ChatService._fetch_structured_context can be reused as the injected fetcher."""
        mock_ts = MagicMock(spec=TransitService)
        mock_ts.get_direct_routes_summary = AsyncMock(return_value=[])
        mock_ts.get_direct_journeys = AsyncMock(return_value=None)

        result = await ChatService._fetch_structured_context(
            ChatService,
            mock_ts,
            "Which bus connects Sholinganallur to T. Nagar directly?",
        )
        self.assertIsInstance(result, dict)


class TestRouteWiseGraphExecution(unittest.IsolatedAsyncioTestCase):
    """Verifies LangGraph compilation and conditional routing topology."""

    def setUp(self) -> None:
        self.mock_rag_node = AsyncMock(
            return_value={
                "retrieved_chunks": [],
                "structured_context": {"verified_direct_routes_to_t_nagar": []},
                "grounding_sources": [],
            }
        )

        async def _mock_rag_node_wrapper(state: RouteWiseState) -> dict:
            return await self.mock_rag_node(state)

        self.wrapped_rag_node = _mock_rag_node_wrapper

    def test_graph_compiles_without_rag_node_for_routing_only(self) -> None:
        """15. Verifies build_routewise_graph() builds cleanly without rag_node."""
        graph = build_routewise_graph()
        self.assertIsNotNone(graph)
        self.assertTrue(hasattr(graph, "ainvoke"))

    async def test_transit_queries_execute_injected_rag_node(self) -> None:
        """14. Verifies transit queries execute router_node then conditional edge to rag_node."""
        graph = build_routewise_graph(rag_node=self.wrapped_rag_node)
        input_state: RouteWiseState = {
            "question": "Which bus connects Sholinganallur to T. Nagar?",
            "top_k": 4,
            "user_id": "passenger-uuid-001",
        }

        output_state = await graph.ainvoke(input_state)

        self.assertEqual(output_state["intent"], "transit_rag")
        self.assertEqual(output_state["question"], "Which bus connects Sholinganallur to T. Nagar?")
        self.assertEqual(output_state["user_id"], "passenger-uuid-001")
        self.mock_rag_node.assert_awaited_once()

    async def test_github_queries_bypass_rag_node(self) -> None:
        """13. Verifies GitHub queries bypass the RAG node and route directly to END."""
        graph = build_routewise_graph(rag_node=self.wrapped_rag_node)
        input_state: RouteWiseState = {
            "question": "Show all pull requests and repositories",
            "user_id": "dev-user-002",
        }

        output_state = await graph.ainvoke(input_state)

        self.assertEqual(output_state["intent"], "github_tool")
        self.mock_rag_node.assert_not_called()

    def test_graph_invocation_does_not_modify_chat_service(self) -> None:
        """Verifies ChatService remains completely isolated and functional."""
        self.assertTrue(ChatService._is_github_intent("inspect github repo"))
        self.assertFalse(ChatService._is_github_intent("route 19 timetable"))
        time_str, seconds = ChatService._extract_time_filter("departures at 08:30 am")
        self.assertEqual(time_str, "08:30:00")
        self.assertEqual(seconds, 30600)

        mock_client = MagicMock()
        mock_rag = MagicMock()
        service = ChatService(
            client=mock_client,
            rag_service=mock_rag,
            model_name="gemini-2.5-flash",
        )
        self.assertEqual(service.model_name, "gemini-2.5-flash")
        self.assertIs(service.client, mock_client)
        self.assertIs(service.rag_service, mock_rag)


if __name__ == "__main__":
    unittest.main()
