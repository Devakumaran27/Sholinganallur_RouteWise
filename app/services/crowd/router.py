"""
Module: app.services.crowd.router
Purpose: LangChain Router for RouteWise Crowd Advisor intent classification and tool selection.
         Constructed using LangChain Runnable primitives (RunnableBranch, RunnableLambda)
         to route commuter requests to appropriate workflows (holidays, events, crowd risk, transit)
         or safely fall back to general transit guidance without invoking unrelated tools or
         altering deterministic crowd-risk computations.
"""

from __future__ import annotations

from datetime import date as dt_date
from enum import Enum
import logging
import re
from typing import Any, Callable, Coroutine, Dict, List, Optional, Union

from langchain_core.runnables import (
    Runnable,
    RunnableBranch,
    RunnableLambda,
)
from pydantic import BaseModel, Field

from app.services.crowd.tools import (
    CROWD_ADVISOR_TOOLS,
    calculate_crowd_risk,
    get_event_details,
    get_relevant_transit_information,
    get_tamil_nadu_holidays,
)

logger = logging.getLogger("uvicorn.error")


class CrowdAdvisorRoute(str, Enum):
    """Supported intent classification routes for Crowd Advisor."""
    HOLIDAY_QUERY = "holiday_query"
    EVENT_QUERY = "event_query"
    CROWD_RISK_QUERY = "crowd_risk_query"
    TRANSIT_QUERY = "transit_query"
    GENERAL_TRANSIT = "general_transit"


class RouteDecision(BaseModel):
    """Structured routing decision returned by CrowdAdvisorRouter."""
    route: CrowdAdvisorRoute = Field(..., description="Classified intent route")
    confidence: float = Field(..., ge=0.0, le=1.0, description="Routing confidence score")
    reasoning: str = Field(..., description="Explanation of why this route was selected")
    target_tool: Optional[str] = Field(None, description="Name of the LangChain tool associated with the route")
    extracted_params: Dict[str, Any] = Field(default_factory=dict, description="Parameters extracted for the target tool")


class RouterExecutionResult(BaseModel):
    """Result of router classification and subsequent workflow execution."""
    route: CrowdAdvisorRoute
    confidence: float
    reasoning: str
    target_tool: Optional[str]
    extracted_params: Dict[str, Any]
    tool_output: Optional[Dict[str, Any]] = None
    general_response: Optional[str] = None
    success: bool = True
    error: Optional[str] = None


