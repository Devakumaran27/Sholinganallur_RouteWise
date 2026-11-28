"""
Module: app.services.crowd.orchestrator
Purpose: Master LangChain orchestration engine for the RouteWise Crowd Advisor.
         Coordinates event intelligence, deterministic risk calculation,
         multi-LLM fallback generation, and Server-Sent Events (SSE) streaming.
"""

from __future__ import annotations

import json
import logging
from typing import Any, AsyncGenerator, Dict, List, Optional

from app.core.config import settings
from app.mcp.server import get_mcp_server
from app.schemas.crowd import (
    CrowdAnalyzeRequest,
    CrowdAnalyzeResponse,
    RiskAssessment,
)
from app.services.crowd.event_intelligence_service import EventIntelligenceService
from app.services.crowd.providers.factory import MultiLLMOrchestrator, sanitize_error_message
from app.services.crowd.risk_engine import CrowdRiskEngine
from app.services.crowd.router import CrowdAdvisorRouter, RouterExecutionResult

logger = logging.getLogger("uvicorn.error")

SYSTEM_CROWD_INSTRUCTION = """You are RouteWise AI's Senior Crowd & Festival Transit Advisor for Chennai, specializing in the Sholinganallur corridor and connecting metropolitan routes (OMR, T. Nagar, Marina, Guindy).
Your role is to explain deterministic crowd-risk indicators in clear, empathetic, and actionable natural language for Chennai commuters.

STRICT OPERATIONAL RULES:
1. NEVER fabricate or contradict the provided deterministic risk score or category. The risk category and score are authoritative.
2. Emphasize that these are ESTIMATED indicators based on scheduled events and historical patterns, NOT live camera/sensor feeds.
3. Reference specific Chennai landmarks, stops, and bus routes (e.g. 19B, 519, 570, Panagal Park, Usman Road, Kamarajar Salai, OMR) accurately.
4. Keep the explanation concise, practical, and commuter-centric.
"""


