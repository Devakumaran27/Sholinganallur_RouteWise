"""
Module: app.graph.router
Purpose: Pure routing and classification functions for RouteWise queries.
         Deterministically routes queries into github_tool or transit_rag
         intents without invoking external APIs, databases,
         or LLM generation. Preserves verified legacy ChatService routing.
"""

from __future__ import annotations

import re
from typing import Tuple

# Canonical regex patterns matching GitHub developer intent (derived from ChatService._is_github_intent)
GITHUB_INTENT_PATTERNS = (
    r"\bgithub\b",
    r"\brepos?(?:itor(?:y|ies))?\b",
    r"\bbranches?\b",
    r"\bpull\s*requests?\b",
    r"\bprs?\b",
    r"\bissues?\b",
    r"\breadme(?:\.md)?\b",
    r"\bcodebase\b",
    r"\bfunctions?\s+(?:in|of)\b",
    r"\bcommit(?:s|ted)?\b",
    r"\bclone\b",
    r"\bfork(?:s|ed)?\b",
)

_COMPILED_GITHUB_REGEXES = [re.compile(p, re.IGNORECASE) for p in GITHUB_INTENT_PATTERNS]


def is_github_intent(question: str) -> bool:
    """
    Pure predicate to check whether a query is directed at GitHub repositories,
    branches, code files, PRs, or commits rather than public transit.

    Preserves 100% semantic equivalence with existing ChatService._is_github_intent.

    Args:
        question: Natural language user query.

    Returns:
        bool: True if question matches GitHub developer keywords, False otherwise.
    """
    clean_q = question.strip() if question else ""
    if not clean_q:
        return False
    return any(regex.search(clean_q) is not None for regex in _COMPILED_GITHUB_REGEXES)


def classify_intent(question: str) -> Tuple[str, str]:
    """
    Classifies the user query into a supported RouteWise intent:
    - 'github_tool': Queries involving GitHub repositories, PRs, branches, code.
    - 'transit_rag': Standard Chennai transit timetable, route, and stop queries,
                     as well as general questions and greetings (preserving verified legacy ChatService routing).

    This is a pure deterministic classification function. It performs NO database queries,
    NO LLM calls, NO MCP tool invocations, and NO ContextVar modifications.

    Args:
        question: User query string.

    Returns:
        Tuple[str, str]: (intent, routing_reason)
    """
    clean_q = question.strip() if question else ""
    if not clean_q:
        return (
            "transit_rag",
            "Empty query routed to default transit RAG pipeline per legacy ChatService behavior.",
        )

    # Intent A: GitHub integration queries
    if is_github_intent(clean_q):
        return (
            "github_tool",
            "Matched GitHub developer keywords (repositories, branches, issues, PRs, code).",
        )

    # Intent B: Legacy RouteWise ChatService routes all other queries (transit, general, greetings) to transit RAG
    return (
        "transit_rag",
        "Corridor transit query routed to semantic RAG search and GTFS schedule lookup.",
    )
