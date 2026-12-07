"""
Module: app.services.crowd.risk_engine
Purpose: Deterministic, explainable crowd-risk calculation engine for Chennai transit
         routes and the Sholinganallur corridor. Uses mathematical heuristics over
         verified events, holiday categories, corridor proximity, and transit capacity.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional
from datetime import datetime, timezone

from app.schemas.crowd import (
    ConfidenceLevel,
    EventItem,
    RiskAssessment,
    RiskCategory,
)

logger = logging.getLogger("uvicorn.error")

# Attendance category numeric weights
ATTENDANCE_WEIGHTS: Dict[str, float] = {
    "VERY_HIGH": 0.40,
    "HIGH": 0.28,
    "MODERATE": 0.15,
    "LOW": 0.05,
}

# Category baseline weights
CATEGORY_WEIGHTS: Dict[str, float] = {
    "festival": 0.25,
    "shopping": 0.25,
    "sports": 0.25,
    "commuter_peak": 0.20,
    "public_holiday": 0.18,
    "cultural": 0.12,
    "observance": 0.05,
}

# Key Chennai corridor keywords
CORRIDOR_KEYWORDS: Dict[str, List[str]] = {
    "sholinganallur": ["sholinganallur", "omr", "karapakkam", "navalpur", "siruseri", "thoraipakkam", "perungudi"],
    "tnagar": ["t. nagar", "t nagar", "panagal park", "usman", "mambalam", "saidapet", "pond bazaar"],
    "marina": ["marina", "kamarajar", "triplicane", "mylapore", "santhome", "besant nagar"],
    "chepauk": ["chepauk", "triplicane", "wallajah", "mount road", "government estate"],
}


class CrowdRiskEngine:
    """
    Deterministic calculation engine for transit crowd risk indicators.
    Guarantees reproducible, audit-traceable risk classifications without LLM hallucination.
    """

    def calculate_risk(
        self,
        date_str: str,
        events: List[EventItem],
        origin: Optional[str] = None,
        destination: Optional[str] = None,
        corridor: Optional[str] = None,
        time_of_day: Optional[str] = None,
        transit_info: Optional[Dict[str, Any]] = None,
    ) -> RiskAssessment:
        """
        Evaluate events, corridor relevance, transit capacity, and calculate deterministic score.
        """
        contributing_factors: List[str] = []
        data_sources: set[str] = set()
        relevant_events: List[EventItem] = []
        travel_precautions: List[str] = []

        # Baseline risk for an ordinary weekday/weekend
        base_score = 0.10
        contributing_factors.append("Base corridor transit baseline (score: 0.10)")

        # 1. Day of week consideration
        try:
            target_dt = datetime.strptime(date_str, "%Y-%m-%d")
            is_weekend = target_dt.weekday() in (5, 6)
            weekday_name = target_dt.strftime("%A")
            if is_weekend:
                contributing_factors.append(f"{weekday_name} travel profile: Commuter IT volumes decrease, recreational hubs peak.")
            else:
                base_score += 0.05
                contributing_factors.append(f"{weekday_name} regular weekday commuter transit flow.")
        except ValueError:
            weekday_name = "Target date"

        # 2. Evaluate events occurring on this date
        event_impact_score = 0.0
        corridor_focus = f"{origin or ''} {destination or ''} {corridor or ''}".lower()

        for event in events:
            if event.event_date != date_str:
                continue

            relevant_events.append(event)
            data_sources.add(event.data_source)

            cat_weight = CATEGORY_WEIGHTS.get(event.event_category.lower(), 0.10)
            att_weight = ATTENDANCE_WEIGHTS.get(
                (event.expected_attendance_category or "MODERATE").upper(), 0.15
            )

            # Proximity & corridor overlap multiplier
            overlap_multiplier = self._compute_corridor_overlap(event, corridor_focus)

            event_contribution = (cat_weight + att_weight) * overlap_multiplier
            event_impact_score += event_contribution

            factor_desc = (
                f"Event '{event.event_name}' ({event.event_category.upper()}, source: {event.data_source}): "
                f"adds +{event_contribution:.2f} (corridor relevance multiplier {overlap_multiplier:.1f}x)"
            )
            contributing_factors.append(factor_desc)

            # Generate specific precautions based on event type
            if event.event_category == "shopping":
                travel_precautions.append(
                    f"Expect significant pedestrian congestion in {event.event_location}. Allow 20-30 minutes extra travel time."
                )
            elif event.event_category == "sports":
                travel_precautions.append(
                    f"Major sporting crowd near {event.event_location}. Consider utilizing Metro/MRTS rather than road transit during match entry/exit hours."
                )
            elif event.event_category == "festival":
                travel_precautions.append(
                    f"Festival travel rush affecting {', '.join(event.affected_travel_areas[:3])}. Travel before 09:00 or after 20:30 to avoid peak crowd."
                )

        # 3. Incorporate public transit connectivity adjustments if available
        if transit_info:
            direct_routes_count = transit_info.get("direct_routes_count", 0)
            if direct_routes_count > 0:
                contributing_factors.append(
                    f"RouteWise transit catalog confirms {direct_routes_count} direct route(s) serving this corridor (e.g. 19B, 570)."
                )
            data_sources.add("routewise_gtfs_catalog")

        # 4. Final score tally and normalization
        total_score = min(1.0, max(0.05, base_score + event_impact_score))

        # 5. Deterministic classification thresholds
        if total_score >= 0.80:
            category = RiskCategory.VERY_HIGH
            summary = (
                f"VERY HIGH crowd risk estimated for {date_str}. Major large-scale events or peak festival "
                f"shopping activities heavily impact the designated corridor. Extended travel delays and high "
                f"bus passenger loading are anticipated."
            )
        elif total_score >= 0.55:
            category = RiskCategory.HIGH
            summary = (
                f"HIGH crowd risk estimated for {date_str}. Significant scheduled events or commuter surges "
                f"are likely to congest connecting bus routes and transit interchange hubs."
            )
        elif total_score >= 0.30:
            category = RiskCategory.MODERATE
            summary = (
                f"MODERATE crowd risk estimated for {date_str}. Local observances or standard weekday peak "
                f"corridor transit traffic may cause localized boarding delays."
            )
        else:
            category = RiskCategory.LOW
            summary = (
                f"LOW crowd risk estimated for {date_str}. No major festival gatherings or sports matches "
                f"are cataloged for this date. Transit is expected to operate on normal schedules."
            )

        if not travel_precautions:
            travel_precautions.append("Standard transit schedules apply. Plan normal departure timing.")

        return RiskAssessment(
            risk_category=category,
            risk_score=round(total_score, 2),
            explanation=summary,
            contributing_factors=contributing_factors,
            relevant_events=relevant_events,
            data_source=sorted(list(data_sources)) if data_sources else ["chennai_baseline_model"],
            confidence_level=ConfidenceLevel.HIGH if relevant_events else ConfidenceLevel.MEDIUM,
            data_freshness=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            suggested_travel_precautions=travel_precautions,
        )

    def _compute_corridor_overlap(self, event: EventItem, query_corridor: str) -> float:
        """
        Evaluate if event's location or affected travel areas overlap with the user's travel request.
        Returns a scaling multiplier (0.8x for unrelated distant hub, up to 1.5x for direct corridor match).
        """
        if not query_corridor.strip():
            # Default to Sholinganallur context if unspecified
            query_corridor = "sholinganallur omr"

        event_text = f"{event.event_location} {' '.join(event.affected_travel_areas)}".lower()

        # Check for direct word matches
        matched_words = 0
        for token in query_corridor.split():
            if len(token) > 2 and token in event_text:
                matched_words += 1

        if matched_words >= 2:
            return 1.5
        elif matched_words == 1:
            return 1.25

        # Check regional corridor keywords
        for cluster, keywords in CORRIDOR_KEYWORDS.items():
            query_in_cluster = any(k in query_corridor for k in keywords)
            event_in_cluster = any(k in event_text for k in keywords)
            if query_in_cluster and event_in_cluster:
                return 1.4

        # Distant or citywide event
        if "citywide" in event_text or "tamil nadu" in event_text:
            return 1.0

        return 0.8