# Month name mapping for holiday queries
MONTH_MAP = {
    "january": 1, "jan": 1,
    "february": 2, "feb": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10,
    "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}

# Known Chennai transit hubs and corridors for parameter extraction
KNOWN_LOCATIONS = [
    "sholinganallur", "t. nagar", "t nagar", "tnagar", "marina beach",
    "marina", "omr", "karapakkam", "thoraipakkam", "saidapet",
    "guindy", "kamarajar salai", "triplicane", "mylapore", "adyar",
    "tambaram", "velachery", "siruseri", "perungudi", "medavakkam"
]


class CrowdAdvisorRouter:
    """
    Intelligent LangChain router for the RouteWise Crowd Advisor.
    
    Built on LangChain's RunnableBranch and RunnableLambda primitives:
    1. Intent classification: Classifies incoming user queries into one of the 5 routes.
    2. Parameter extraction: Extracts date, year, month, origin, destination, corridor, and location.
    3. LangChain Runnable Chain: Composes classification and tool execution into an idiomatic Runnable graph.
    4. Deterministic risk preservation: Never overrides or fabricates numeric risk metrics.
    5. Ambiguity & Fallback handling: Gracefully handles unclear or out-of-domain requests via default branch.
    """

    def __init__(self, tools: Optional[Dict[str, Any]] = None):
        if tools is not None:
            self._tool_registry = tools
        else:
            self._tool_registry = {t.name: t for t in CROWD_ADVISOR_TOOLS}

        # Build the LangChain Runnable execution pipeline
        self.runnable: Runnable = self._build_runnable_chain()

    @classmethod
    def from_mcp_server(cls, server: Optional[Any] = None) -> CrowdAdvisorRouter:
        """
        Instantiate a CrowdAdvisorRouter whose LangChain Runnable chain executes
        tools through the official Model Context Protocol (MCP) server.
        """
        from app.mcp.adapter import create_mcp_tool_registry
        mcp_tools = create_mcp_tool_registry(server)
        return cls(tools=mcp_tools)

    def get_runnable(self) -> Runnable:
        """Returns the underlying LangChain Runnable pipeline."""
        return self.runnable

    def classify(self, query: Optional[str]) -> RouteDecision:
        """
        Classifies user query into a structured RouteDecision.
        Uses deterministic heuristic and pattern-matching rules tailored for Chennai transit.
        Falls back safely to GENERAL_TRANSIT on ambiguous or empty input.
        """
        if not query or not query.strip():
            return RouteDecision(
                route=CrowdAdvisorRoute.GENERAL_TRANSIT,
                confidence=1.0,
                reasoning="Empty or whitespace query provided. Routed to general transit guidance.",
                target_tool=None,
                extracted_params={},
            )

        clean = query.strip().lower()

        # 1. Holiday Query Detection
        holiday_keywords = [
            "holiday", "holidays", "leave", "government holiday", "public holiday",
            "pongal", "diwali", "deepavali", "tamil new year", "ayudha pooja",
            "gandhi jayanti", "calendarific", "bank holiday", "republic day",
            "independence day", "milad-un-nabi", "good friday", "christmas"
        ]
        has_holiday_kw = any(re.search(rf"\b{re.escape(kw)}\b", clean) for kw in holiday_keywords)

        # 2. Event Query Detection
        event_keywords = [
            "event", "events", "festival", "gathering", "ipl", "cricket match",
            "concert", "marathon", "expo", "exhibition", "protest", "rally",
            "shopping festival", "temple festival", "celebration", "crowd gathering",
            "trade fair", "book fair"
        ]
        has_event_kw = any(re.search(rf"\b{re.escape(kw)}\b", clean) for kw in event_keywords)

        # 3. Crowd Risk / Congestion Query Detection
        crowd_risk_keywords = [
            "crowd risk", "risk score", "congestion score", "crowd level",
            "how crowded", "crowd forecast", "rush hour", "crowd assessment",
            "traffic congestion risk", "crowd index", "crowd factor",
            "is it crowded", "will it be crowded", "congestion level"
        ]
        has_crowd_risk_kw = any(re.search(rf"\b{re.escape(kw)}\b", clean) for kw in crowd_risk_keywords)

        # 4. Transit / Route Query Detection
        transit_keywords = [
            "bus route", "bus routes", "bus number", "bus numbers", "bus service",
            "bus services", "19b", "519", "570", "direct bus", "transit info",
            "transit schedule", "mtc bus", "how to reach", "bus timing",
            "frequency", "bus stop", "buses between", "which bus", "next bus", "buses"
        ]
        has_transit_kw = any(re.search(rf"\b{re.escape(kw)}\b", clean) for kw in transit_keywords)

        # Evaluate matches and disambiguate
        # Priority 1: Crowd Risk assessment takes precedence when explicit risk evaluation is requested
        if has_crowd_risk_kw:
            extracted = self._extract_risk_params(clean)
            return RouteDecision(
                route=CrowdAdvisorRoute.CROWD_RISK_QUERY,
                confidence=0.92,
                reasoning="Query asks for crowd risk or congestion assessment in Chennai transit.",
                target_tool="calculate_crowd_risk",
                extracted_params=extracted,
            )

        # Priority 2: Holiday lookup takes precedence when holiday terms are present without event/transit specifics
        if has_holiday_kw and not has_transit_kw:
            extracted = self._extract_holiday_params(clean)
            return RouteDecision(
                route=CrowdAdvisorRoute.HOLIDAY_QUERY,
                confidence=0.95,
                reasoning="Query specifically inquires about Tamil Nadu public holidays or calendar dates.",
                target_tool="get_tamil_nadu_holidays",
                extracted_params=extracted,
            )

        # Priority 3: Event intelligence lookup takes precedence when festivals/events are queried
        if has_event_kw and not has_transit_kw:
            extracted = self._extract_event_params(clean)
            return RouteDecision(
                route=CrowdAdvisorRoute.EVENT_QUERY,
                confidence=0.90,
                reasoning="Query asks for festival, sporting, or corridor event information.",
                target_tool="get_event_details",
                extracted_params=extracted,
            )

        # Priority 4: Transit route lookup
        if has_transit_kw:
            extracted = self._extract_transit_params(clean)
            return RouteDecision(
                route=CrowdAdvisorRoute.TRANSIT_QUERY,
                confidence=0.90,
                reasoning="Query requests bus routes, schedules, or transit options between locations.",
                target_tool="get_relevant_transit_information",
                extracted_params=extracted,
            )

        # Fallback: General transit advice / ambiguous query
        return RouteDecision(
            route=CrowdAdvisorRoute.GENERAL_TRANSIT,
            confidence=0.70,
            reasoning="Query is general, conversational, or does not clearly match a specialized tool workflow.",
            target_tool=None,
            extracted_params={},
        )

    # ==========================================================================
    # LangChain Runnable Architecture
    # ==========================================================================

    def _build_runnable_chain(self) -> Runnable:
        """
        Assembles the complete LangChain routing pipeline using RunnableLambda
        and RunnableBranch.
        """
        classifier_stage = RunnableLambda(self._classify_context)

        branching_stage = RunnableBranch(
            (
                lambda ctx: ctx["decision"].route == CrowdAdvisorRoute.HOLIDAY_QUERY,
                RunnableLambda(self._build_tool_runner("get_tamil_nadu_holidays")),
            ),
            (
                lambda ctx: ctx["decision"].route == CrowdAdvisorRoute.EVENT_QUERY,
                RunnableLambda(self._build_tool_runner("get_event_details")),
            ),
            (
                lambda ctx: ctx["decision"].route == CrowdAdvisorRoute.CROWD_RISK_QUERY,
                RunnableLambda(self._build_tool_runner("calculate_crowd_risk")),
            ),
            (
                lambda ctx: ctx["decision"].route == CrowdAdvisorRoute.TRANSIT_QUERY,
                RunnableLambda(self._build_tool_runner("get_relevant_transit_information")),
            ),
            # Default branch: General transit guidance
            RunnableLambda(self._build_general_transit_runner()),
        )

        return classifier_stage | branching_stage

    def _classify_context(self, input_data: Union[str, Dict[str, Any]]) -> Dict[str, Any]:
        """
        RunnableLambda step that accepts raw query strings or parameter dictionaries,
        runs classification, and formats execution context for downstream branches.
        """
        if isinstance(input_data, str):
            query = input_data
            override_params = {}
        elif isinstance(input_data, dict):
            query = input_data.get("query", "")
            override_params = input_data.get("override_params") or {}
        else:
            query = str(input_data)
            override_params = {}

        decision = self.classify(query)
        effective_params = dict(decision.extracted_params)
        if override_params:
            effective_params.update(override_params)

        return {
            "query": query,
            "decision": decision,
            "params": effective_params,
        }

    def _build_tool_runner(self, tool_name: str) -> Callable[[Dict[str, Any]], Coroutine[Any, Any, RouterExecutionResult]]:
        """
        Constructs an async RunnableLambda tool execution function for a specific LangChain tool.
        """
        async def _execute_tool_branch(ctx: Dict[str, Any]) -> RouterExecutionResult:
            decision: RouteDecision = ctx["decision"]
            params: Dict[str, Any] = ctx["params"]
            tool = self._tool_registry.get(tool_name)

            if not tool:
                logger.warning("[CrowdAdvisorRouter] Target tool '%s' not registered.", tool_name)
                return RouterExecutionResult(
                    route=decision.route,
                    confidence=decision.confidence,
                    reasoning=f"Tool {tool_name} was not found in registry.",
                    target_tool=tool_name,
                    extracted_params=params,
                    general_response="Unable to execute specialized tool. Fallback transit guidance active.",
                    success=False,
                    error=f"Tool '{tool_name}' unavailable",
                )

            try:
                tool_output = await tool.ainvoke(params)
                return RouterExecutionResult(
                    route=decision.route,
                    confidence=decision.confidence,
                    reasoning=decision.reasoning,
                    target_tool=tool_name,
                    extracted_params=params,
                    tool_output=tool_output,
                    general_response=None,
                    success=True,
                    error=None,
                )
            except Exception as exc:
                logger.error("[CrowdAdvisorRouter] Error invoking tool %s: %s", tool_name, exc)
                return RouterExecutionResult(
                    route=decision.route,
                    confidence=decision.confidence,
                    reasoning=f"Execution of tool {tool_name} encountered an error.",
                    target_tool=tool_name,
                    extracted_params=params,
                    tool_output=None,
                    general_response="A safe fallback has been provided due to an issue retrieving tool data.",
                    success=False,
                    error=str(exc),
                )

        return _execute_tool_branch

    def _build_general_transit_runner(self) -> Callable[[Dict[str, Any]], Coroutine[Any, Any, RouterExecutionResult]]:
        """
        Constructs an async RunnableLambda execution function for the general transit fallback branch.
        """
        async def _execute_general_branch(ctx: Dict[str, Any]) -> RouterExecutionResult:
            decision: RouteDecision = ctx["decision"]
            params: Dict[str, Any] = ctx["params"]
            return RouterExecutionResult(
                route=decision.route,
                confidence=decision.confidence,
                reasoning=decision.reasoning,
                target_tool=None,
                extracted_params=params,
                general_response=(
                    "I am RouteWise AI's Crowd & Festival Transit Advisor for Chennai. "
                    "You can ask me about Tamil Nadu public holidays, upcoming festival events, "
                    "corridor crowd risk forecasts, or direct MTC bus routes connecting Sholinganallur, "
                    "OMR, and T. Nagar. Please specify a date, location, or bus route for tailored insights."
                ),
                success=True,
                error=None,
            )

        return _execute_general_branch

    async def route_and_execute(
        self,
        query: str,
        override_params: Optional[Dict[str, Any]] = None,
    ) -> RouterExecutionResult:
        """
        Classifies the intent and safely dispatches to the corresponding LangChain tool
        via the compiled LangChain Runnable chain (RunnableBranch + RunnableLambda).
        """
        payload = {
            "query": query,
            "override_params": override_params or {},
        }
        return await self.runnable.ainvoke(payload)

    # ==========================================================================
    # Parameter Extraction Helpers
    # ==========================================================================

    def _extract_holiday_params(self, text: str) -> Dict[str, Any]:
        """Extract year and month from query string for Tamil Nadu holidays."""
        params: Dict[str, Any] = {}

        year_match = re.search(r"\b(202[0-9]|203[0-5])\b", text)
        if year_match:
            params["year"] = int(year_match.group(1))
        else:
            params["year"] = 2026

        for name, num in MONTH_MAP.items():
            if re.search(rf"\b{name}\b", text):
                params["month"] = num
                break

        return params

    def _extract_event_params(self, text: str) -> Dict[str, Any]:
        """Extract target date and optional location for Chennai events."""
        params: Dict[str, Any] = {}

        date_match = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", text)
        if date_match:
            params["date"] = date_match.group(1)
        else:
            params["date"] = "2026-01-15"

        for loc in KNOWN_LOCATIONS:
            if loc in text:
                params["location"] = loc.title()
                break

        return params

    def _extract_risk_params(self, text: str) -> Dict[str, Any]:
        """Extract date, corridor, origin, and destination for crowd risk calculation."""
        params: Dict[str, Any] = {}

        date_match = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", text)
        if date_match:
            params["date"] = date_match.group(1)
        else:
            params["date"] = "2026-01-15"

        if "omr" in text:
            params["corridor"] = "OMR"
        elif "sholinganallur" in text:
            params["corridor"] = "Sholinganallur"

        matched_locs = [loc.title() for loc in KNOWN_LOCATIONS if loc in text]
        if len(matched_locs) >= 2:
            params["origin"] = matched_locs[0]
            params["destination"] = matched_locs[1]
        elif len(matched_locs) == 1:
            params["origin"] = matched_locs[0]
            params["destination"] = "T. Nagar" if matched_locs[0] != "T. Nagar" else "Sholinganallur"
        else:
            params["origin"] = "Sholinganallur"
            params["destination"] = "T. Nagar"

        return params

    def _extract_transit_params(self, text: str) -> Dict[str, Any]:
        """Extract origin and destination stops for transit information lookup."""
        params: Dict[str, Any] = {}

        matched_locs = [loc.title() for loc in KNOWN_LOCATIONS if loc in text]
        if len(matched_locs) >= 2:
            params["origin"] = matched_locs[0]
            params["destination"] = matched_locs[1]
        elif len(matched_locs) == 1:
            if "to" in text:
                parts = text.split("to", 1)
                after_to = parts[1].strip()
                for loc in KNOWN_LOCATIONS:
                    if loc in after_to:
                        params["origin"] = matched_locs[0]
                        params["destination"] = loc.title()
                        return params
            params["origin"] = matched_locs[0]
            params["destination"] = "T. Nagar" if matched_locs[0] != "T. Nagar" else "Sholinganallur"
        else:
            params["origin"] = "Sholinganallur"
            params["destination"] = "T. Nagar"

        return params
