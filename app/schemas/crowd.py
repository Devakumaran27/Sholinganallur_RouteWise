"""
Module: app.schemas.crowd
Purpose: Pydantic schemas for Crowd Advisor requests, responses, holidays,
         Chennai local events, deterministic risk assessments, and streaming events.
"""

from __future__ import annotations

from enum import Enum
import re
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator


class RiskCategory(str, Enum):
    """Categorical crowd risk indicator levels."""
    LOW = "LOW"
    MODERATE = "MODERATE"
    HIGH = "HIGH"
    VERY_HIGH = "VERY_HIGH"


class ConfidenceLevel(str, Enum):
    """Confidence level of the crowd-risk estimation."""
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


class HolidayItem(BaseModel):
    """Structured holiday representation from Calendarific API."""
    name: str = Field(..., description="Holiday or observance name")
    description: Optional[str] = Field(None, description="Detailed holiday summary")
    country: str = Field(default="IN", description="ISO 3166-1 country code")
    date: str = Field(..., description="Holiday date formatted as YYYY-MM-DD")
    type: List[str] = Field(default_factory=list, description="Holiday classifications (National, Local, etc.)")
    locations: Optional[str] = Field(None, description="Geographic applicability (e.g., 'All', 'Tamil Nadu')")
    states: Optional[List[Dict[str, Any]]] = Field(None, description="State-specific sub-metadata if provided")

    model_config = ConfigDict(extra="ignore")


class HolidaysResponse(BaseModel):
    """Response payload for regional holidays."""
    total: int = Field(..., description="Total holidays found")
    year: int = Field(..., description="Calendar year")
    region: str = Field(..., description="Region filter code (e.g., 'in-tn')")
    holidays: List[HolidayItem] = Field(default_factory=list, description="List of regional holidays")
    cached: bool = Field(default=False, description="Whether result was served from cache")


class EventItem(BaseModel):
    """Structured event information combining holidays, festivals, and curated local Chennai events."""
    event_id: str = Field(..., description="Unique slug or identifier for the event")
    event_name: str = Field(..., description="Display title of the event or festival")
    event_category: str = Field(
        ...,
        description="Category: 'festival', 'sports', 'shopping', 'cultural', 'public_holiday', 'observance', 'commuter_peak'",
    )
    event_date: str = Field(..., description="Primary date of the event (YYYY-MM-DD)")
    start_time: Optional[str] = Field(None, description="Estimated start time (HH:MM) if known")
    end_time: Optional[str] = Field(None, description="Estimated end time (HH:MM) if known")
    event_location: str = Field(..., description="Venue or primary neighborhood (e.g., 'Marina Beach', 'T. Nagar')")
    data_source: str = Field(
        ...,
        description="Source of event data: 'calendarific_api' or 'chennai_curated_events'",
    )
    expected_attendance_category: Optional[str] = Field(
        None,
        description="Categorical attendance indicator only when supported by evidence: 'LOW', 'MODERATE', 'HIGH', 'VERY_HIGH'",
    )
    affected_travel_areas: List[str] = Field(
        default_factory=list,
        description="Transit corridors or stops likely experiencing increased passenger pressure",
    )
    confidence_level: float = Field(
        default=0.8,
        ge=0.0,
        le=1.0,
        description="Confidence score for this event record (0.0 to 1.0)",
    )

    model_config = ConfigDict(extra="ignore")


class EventsResponse(BaseModel):
    """Response payload for combined Chennai events and festivals."""
    total: int = Field(..., description="Total events retrieved")
    query_date: Optional[str] = Field(None, description="Queried date if filtered")
    events: List[EventItem] = Field(default_factory=list, description="List of structured event records")


class RiskAssessment(BaseModel):
    """Deterministic and explainable crowd-risk assessment result."""
    risk_category: RiskCategory = Field(..., description="Calculated crowd risk level: LOW, MODERATE, HIGH, VERY_HIGH")
    risk_score: float = Field(..., ge=0.0, le=1.0, description="Normalized risk index from 0.0 (minimal) to 1.0 (extreme)")
    explanation: str = Field(..., description="Deterministic factual summary explaining why this risk level was assigned")
    contributing_factors: List[str] = Field(
        default_factory=list,
        description="Specific factors contributing to the estimated score",
    )
    relevant_events: List[EventItem] = Field(
        default_factory=list,
        description="Events and holidays influencing this date and corridor",
    )
    data_source: List[str] = Field(
        default_factory=list,
        description="All contributing data sources (e.g. ['calendarific_api', 'chennai_curated_events'])",
    )
    confidence_level: ConfidenceLevel = Field(
        default=ConfidenceLevel.HIGH,
        description="Overall confidence in this assessment",
    )
    data_freshness: str = Field(
        ...,
        description="Indication of data freshness and cache validity",
    )
    limitations: List[str] = Field(
        default_factory=lambda: [
            "Estimated indicators based on scheduled events and historical travel patterns.",
            "Not real-time crowd sensor, CCTV, or live GPS telemetry measurements.",
            "Unscheduled local disruptions, weather, and traffic diversions may alter actual corridor conditions.",
        ],
        description="Explicit operational caveats",
    )
    suggested_travel_precautions: List[str] = Field(
        default_factory=list,
        description="Actionable timing and routing guidance for the commuter",
    )
    disclaimer: str = Field(
        default="These are estimated crowd-risk indicators based on available event and transport information. They are not live crowd measurements.",
        description="Mandatory disclaimer required by project policy",
    )


class CrowdAnalyzeRequest(BaseModel):
    """Request payload for deterministic crowd-risk analysis and optional AI advisory."""
    date: str = Field(
        ...,
        pattern=r"^\d{4}-\d{2}-\d{2}$",
        description="Target date in ISO format YYYY-MM-DD",
        examples=["2026-11-15"],
    )
    origin: Optional[str] = Field(
        None,
        max_length=100,
        description="Optional departure bus stop or locality (e.g. 'Sholinganallur')",
        examples=["Sholinganallur"],
    )
    destination: Optional[str] = Field(
        None,
        max_length=100,
        description="Optional destination bus stop or hub (e.g. 'T. Nagar')",
        examples=["T. Nagar"],
    )
    corridor: Optional[str] = Field(
        None,
        max_length=100,
        description="Optional corridor name (e.g. 'OMR', 'Sholinganallur - T. Nagar Corridor')",
        examples=["OMR"],
    )
    time_of_day: Optional[str] = Field(
        None,
        max_length=20,
        description="Optional time of travel formatted as HH:MM or peak description",
        examples=["09:30"],
    )

    model_config = ConfigDict(extra="forbid")


class CrowdAnalyzeResponse(BaseModel):
    """Complete response payload containing deterministic risk assessment and optional LLM advisory."""
    request_params: Dict[str, Any] = Field(..., description="Echo of validated input query parameters")
    risk_assessment: RiskAssessment = Field(..., description="Deterministic risk calculation result")
    ai_advisory: Optional[str] = Field(
        None,
        description="Natural language summary and recommendations generated by the LLM orchestrator",
    )
    llm_provider_used: Optional[str] = Field(
        None,
        description="LLM provider that generated the natural language advisory (e.g. 'gemini', 'fallback_deterministic')",
    )
