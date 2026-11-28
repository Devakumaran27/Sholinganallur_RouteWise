"""
Module: app.services.chat_service
Purpose: Grounded question-answering service integrating semantic RAG retrieval,
         structured GTFS database queries, and Google Gemini text generation.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Dict, List, Optional

from google import genai
from google.genai import errors, types
import psycopg

from app.ai.prompts.transit_qa import TRANSIT_SYSTEM_INSTRUCTION, build_qa_prompt
from app.ai.rag.embeddings.embedding_service import (
    AuthenticationError,
    InvalidRequestError,
    RateLimitError,
    TransientServerError,
    sanitize_sensitive_data,
)
from app.core.config import settings
from app.core.user_context import authenticated_user_scope
from app.db.pool import get_db_pool
from app.schemas.rag import ChatGroundingSource, ChatResponse
from app.services.github_service import github_service
from app.services.rag_service import RAGService
from app.services.transit_service import TransitService

logger = logging.getLogger(__name__)

GITHUB_SYSTEM_INSTRUCTION = """You are RouteWise AI's GitHub Assistant.
You assist the authenticated RouteWise user by inspecting their connected GitHub repositories, source code, files, branches, issues, and pull requests using the provided GitHub tools.

CRITICAL OPERATIONAL RULES:
1. Tool-Grounded Facts: Base your responses strictly on actual data retrieved via the GitHub tools. Never hallucinate or fabricate repositories, branches, commits, file contents, issues, or pull requests.
2. Tool Selection:
   - When asked to list repositories, use `github_list_repositories`.
   - When asked about repository architecture, inspect the repository details, files, and key files (e.g., README.md, package.json, architecture docs) using `github_list_repositories`, `github_read_repository_files`, and `github_read_file_contents`.
   - When asked about issues, use `github_list_issues`.
   - When asked about pull requests, use `github_list_pull_requests`.
   - When asked to find a function or inspect code, use `github_read_repository_files` and `github_read_file_contents`.
   - When asked about project purpose or README, use `github_read_file_contents` for README.md.
