"""
Module: app.graph.graph
Purpose: LangGraph builder and graph topology definition for RouteWise.
         Supports conditional routing from router_node to rag_node (+ optional
         transit_synthesis_node) and github_tool_node.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from langgraph.graph import StateGraph, START, END

from app.graph.nodes.router_node import router_node
from app.graph.state import RouteWiseState

logger = logging.getLogger(__name__)


def build_routewise_graph(
    rag_node: Optional[Any] = None,
    github_tool_node: Optional[Any] = None,
    transit_synthesis_node: Optional[Any] = None,
) -> Any:
    """
    Constructs and compiles the RouteWise LangGraph StateGraph.

    Graph Topology (Phase 7B):
        START -> router_node -> [conditional]
                                  |-- transit_rag -> rag_node -> transit_synthesis_node -> END
                                  |                  (or rag_node -> END if synthesis node omitted)
                                  |-- github_tool -> github_tool_node -> END
                                  |-- other       -> END

    If neither downstream node is supplied, preserves fallback routing-only build:
        START -> router_node -> END

    Returns:
        CompiledStateGraph: Runnable LangGraph instance with .ainvoke() support.
    """
    builder = StateGraph(RouteWiseState)
    builder.add_node("router_node", router_node)
    builder.add_edge(START, "router_node")

    route_map: Dict[str, str] = {END: END}

    if rag_node is not None:
        builder.add_node("rag_node", rag_node)
        route_map["rag_node"] = "rag_node"
        if transit_synthesis_node is not None:
            builder.add_node("transit_synthesis_node", transit_synthesis_node)
            builder.add_edge("rag_node", "transit_synthesis_node")
            builder.add_edge("transit_synthesis_node", END)
        else:
            builder.add_edge("rag_node", END)

    if github_tool_node is not None:
        builder.add_node("github_tool_node", github_tool_node)
        builder.add_edge("github_tool_node", END)
        route_map["github_tool_node"] = "github_tool_node"

    def _route_intent(state: RouteWiseState) -> str:
        """Conditional routing predicate evaluating classified intent."""
        intent = state.get("intent")
        if intent == "transit_rag" and rag_node is not None:
            return "rag_node"
        if intent == "github_tool" and github_tool_node is not None:
            return "github_tool_node"
        return END

    if rag_node is not None or github_tool_node is not None:
        builder.add_conditional_edges(
            "router_node",
            _route_intent,
            route_map,
        )
    else:
        builder.add_edge("router_node", END)

    return builder.compile()