class CrowdAdvisorOrchestrator:
    """
    Coordinates end-to-end Crowd Advisor execution.
    1. Fetches events and holidays via verified domain services and MCP tools.
    2. Runs deterministic calculation engine (strictly authoritative for risk scores).
    3. Prompts multi-LLM orchestrator (NVIDIA primary with Groq and Gemini fallbacks).
    4. Supports LangChain Runnable routing and dynamic MCP tool execution.
    5. Handles SSE streaming with structured lifecycle events.
    """

    def __init__(
        self,
        event_service: Optional[EventIntelligenceService] = None,
        risk_engine: Optional[CrowdRiskEngine] = None,
        llm_orchestrator: Optional[MultiLLMOrchestrator] = None,
        mcp_server: Optional[Any] = None,
        router: Optional[CrowdAdvisorRouter] = None,
    ):
        self.event_service = event_service or EventIntelligenceService()
        self.risk_engine = risk_engine or CrowdRiskEngine()
        if llm_orchestrator is not None:
            self.llm_orchestrator = llm_orchestrator
        else:
            primary = getattr(settings, "CROWD_ADVISOR_PRIMARY_PROVIDER", "nvidia")
            raw_fallbacks = getattr(settings, "CROWD_ADVISOR_FALLBACK_PROVIDERS", "groq,gemini")
            fallbacks = [f.strip().lower() for f in raw_fallbacks.split(",") if f.strip()]
            self.llm_orchestrator = MultiLLMOrchestrator(
                primary_provider=primary,
                fallback_providers=fallbacks,
            )
        self.mcp_server = mcp_server or get_mcp_server()
        self.router = router or CrowdAdvisorRouter.from_mcp_server(self.mcp_server)

    async def _get_mcp_tool_definitions(self) -> List[Dict[str, Any]]:
        """Retrieve tool definitions from the MCP server in OpenAI-compatible format."""
        try:
            tools = await self.mcp_server.list_tools()
            return [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.input_schema,
                    },
                }
                for t in tools
            ]
        except Exception as exc:
            logger.warning("[CrowdAdvisorOrchestrator] Could not list MCP tools: %s", exc)
            return []

    async def _execute_mcp_tool(self, name: str, args: Dict[str, Any]) -> Any:
        """Execute a tool via the MCP server interface."""
        return await self.mcp_server.call_tool(name, args)

    async def analyze(
        self,
        request: CrowdAnalyzeRequest,
        transit_info: Optional[Dict[str, Any]] = None,
    ) -> CrowdAnalyzeResponse:
        """
        Execute full synchronous crowd risk analysis.
        """
        # 1. Fetch events and holidays for the target date
        events = await self.event_service.get_events(date_str=request.date)

        # 2. Run deterministic risk calculation engine
        risk_assessment = self.risk_engine.calculate_risk(
            date_str=request.date,
            events=events,
            origin=request.origin,
            destination=request.destination,
            corridor=request.corridor,
            time_of_day=request.time_of_day,
            transit_info=transit_info,
        )

        # 3. Retrieve MCP tool definitions for LLM provider
        mcp_tools = await self._get_mcp_tool_definitions()

        # 4. Formulate natural language prompt for LLM provider
        prompt = self._build_prompt(request, risk_assessment)

        # 5. Generate advisory via Multi-LLM provider chain with fallbacks and dynamic MCP tool execution
        ai_advisory, provider_used = await self.llm_orchestrator.generate_with_fallback(
            prompt=prompt,
            system_prompt=SYSTEM_CROWD_INSTRUCTION,
            tools=mcp_tools,
            tool_executor=self._execute_mcp_tool,
        )

        return CrowdAnalyzeResponse(
            request_params=request.model_dump(),
            risk_assessment=risk_assessment,
            ai_advisory=ai_advisory,
            llm_provider_used=provider_used,
        )

    async def analyze_query(
        self,
        query: str,
        override_params: Optional[Dict[str, Any]] = None,
    ) -> RouterExecutionResult:
        """
        Execute natural language transit or crowd query through the LangChain Runnable router
        connected to the internal MCP tool server.
        """
        return await self.router.route_and_execute(query, override_params=override_params)

    async def stream_analysis(
        self,
        request: CrowdAnalyzeRequest,
        transit_info: Optional[Dict[str, Any]] = None,
    ) -> AsyncGenerator[str, None]:
        """
        Execute asynchronous Server-Sent Events (SSE) streaming analysis.
        Emits:
        - 'event: start' with input echo
        - 'event: assessment' with deterministic risk calculation
        - 'event: delta' with streaming tokens
        - 'event: complete' with full final response
        - 'event: error' on failure
        """
        try:
            # Event 1: Start
            yield f"event: start\ndata: {json.dumps({'status': 'analyzing', 'date': request.date})}\n\n"

            # 1. Fetch events
            events = await self.event_service.get_events(date_str=request.date)

            # 2. Deterministic calculation
            risk_assessment = self.risk_engine.calculate_risk(
                date_str=request.date,
                events=events,
                origin=request.origin,
                destination=request.destination,
                corridor=request.corridor,
                time_of_day=request.time_of_day,
                transit_info=transit_info,
            )

            # Event 2: Immediate deterministic assessment
            yield f"event: assessment\ndata: {json.dumps(risk_assessment.model_dump())}\n\n"

            # 3. Stream AI advisory tokens
            prompt = self._build_prompt(request, risk_assessment)
            full_advisory: List[str] = []
            provider_used = "gemini"

            async for chunk, prov in self.llm_orchestrator.stream_with_fallback(
                prompt=prompt,
                system_prompt=SYSTEM_CROWD_INSTRUCTION,
            ):
                provider_used = prov
                full_advisory.append(chunk)
                yield f"event: delta\ndata: {json.dumps({'text': chunk})}\n\n"

            # Event 3: Complete
            final_response = CrowdAnalyzeResponse(
                request_params=request.model_dump(),
                risk_assessment=risk_assessment,
                ai_advisory="".join(full_advisory),
                llm_provider_used=provider_used,
            )
            yield f"event: complete\ndata: {json.dumps(final_response.model_dump())}\n\n"

        except Exception as exc:
            sanitized = sanitize_error_message(str(exc))
            logger.error("[CrowdAdvisorOrchestrator] Streaming error: %s", sanitized)
            yield f"event: error\ndata: {json.dumps({'error': 'Analysis failed', 'message': sanitized or 'Streaming analysis failed.'})}\n\n"

    def _build_prompt(self, req: CrowdAnalyzeRequest, assessment: RiskAssessment) -> str:
        events_summary = "\n".join(
            [f"- {e.event_name} ({e.event_category.upper()}) at {e.event_location}" for e in assessment.relevant_events]
        ) or "None recorded for this date."

        precautions_summary = "\n".join([f"- {p}" for p in assessment.suggested_travel_precautions])

        return f"""Target Date: {req.date}
Travel Context: Origin: {req.origin or 'Sholinganallur'}, Destination: {req.destination or 'T. Nagar'}, Corridor: {req.corridor or 'OMR IT Corridor'}, Time: {req.time_of_day or 'Normal'}
Deterministic Risk Level: {assessment.risk_category.value} (Score: {assessment.risk_score:.2f})
Contributing Factors:
{chr(10).join(['- ' + f for f in assessment.contributing_factors])}
Cataloged Events on this Date:
{events_summary}
Deterministic Precautions:
{precautions_summary}

Please formulate a helpful, 2-to-3 paragraph natural language advisory explaining this calculated risk level to the passenger. Highlight recommended departure adjustments and corridor bus routing."""
