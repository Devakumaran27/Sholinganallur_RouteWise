"""
Module: app.api.v1.endpoints.crowd
Purpose: FastAPI router for the RouteWise Crowd Advisor feature.
         Provides authenticated endpoints for Tamil Nadu regional holidays,
         Chennai festival & sporting events, deterministic crowd-risk calculation,
         and SSE-based interactive streaming.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse

from app.core.auth import get_current_user
from app.core.rate_limiter import InMemoryRateLimiter
from app.schemas.crowd import (
    CrowdAnalyzeRequest,
    CrowdAnalyzeResponse,
    EventsResponse,
    HolidaysResponse,
)
from app.services.crowd.calendarific_service import CalendarificService
from app.services.crowd.event_intelligence_service import EventIntelligenceService
from app.services.crowd.orchestrator import CrowdAdvisorOrchestrator

logger = logging.getLogger("uvicorn.error")

router = APIRouter(prefix="/crowd", tags=["Crowd Advisor"])

# Dedicated sliding-window rate limiter for crowd analytics (20 requests/minute)
crowd_rate_limiter = InMemoryRateLimiter(
    max_requests=20,
    window_seconds=60,
    resource_name="Crowd Advisor",
)

# Service singletons
_calendarific_service = CalendarificService()
_event_service = EventIntelligenceService(calendarific_service=_calendarific_service)
_orchestrator = CrowdAdvisorOrchestrator(event_service=_event_service)


def get_calendarific_service() -> CalendarificService:
    return _calendarific_service


def get_event_service() -> EventIntelligenceService:
    return _event_service


def get_crowd_orchestrator() -> CrowdAdvisorOrchestrator:
    return _orchestrator


@router.get(
    "/holidays",
    response_model=HolidaysResponse,
    summary="Retrieve Tamil Nadu regional holidays & observances",
    status_code=status.HTTP_200_OK,
)
async def get_holidays(
    request: Request,
    year: int = Query(..., ge=2020, le=2035, description="Calendar year (2020-2035)"),
    month: Optional[int] = Query(None, ge=1, le=12, description="Optional month filter (1-12)"),
    current_user: Dict[str, Any] = Depends(get_current_user),
    service: CalendarificService = Depends(get_calendarific_service),
) -> HolidaysResponse:
    """
    Authenticated endpoint returning official national and state holidays for Tamil Nadu.
    Employs memory-backed caching to protect external Calendarific quota limits.
    """
    user_id = current_user.get("id") or current_user.get("user_id")
    crowd_rate_limiter.check_rate_limit(request, user_id)

    try:
        holidays, cached = await service.get_holidays(
            year=year,
            country="IN",
            location="in-tn",
        )
        if month:
            holidays = [h for h in holidays if int(h.date.split("-")[1]) == month]

        return HolidaysResponse(
            total=len(holidays),
            year=year,
            region="Tamil Nadu (in-tn)",
            holidays=holidays,
            cached=cached,
        )
    except Exception as exc:
        logger.error("[CrowdAPI] Error retrieving holidays: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to retrieve holiday calendar. Please try again later.",
        )


@router.get(
    "/events",
    response_model=EventsResponse,
    summary="Retrieve Chennai local festivals and corridor events",
    status_code=status.HTTP_200_OK,
)
async def get_events(
    request: Request,
    date: Optional[str] = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="Specific date (YYYY-MM-DD)"),
    month: Optional[int] = Query(None, ge=1, le=12, description="Optional month (1-12)"),
    year: Optional[int] = Query(None, ge=2020, le=2035, description="Optional year (2020-2035)"),
    location: Optional[str] = Query(None, max_length=100, description="Optional neighborhood/venue filter"),
    current_user: Dict[str, Any] = Depends(get_current_user),
    service: EventIntelligenceService = Depends(get_event_service),
) -> EventsResponse:
    """
    Authenticated endpoint retrieving aggregated festival, sporting, and shopping events
    affecting Chennai corridors (Sholinganallur, T. Nagar, Marina, Chepauk).
    """
    user_id = current_user.get("id") or current_user.get("user_id")
    crowd_rate_limiter.check_rate_limit(request, user_id)

    try:
        events = await service.get_events(
            date_str=date,
            month=month,
            year=year,
            location=location,
        )
        return EventsResponse(
            total=len(events),
            query_date=date,
            events=events,
        )
    except Exception as exc:
        logger.error("[CrowdAPI] Error retrieving events: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to retrieve event intelligence.",
        )


@router.post(
    "/analyze",
    response_model=CrowdAnalyzeResponse,
    summary="Calculate deterministic crowd risk and generate AI advisory",
    status_code=status.HTTP_200_OK,
)
async def analyze_crowd_risk(
    request: Request,
    payload: CrowdAnalyzeRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
    orchestrator: CrowdAdvisorOrchestrator = Depends(get_crowd_orchestrator),
) -> CrowdAnalyzeResponse:
    """
    Authenticated endpoint calculating deterministic crowd risk for a specified date and transit route.
    Returns calculated risk category, contributing factors, precautions, and natural language explanation.
    """
    user_id = current_user.get("id") or current_user.get("user_id")
    crowd_rate_limiter.check_rate_limit(request, user_id)

    try:
        return await orchestrator.analyze(payload)
    except Exception as exc:
        logger.error("[CrowdAPI] Error calculating crowd risk: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An error occurred while assessing transit crowd risk. Please try again.",
        )


@router.post(
    "/analyze/stream",
    summary="Stream crowd risk analysis via Server-Sent Events (SSE)",
    status_code=status.HTTP_200_OK,
)
async def stream_crowd_risk(
    request: Request,
    payload: CrowdAnalyzeRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
    orchestrator: CrowdAdvisorOrchestrator = Depends(get_crowd_orchestrator),
) -> StreamingResponse:
    """
    Authenticated Server-Sent Events endpoint streaming real-time crowd risk evaluation.
    Emits start, deterministic assessment, content deltas, and completion events.
    Handles client disconnection safely.
    """
    user_id = current_user.get("id") or current_user.get("user_id")
    crowd_rate_limiter.check_rate_limit(request, user_id)

    async def sse_event_publisher():
        try:
            async for sse_chunk in orchestrator.stream_analysis(payload):
                # Disconnect guard
                if await request.is_disconnected():
                    logger.info("[CrowdAPI] Client disconnected during SSE stream.")
                    break
                yield sse_chunk
        except asyncio.CancelledError:
            logger.info("[CrowdAPI] SSE stream cancelled by client disconnect.")
        except Exception as exc:
            logger.error("[CrowdAPI] Exception during SSE publishing: %s", exc)
            yield f"event: error\ndata: {{\"error\": \"Internal server error during streaming\"}}\n\n"

    return StreamingResponse(
        sse_event_publisher(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
