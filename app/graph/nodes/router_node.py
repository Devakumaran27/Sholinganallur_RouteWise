"""
Module: app.graph.nodes.router_node
Purpose: Asynchronous LangGraph router node for query intent classification.
         Determines whether an incoming query targets GitHub developer tools
         or corridor transit RAG without invoking external networks, databases,
         or LLM generation.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from app.graph.router import classify_intent
from app.graph.state import RouteWiseState

logger = logging.getLogger(__name__)


async def router_node(state: RouteWiseState) -> Dict[str, Any]:
    """
    Asynchronous LangGraph node that inspects the incoming question and classifies
    the execution intent into 'github_tool' or 'transit_rag' per verified legacy ChatService logic.

    Args:
        state: Current RouteWiseState containing at least 'question'.

    Returns:
        Dict[str, Any]: State delta updating only 'intent' and 'routing_reason'.
    """
    question = state.get("question", "")
    intent, routing_reason = classify_intent(question)

    logger.debug(
        "router_node evaluated query '%s': intent='%s', reason='%s'",
        question[:60] if question else "",
        intent,
        routing_reason,
    )

    return {
        "intent": intent,
        "routing_reason": routing_reason,
    }