3. Multi-turn Tool Usage: If you need to read multiple files or check repository files first to answer the user's question, execute the necessary tools sequentially.
4. User Context: Do NOT invent or guess user IDs. Tool calls run under the authenticated user's trusted context.
5. Error Handling: If a repository, file, or branch is not found or inaccessible, clearly explain the issue to the user.
6. Tone: Be concise, clear, structured, and developer-friendly with markdown formatting.
"""


class ChatService:
    """
    Orchestrates grounded question-answering for public transit queries.
    Combines:
    1. Semantic pgvector retrieval over document knowledge chunks via RAGService.
    2. Exact structured GTFS database lookups via TransitService.
    3. Grounded generation via Google Gemini with strict anti-hallucination prompts.
    """

    def __init__(
        self,
        client: Optional[genai.Client] = None,
        rag_service: Optional[RAGService] = None,
        model_name: Optional[str] = None,
        api_key: Optional[str] = None,
        mcp_server: Optional[Any] = None,
    ) -> None:
        """
        Initialize ChatService with Google GenAI client and RAGService.
        """
        self.model_name = model_name or settings.GEMINI_CHAT_MODEL
        self.rag_service = rag_service or RAGService()
        self._mcp_server_override = mcp_server

        if client is not None:
            self.client = client
        else:
            resolved_key = api_key if api_key is not None else settings.GEMINI_API_KEY
            if not resolved_key or not resolved_key.strip():
                raise AuthenticationError(
                    "GEMINI_API_KEY is not configured in settings or environment. "
                    "Cannot initialize Gemini chat service."
                )
            try:
                self.client = genai.Client(api_key=resolved_key)
            except Exception as exc:
                raise AuthenticationError(
                    f"Failed to initialize Google GenAI client: {exc}",
                    original_error=exc,
                )

    @property
    def mcp_server(self) -> Any:
        """Resolves the active MCPServer instance."""
        if self._mcp_server_override is not None:
            return self._mcp_server_override
        from app.mcp.server import get_mcp_server
        return get_mcp_server()

    async def ask(
        self,
        conn: Optional[psycopg.AsyncConnection] = None,
        question: str = "",
        top_k: int = 4,
        user_id: Optional[str] = None,
    ) -> ChatResponse:
        """
        Processes a commuter transport question or GitHub repository query and produces
        a grounded answer.

        Args:
            conn: Optional active PostgreSQL connection. If None, acquires a pooled connection
                  strictly for the database retrieval phase and releases it before Gemini generation.
            question: Passenger's question in natural language.
            top_k: Maximum number of semantic RAG chunks to retrieve (1-10).
            user_id: Optional authenticated RouteWise user UUID.

        Returns:
            ChatResponse: Grounded answer with grounding sources and structured data.
        """
        clean_q = question.strip()
        if len(clean_q) < 2:
            raise InvalidRequestError("Question must be at least 2 characters long.")

        # Dual-intent routing: detect GitHub queries vs Transit queries
        if self._is_github_intent(clean_q):
            return await self._handle_github_chat(question=clean_q, user_id=user_id)
            raise InvalidRequestError("Question must be at least 2 characters long.")

        # 1 & 2. Database retrieval phase: query semantic RAG chunks & structured GTFS data
        if conn is not None:
            # Caller provided an active connection (e.g. unit test with mock connection)
            rag_response = await self.rag_service.search(
                conn=conn,
                query=clean_q,
                top_k=top_k,
            )
            transit_service = TransitService(conn)
            structured_context = await self._fetch_structured_context(transit_service, clean_q)
            try:
                if not conn.autocommit and hasattr(conn, "info") and conn.info.transaction_status != 0:
                    await conn.commit()
            except Exception as exc:
                logger.debug("Non-critical commit check skipped: %s", exc)
        else:
            # Production: Acquire connection from pool strictly for DB retrieval,
            # and release it back to the pool immediately before calling Gemini!
            pool = get_db_pool()
            if pool is None:
                raise RuntimeError("Database connection pool is not initialized or unavailable.")
            async with pool.connection() as pooled_conn:
                rag_response = await self.rag_service.search(
                    conn=pooled_conn,
                    query=clean_q,
                    top_k=top_k,
                )
                transit_service = TransitService(pooled_conn)
                structured_context = await self._fetch_structured_context(transit_service, clean_q)

        # Database connection is now completely released back to the pool!
        # 3. Assemble prompt context
        user_prompt = build_qa_prompt(
            question=clean_q,
            rag_chunks=rag_response.chunks,
            structured_context=structured_context,
        )

        # 4. Invoke Gemini with strict system instruction (safe async offload, zero DB connections held!)
        answer = await self._generate_gemini_answer(user_prompt)

        # 5. Build grounding sources citation list
        grounding_sources = [
            ChatGroundingSource(
                chunk_id=c.chunk_id,
                document_id=c.document_id,
                title=c.title,
                similarity=c.similarity,
            )
            for c in rag_response.chunks
        ]

        # 6. Assemble standard operational limitations
        limitations = [
            "Static GTFS schedule feed only; does not provide real-time GPS vehicle tracking or live arrival delays.",
            "Trip travel times on the OMR corridor vary based on peak-hour Chennai traffic conditions.",
            "Stops outside verified Greater Chennai bounds have quarantined coordinates and are excluded from map rendering.",
        ]

        logger.info(
            "Chat completed: question='%s', sources=%d, structured_keys=%s",
            clean_q[:60],
            len(grounding_sources),
            list(structured_context.keys()) if structured_context else [],
        )

        return ChatResponse(
            question=clean_q,
            answer=answer,
            grounding_sources=grounding_sources,
            structured_context_used=structured_context if structured_context else None,
            limitations=limitations,
        )

    @staticmethod
    def _extract_time_filter(question: str) -> tuple[Optional[str], Optional[int]]:
        """
        Extracts explicit service time filters from natural language queries.
        Supports HH:MM:SS, HH:MM, and 12-hour AM/PM formats.
        """
        q = question.lower()
        # 1. 12-hour AM/PM format (e.g. '8 am', '8:00 am', '9:15 pm')
        m_ampm = re.search(r'\b([0-1]?\d)(?::([0-5]\d))?(?::([0-5]\d))?\s*(am|pm)\b', q)
        if m_ampm:
            h = int(m_ampm.group(1))
            m_val = int(m_ampm.group(2)) if m_ampm.group(2) else 0
            s_val = int(m_ampm.group(3)) if m_ampm.group(3) else 0
            ampm = m_ampm.group(4)
            if ampm == 'pm' and h < 12:
                h += 12
            elif ampm == 'am' and h == 12:
                h = 0
            return f"{h:02d}:{m_val:02d}:{s_val:02d}", h * 3600 + m_val * 60 + s_val

        # 2. 24-hour HH:MM:SS or HH:MM format (e.g. '08:00:00', '08:00', '8:00')
        m_24 = re.search(r'\b([0-2]?\d):([0-5]\d)(?::([0-5]\d))?\b', q)
        if m_24:
            h = int(m_24.group(1))
            m_val = int(m_24.group(2))
            s_val = int(m_24.group(3)) if m_24.group(3) else 0
            return f"{h:02d}:{m_val:02d}:{s_val:02d}", h * 3600 + m_val * 60 + s_val

        return None, None

    async def _fetch_structured_context(
        self,
        transit_service: TransitService,
        question: str,
    ) -> Dict[str, Any]:
        """
        Inspects query intent and retrieves relevant structured GTFS facts from PostgreSQL.
        """
        q_lower = question.lower()
        context: Dict[str, Any] = {}
        time_str, time_seconds = self._extract_time_filter(question)

        # Intent A: Direct Sholinganallur -> T. Nagar corridor journeys
        if any(k in q_lower for k in ("t nagar", "t. nagar", "t-nagar", "cit nagar", "direct")) or (
            time_str and any(k in q_lower for k in ("journey", "next bus", "bus to", "route 19"))
        ):
            try:
                direct_summary = await transit_service.get_direct_routes_summary()
                if direct_summary and isinstance(direct_summary, list):
                    context["verified_direct_routes_to_t_nagar"] = [
                        {
                            "route_number": r["route_number"],
                            "total_direct_trips": int(r["total_direct_trips"]),
                            "origin_stops": r["origin_stops"],
                            "destination": r["destination_stops"],
                            "operating_window": f"{r['earliest_departure']} to {r['latest_departure']}",
                            "duration_minutes": float(r["min_duration_minutes"]),
                            "intermediate_stops": int(r["intermediate_stops"]),
                        }
                        for r in direct_summary
                        if isinstance(r, dict) and "route_number" in r
                    ]
                if time_str:
                    direct_journeys = await transit_service.get_direct_journeys(after_time_str=time_str, limit=5)
                    if direct_journeys and direct_journeys.journeys:
                        context["verified_direct_journeys_to_t_nagar_after_time"] = [
                            {
                                "route_number": j.route_number,
                                "route_name": j.route_name,
                                "origin_stop_name": j.origin_stop_name,
                                "scheduled_departure": j.scheduled_departure,
                                "destination_stop_name": j.destination_stop_name,
                                "scheduled_arrival": j.scheduled_arrival,
                                "duration_minutes": j.duration_minutes,
                            }
                            for j in direct_journeys.journeys
                        ]
            except Exception as exc:
                logger.debug("Structured context lookup for direct journeys skipped: %s", exc)

        # Intent B: Routes serving Sholinganallur
        if any(k in q_lower for k in ("routes", "route numbers", "which bus", "bus lines", "line numbers", "buses serve")):
            try:
                serving_routes = await transit_service.get_sholinganallur_serving_routes(limit=58)
                if serving_routes and isinstance(serving_routes, list):
                    context["verified_sholinganallur_serving_routes"] = {
                        "total_verified_serving_routes": len(serving_routes),
                        "authoritative_route_list": [r["route_number"] for r in serving_routes if isinstance(r, dict) and "route_number" in r],
                        "top_frequent_lines": [
                            f"Line {r.get('route_number', '')} ({r.get('total_daily_trips', 0)} total trips, {r.get('sholinganallur_departure_count', 0)} departures at Sholinganallur stops)"
                            for r in serving_routes[:10]
                            if isinstance(r, dict) and "route_number" in r
                        ],
                    }
            except Exception as exc:
                logger.debug("Structured context lookup for serving routes skipped: %s", exc)

        # Intent C: Scheduled departures / Timetables
        if any(k in q_lower for k in ("time", "timing", "timetable", "schedule", "when", "departure", "frequency")) or time_str is not None:
            try:
                deps = await transit_service.get_sholinganallur_departures_overview(
                    stop_name="SHOLINGANALLUR",
                    after_time_seconds=time_seconds,
                    limit=10,
                )
                if deps and isinstance(deps, list):
                    context["verified_scheduled_departures_at_sholinganallur"] = [
                        {
                            "departure_id": d["departure_id"],
                            "trip_id": d["trip_id"],
                            "stop_id": d["stop_id"],
                            "stop_name": d["stop_name"],
                            "route_number": d["route_number"],
                            "route_name": d["route_name"],
                            "departure_time": d["departure_time"],
                        }
                        for d in deps
                        if isinstance(d, dict) and "departure_id" in d
                    ]
                if time_str and "verified_direct_journeys_to_t_nagar_after_time" not in context:
                    try:
                        direct_journeys = await transit_service.get_direct_journeys(after_time_str=time_str, limit=5)
                        if direct_journeys and direct_journeys.journeys:
                            context["verified_direct_journeys_to_t_nagar_after_time"] = [
                                {
                                    "route_number": j.route_number,
                                    "origin_stop_name": j.origin_stop_name,
                                    "destination_stop_name": j.destination_stop_name,
                                    "scheduled_departure": j.scheduled_departure,
                                    "duration_minutes": j.duration_minutes,
                                }
                                for j in direct_journeys.journeys
                            ]
                    except Exception as inner_exc:
                        logger.debug("Additional direct journeys lookup skipped: %s", inner_exc)
            except Exception as exc:
                logger.debug("Structured context lookup for departures skipped: %s", exc)

        # Intent D: Boarding locations / Bus stops
        if any(k in q_lower for k in ("board", "stops", "platform", "where", "location", "coordinate", "junction", "missing")):
            try:
                # Check for missing coordinates specifically
                if any(m in q_lower for m in ("missing", "coordinate", "quarantine", "null")):
                    missing_coords = await transit_service.get_stops_with_missing_coordinates()
                    if missing_coords and isinstance(missing_coords, list):
                        context["verified_stops_with_missing_coordinates"] = [
                            {
                                "stop_id": s["stop_id"],
                                "stop_name": s["stop_name"],
                                "latitude": s["latitude"],
                                "longitude": s["longitude"],
                                "coordinate_status": s["coordinate_status"],
                                "map_eligible": s["map_eligible"],
                            }
                            for s in missing_coords
                            if isinstance(s, dict) and "stop_id" in s
                        ]

                # General bus stops
                stops_resp = await transit_service.search_bus_stops(query="sholinganallur", limit=5)
                if stops_resp and stops_resp.stops:
                    context["sholinganallur_boarding_stops"] = [
                        f"{s.stop_name} (ID: {s.stop_id}, Map Eligible: {s.map_eligible}, Lat: {s.latitude}, Lon: {s.longitude})"
                        for s in stops_resp.stops
                    ]
            except Exception as exc:
                logger.debug("Structured context lookup for stops skipped: %s", exc)

        # Intent E: Live tracking / Real-time GPS status
        if any(k in q_lower for k in ("live", "gps", "real-time", "real time", "tracking", "track")):
            context["dataset_scope_live_tracking"] = {
                "dataset_type": "Static General Transit Feed Specification (GTFS) planned schedule feed",
                "real_time_gps_tracking_supported": False,
                "project_scope_disclaimer": "This project dataset contains static timetable schedules only and does not provide real-time GPS vehicle positions or live delay tracking.",
            }

        return context

    async def _generate_gemini_answer(self, prompt: str) -> str:
        """
        Executes Gemini generate_content asynchronously via thread offloading
        with typed error classification and non-blocking transient retries.
        """
        config_params = {
            "system_instruction": TRANSIT_SYSTEM_INSTRUCTION,
            "temperature": settings.GEMINI_CHAT_TEMPERATURE,
            "max_output_tokens": settings.GEMINI_CHAT_MAX_TOKENS,
        }
        if "lite" not in self.model_name.lower():
            try:
                config_params["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
            except Exception:
                pass

        config = types.GenerateContentConfig(**config_params)

        max_retries = settings.MAX_RETRY_ATTEMPTS
        for attempt in range(max_retries + 1):
            try:
                response = await asyncio.to_thread(
                    self.client.models.generate_content,
                    model=self.model_name,
                    contents=prompt,
                    config=config,
                )
                if not response or not response.text:
                    raise InvalidRequestError("Gemini returned an empty response.")
                return response.text.strip()
            except errors.APIError as exc:
                status_code = getattr(exc, "code", None)
                if status_code in (500, 502, 503, 504) and attempt < max_retries:
                    wait_time = 2.0 * (attempt + 1)
                    logger.warning(
                        "Transient Gemini %s error on attempt %d/%d. Retrying in %.1fs...",
                        status_code,
                        attempt + 1,
                        max_retries,
                        wait_time,
                    )
                    await asyncio.sleep(wait_time)
                    continue
                self._classify_and_raise_api_error(exc)
            except (TimeoutError, ConnectionError) as exc:
                if attempt < max_retries:
                    wait_time = 2.0 * (attempt + 1)
                    logger.warning(
                        "Network timeout on attempt %d/%d. Retrying in %.1fs...",
                        attempt + 1,
                        max_retries,
                        wait_time,
                    )
                    await asyncio.sleep(wait_time)
                    continue
                raise TransientServerError(f"Network transport timeout during chat generation: {exc}", original_error=exc)
            except Exception as exc:
                exc_str = str(exc).lower()
                if ("timeout" in exc_str or "connection" in exc_str) and attempt < max_retries:
                    wait_time = 2.0 * (attempt + 1)
                    logger.warning(
                        "Connection failure on attempt %d/%d. Retrying in %.1fs...",
                        attempt + 1,
                        max_retries,
                        wait_time,
                    )
                    await asyncio.sleep(wait_time)
                    continue
                raise

    def _classify_and_raise_api_error(self, exc: errors.APIError) -> None:
        """Classifies Google GenAI APIError into domain-specific exception types."""
        status_code = getattr(exc, "code", None)
        msg = f"Gemini API error during chat generation: {exc}"

        if status_code in (401, 403):
            raise AuthenticationError(msg, original_error=exc, status_code=status_code)
        elif status_code == 429:
            raise RateLimitError(msg, original_error=exc, status_code=status_code)
        elif status_code in (500, 502, 503, 504):
            raise TransientServerError(msg, original_error=exc, status_code=status_code)
        elif status_code in (400, 404):
            raise InvalidRequestError(msg, original_error=exc, status_code=status_code)
        else:
            raise TransientServerError(msg, original_error=exc, status_code=status_code)

    @staticmethod
    def _is_github_intent(question: str) -> bool:
        """
        Determines whether the user's query is directed at GitHub repositories,
        issues, pull requests, branches, code files, or architecture versus public transit.
        """
        q = question.lower().strip()
        patterns = [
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
        ]
        for pattern in patterns:
            if re.search(pattern, q):
                return True
        return False

    def _clean_schema_for_gemini(self, input_schema: Dict[str, Any]) -> Dict[str, Any]:
        """
        Sanitizes an MCP Pydantic input schema for Google Gemini function declarations.
        Strips user_id to enforce trusted context and normalizes types.
        """
        props = {}
        for k, v in input_schema.get("properties", {}).items():
            if k == "user_id":
                continue
            p = dict(v)
            if "anyOf" in p:
                p["type"] = "STRING"
                p.pop("anyOf", None)
            else:
                p["type"] = p.get("type", "STRING").upper()
            p.pop("title", None)
            props[k] = p
        req = [r for r in input_schema.get("required", []) if r != "user_id"]
        return {"type": "OBJECT", "properties": props, "required": req}

    def _build_gemini_tools(self, mcp_tools: List[Any]) -> List[types.Tool]:
        """Builds Gemini types.Tool declarations from registered MCP tools."""
        function_declarations = []
        for t in mcp_tools:
            if t.name.startswith("github_"):
                cleaned_schema = self._clean_schema_for_gemini(t.input_schema)
                fd = types.FunctionDeclaration(
                    name=t.name,
                    description=t.description,
                    parameters=cleaned_schema,
                )
                function_declarations.append(fd)
        return [types.Tool(function_declarations=function_declarations)]

    @staticmethod
    def _parse_mcp_call_result(call_result: Any) -> Dict[str, Any]:
        """Parses the MCP CallToolResult content into a dictionary."""
        if getattr(call_result, "is_error", False):
            error_msg = "Tool execution encountered an error."
            if getattr(call_result, "content", None) and hasattr(call_result.content[0], "text"):
                error_msg = call_result.content[0].text
            return {"status": "error", "message": error_msg}

        if getattr(call_result, "content", None) and len(call_result.content) > 0:
            first_content = call_result.content[0]
            if hasattr(first_content, "text"):
                text_data = first_content.text
                try:
                    return json.loads(text_data)
                except Exception:
                    return {"status": "success", "raw_text": text_data}
        return {"status": "success"}

    async def _handle_github_chat(
        self,
        question: str,
        user_id: Optional[str] = None,
    ) -> ChatResponse:
        """
        Orchestrates GitHub question answering via Gemini function calling and MCP tools.
        Enforces strict user identity isolation and token protection.
        """
        # 1. Verify user authentication
        if not user_id:
            return ChatResponse(
                question=question,
                answer=(
                    "Authentication is required to access your GitHub repositories. "
                    "Please sign in to RouteWise."
                ),
                grounding_sources=[],
                structured_context_used=None,
                limitations=["Authentication required."],
            )

        # 2. Verify GitHub integration status
        try:
            status_data = await github_service.get_connection_status(user_id)
        except Exception as exc:
            logger.warning("[GitHub Chat] Connection status check failed for user %s: %s", user_id, exc)
            status_data = {"connected": False}

        if not status_data.get("connected", False):
            return ChatResponse(
                question=question,
                answer=(
                    "You have not connected your GitHub account to RouteWise yet. "
                    "Please navigate to the Plugins page (/plugins) and click 'Add' on the GitHub plugin "
                    "to authorize RouteWise to access your permitted repositories."
                ),
                grounding_sources=[],
                structured_context_used={"github_status": "not_connected"},
                limitations=["Requires active GitHub OAuth connection under the Plugins page."],
            )

        # 3. Discover and format GitHub MCP tools for Gemini
        try:
            all_tools = await self.mcp_server.list_tools()
        except Exception as exc:
            logger.error("[GitHub Chat] Could not list MCP tools: %s", exc)
            all_tools = []

        gemini_tools = self._build_gemini_tools(all_tools)

        # 4. Configure Gemini with GitHub system instructions and tools
        config_params = {
            "system_instruction": GITHUB_SYSTEM_INSTRUCTION,
            "temperature": 0.2,
            "max_output_tokens": 2048,
            "tools": gemini_tools,
        }
        if "lite" not in self.model_name.lower():
            try:
                config_params["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
            except Exception:
                pass

        config = types.GenerateContentConfig(**config_params)

        contents: List[types.Content] = [
            types.Content(
                role="user",
                parts=[types.Part.from_text(text=question)],
            )
        ]

        max_iterations = 5
        iterations = 0
        tools_executed: List[Dict[str, Any]] = []
        grounding_sources: List[ChatGroundingSource] = []
        final_answer = ""

        # 5. Execute function-calling loop inside authenticated user scope
        async with authenticated_user_scope(user_id):
            while iterations < max_iterations:
                iterations += 1

                # Async call to Gemini with non-blocking thread offloading
                try:
                    response = await asyncio.to_thread(
                        self.client.models.generate_content,
                        model=self.model_name,
                        contents=contents,
                        config=config,
                    )
                except errors.APIError as api_err:
                    self._classify_and_raise_api_error(api_err)
                except Exception as exc:
                    logger.error("[GitHub Chat] Gemini generation failure: %s", exc)
                    raise

                if not response:
                    raise InvalidRequestError("Gemini returned an empty response.")

                # Check for function calls
                function_calls = getattr(response, "function_calls", None)
                if not function_calls:
                    final_answer = (response.text or "").strip()
                    break

                # Add model's candidate turn with function call parts to contents
                if response.candidates and response.candidates[0].content:
                    contents.append(response.candidates[0].content)

                # Execute all requested function calls
                response_parts: List[types.Part] = []
                for fc in function_calls:
                    tool_name = fc.name
                    raw_args = dict(fc.args) if fc.args else {}

                    # Sanitize arguments: enforce authenticated user identity
                    tool_args = {k: v for k, v in raw_args.items() if k != "user_id"}
                    tool_args["user_id"] = user_id

                    try:
                        call_res = await self.mcp_server.call_tool(tool_name, tool_args)
                        parsed_res = self._parse_mcp_call_result(call_res)
                    except Exception as tool_exc:
                        logger.error("[GitHub Chat] MCP tool '%s' error: %s", tool_name, tool_exc)
                        parsed_res = {"status": "error", "message": str(tool_exc)}

                    tools_executed.append({
                        "tool": tool_name,
                        "args": {k: v for k, v in tool_args.items() if k != "user_id"},
                        "status": parsed_res.get("status", "unknown"),
                    })

                    # Extract grounding source metadata
                    if tool_name == "github_list_repositories" and "repositories" in parsed_res:
                        for repo in parsed_res.get("repositories", [])[:5]:
                            repo_name = repo.get("name") or repo.get("full_name") or "repo"
                            grounding_sources.append(
                                ChatGroundingSource(
                                    chunk_id=str(repo.get("id", repo_name)),
                                    document_id=repo.get("full_name", repo_name),
                                    title=f"GitHub Repository: {repo_name}",
                                    similarity=1.0,
                                )
                            )
                    elif "owner" in tool_args and "repo" in tool_args:
                        ref_title = f"{tool_name}: {tool_args['owner']}/{tool_args['repo']}"
                        if "path" in tool_args and tool_args["path"]:
                            ref_title += f" ({tool_args['path']})"
                        grounding_sources.append(
                            ChatGroundingSource(
                                chunk_id=f"{tool_args['owner']}/{tool_args['repo']}",
                                document_id=tool_name,
                                title=ref_title,
                                similarity=1.0,
                            )
                        )

                    response_parts.append(
                        types.Part.from_function_response(
                            name=tool_name,
                            response={"result": parsed_res},
                        )
                    )

                contents.append(
                    types.Content(
                        role="user",
                        parts=response_parts,
                    )
                )
            else:
                logger.warning("[GitHub Chat] Exceeded max tool-calling iterations (%d)", max_iterations)
                try:
                    summary_resp = await asyncio.to_thread(
                        self.client.models.generate_content,
                        model=self.model_name,
                        contents=contents,
                        config=config,
                    )
                    final_answer = (summary_resp.text or "").strip()
                except Exception:
                    final_answer = "Completed maximum tool execution steps. Information was retrieved from GitHub."

        if not final_answer:
            final_answer = "I retrieved the requested information from your GitHub account, but could not synthesize a detailed answer."

        return ChatResponse(
            question=question,
            answer=final_answer,
            grounding_sources=grounding_sources,
            structured_context_used={"github_tools_executed": tools_executed} if tools_executed else None,
            limitations=[
                "Information retrieved live from authenticated user's GitHub integration.",
                "Repository access is restricted to permissions authorized by the user.",
            ],
        )
