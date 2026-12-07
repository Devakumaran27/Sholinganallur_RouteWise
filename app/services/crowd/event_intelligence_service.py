"""
Module: app.services.crowd.event_intelligence_service
Purpose: Combines official Calendarific holiday feeds with manually curated Chennai
         local festival, shopping, sporting, and transit corridor events.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional
from datetime import datetime

from app.schemas.crowd import EventItem, HolidayItem
from app.services.crowd.calendarific_service import CalendarificService

logger = logging.getLogger("uvicorn.error")

# ==============================================================================
# Curated Chennai Local Events & Congestion Catalysts
# ==============================================================================

# Annual recurring or date-specific Chennai events
CURATED_CHENNAI_EVENTS: List[Dict[str, Any]] = [
    # 1. PONGAL FESTIVAL SEASON (Mid-January)
    {
        "event_id": "chennai-pongal-bhogi",
        "event_name": "Bhogi Pongal (Festival Eve & Bonfires)",
        "event_category": "festival",
        "month": 1,
        "day": 14,
        "start_time": "05:00",
        "end_time": "12:00",
        "event_location": "Citywide / Chennai Suburban Transit Hubs",
        "expected_attendance_category": "HIGH",
        "affected_travel_areas": ["Tambaram", "Kilambakkam (KCBT)", "CMBT Koyambedu", "Guindy", "OMR Sholinganallur"],
        "confidence_level": 0.95,
        "notes": "Mass outbound migration from Chennai; smoke and early morning travel surges toward bus terminals.",
    },
    {
        "event_id": "chennai-thai-pongal",
        "event_name": "Thai Pongal (Harvest Festival)",
        "event_category": "festival",
        "month": 1,
        "day": 15,
        "start_time": "06:00",
        "end_time": "20:00",
        "event_location": "Citywide & Residential Quarters",
        "expected_attendance_category": "MODERATE",
        "affected_travel_areas": ["Mylapore", "T. Nagar", "Triplicane", "Thiruvanmiyur", "Sholinganallur"],
        "confidence_level": 0.95,
        "notes": "Intra-city temple visits and family reunions. Bus frequency operates on holiday schedule.",
    },
    {
        "event_id": "chennai-mattu-pongal",
        "event_name": "Mattu Pongal",
        "event_category": "festival",
        "month": 1,
        "day": 16,
        "start_time": "08:00",
        "end_time": "21:00",
        "event_location": "Temples & Cultural Centers",
        "expected_attendance_category": "MODERATE",
        "affected_travel_areas": ["Mylapore", "Vadapalani", "T. Nagar", "Sholinganallur"],
        "confidence_level": 0.95,
        "notes": "Elevated temple transit; suburban movement.",
    },
    {
        "event_id": "chennai-kaanum-pongal-marina",
        "event_name": "Kaanum Pongal (Marina Beach & Coastal Gathering)",
        "event_category": "festival",
        "month": 1,
        "day": 17,
        "start_time": "11:00",
        "end_time": "22:00",
        "event_location": "Marina Beach, Besant Nagar (Elliot's Beach) & ECR/OMR",
        "expected_attendance_category": "VERY_HIGH",
        "affected_travel_areas": [
            "Marina Beach",
            "Kamarajar Salai",
            "Triplicane",
            "Mylapore",
            "Santhome",
            "Besant Nagar",
            "Thiruvanmiyur",
            "OMR Sholinganallur Corridor",
            "ECR",
        ],
        "confidence_level": 0.98,
        "notes": "Hundreds of thousands assemble along Kamarajar Salai and ECR beaches. Massive traffic diversions and heavy MTC bus crowding.",
    },

    # 2. DEEPAVALI / DIWALI SHOPPING & EXODUS (October / November)
    {
        "event_id": "chennai-diwali-shopping-tnagar-peak",
        "event_name": "Deepavali Festival Shopping Peak (T. Nagar Hub)",
        "event_category": "shopping",
        "month": 11,
        "day": 7,
        "start_time": "10:00",
        "end_time": "22:30",
        "event_location": "T. Nagar (Ranganathan St, Pondy Bazaar, Usman Road)",
        "expected_attendance_category": "VERY_HIGH",
        "affected_travel_areas": ["T. Nagar", "Panagal Park", "Saidapet", "Mambalam", "Mount Road (Anna Salai)", "Kodambakkam"],
        "confidence_level": 0.92,
        "notes": "Extreme pedestrian density on Ranganathan Street and Usman Road. Buses connecting Sholinganallur to T. Nagar (e.g. 19B, 519) experience peak boarding.",
    },
    {
        "event_id": "chennai-diwali-main",
        "event_name": "Deepavali Festival Day",
        "event_category": "festival",
        "month": 11,
        "day": 8,
        "start_time": "05:00",
        "end_time": "23:00",
        "event_location": "Citywide",
        "expected_attendance_category": "HIGH",
        "affected_travel_areas": ["Kilambakkam (KCBT)", "Tambaram", "CMBT", "Central Station", "Egmore"],
        "confidence_level": 0.95,
        "notes": "Major state public holiday. Return passenger influx occurs in the evening and following morning.",
    },

    # 3. CHEPAUK CRICKET MATCHES (M.A. Chidambaram Stadium)
    {
        "event_id": "chennai-chepauk-cricket-ipl",
        "event_name": "Chepauk Stadium Major Cricket Match Day",
        "event_category": "sports",
        "month": 4,
        "day": 20,
        "start_time": "16:00",
        "end_time": "23:30",
        "event_location": "M.A. Chidambaram Stadium, Chepauk",
        "expected_attendance_category": "VERY_HIGH",
        "affected_travel_areas": [
            "Chepauk",
            "Triplicane",
            "Wallajah Road",
            "Mount Road (Anna Salai)",
            "Government Estate",
            "Marina Promenade",
        ],
        "confidence_level": 0.88,
        "notes": "Stadium capacity 38,000+. Wallajah Road, Bells Road, and Mount Road experience heavy vehicular traffic and packed MRTS/bus services.",
    },

    # 4. T. NAGAR AADI SHOPPING SEASON (Mid-July to Mid-August)
    {
        "event_id": "chennai-aadi-shopping-rush",
        "event_name": "Aadi Discount Shopping Surge (T. Nagar & Purasaiwakkam)",
        "event_category": "shopping",
        "month": 8,
        "day": 2,
        "start_time": "11:00",
        "end_time": "21:30",
        "event_location": "T. Nagar & Purasaiwakkam High Road",
        "expected_attendance_category": "HIGH",
        "affected_travel_areas": ["T. Nagar", "Panagal Park", "Mambalam", "Saidapet", "Purasaiwakkam"],
        "confidence_level": 0.85,
        "notes": "Aadi clearance sales draw shoppers across Tamil Nadu into T. Nagar retail corridors.",
    },

    # 5. MARGAZHI MUSIC & DANCE SEASON (December - January)
    {
        "event_id": "chennai-margazhi-music-season",
        "event_name": "Margazhi December Music & Cultural Festival",
        "event_category": "cultural",
        "month": 12,
        "day": 24,
        "start_time": "16:00",
        "end_time": "21:30",
        "event_location": "Mylapore, Mandaveli & Alwarpet Sabhas",
        "expected_attendance_category": "MODERATE",
        "affected_travel_areas": ["Mylapore", "Luz Corner", "Mandaveli", "Alwarpet", "TTK Road", "Santhome"],
        "confidence_level": 0.90,
        "notes": "Evening influx of classical music rasikas around Mylapore and Music Academy. Local roads experience slow-moving traffic.",
    },

    # 6. SHOLINGANALLUR TECH CORRIDOR COMMUTER RUSH (Weekday Peak vs Weekend)
    {
        "event_id": "sholinganallur-tech-commuter-peak",
        "event_name": "Sholinganallur IT Corridor Commuter Surge",
        "event_category": "commuter_peak",
        "month": 11,
        "day": 18,
        "start_time": "08:30",
        "end_time": "11:30",
        "event_location": "Sholinganallur Junction & OMR IT SEZs",
        "expected_attendance_category": "HIGH",
        "affected_travel_areas": ["Sholinganallur", "Perungudi", "Thoraipakkam", "Navalur", "Siruseri IT Park", "Medavakkam"],
        "confidence_level": 0.92,
        "notes": "Peak office rush on OMR Rajiv Gandhi Salai and Sholinganallur-Medavakkam link road.",
    },
]


class EventIntelligenceService:
    """
    Coordinates festival, holiday, and Chennai corridor event intelligence.
    Combines live/cached Calendarific holidays with verified local curated events.
    """

    def __init__(self, calendarific_service: Optional[CalendarificService] = None):
        self.calendarific_service = calendarific_service or CalendarificService()

    async def get_events(
        self,
        date_str: Optional[str] = None,
        month: Optional[int] = None,
        year: Optional[int] = None,
        location: Optional[str] = None,
    ) -> List[EventItem]:
        """
        Aggregate official holidays and curated local Chennai events according to query filters.
        """
        events: List[EventItem] = []

        # 1. Gather Calendarific holidays if year is provided or date_str is provided
        target_year = year
        target_month = month
        target_day = None

        if date_str:
            parts = date_str.strip().split("-")
            if len(parts) == 3:
                target_year = int(parts[0])
                target_month = int(parts[1])
                target_day = int(parts[2])

        if target_year:
            try:
                holidays, _ = await self.calendarific_service.get_holidays(
                    year=target_year,
                    country="IN",
                    location="in-tn",
                )
                for h in holidays:
                    # Apply date filters
                    if date_str and h.date != date_str:
                        continue
                    if target_month:
                        h_parts = h.date.split("-")
                        if len(h_parts) == 3 and int(h_parts[1]) != target_month:
                            continue

                    event_item = self._convert_holiday_to_event(h)
                    events.append(event_item)
            except Exception as exc:
                logger.warning("[EventIntelligence] Failed to retrieve Calendarific holidays: %s", exc)

        # 2. Gather Curated Chennai local events
        for curated in CURATED_CHENNAI_EVENTS:
            curated_month = curated.get("month")
            curated_day = curated.get("day")

            # Year substitution if querying specific year
            event_year = target_year or 2026
            curated_date_str = f"{event_year:04d}-{curated_month:02d}-{curated_day:02d}"

            if date_str and curated_date_str != date_str:
                continue
            if target_month and curated_month != target_month:
                continue

            # Location filter if specified
            if location and location.strip():
                clean_loc = location.strip().lower()
                event_loc = curated.get("event_location", "").lower()
                affected = [a.lower() for a in curated.get("affected_travel_areas", [])]
                if clean_loc not in event_loc and not any(clean_loc in a for a in affected):
                    continue

            events.append(
                EventItem(
                    event_id=curated["event_id"],
                    event_name=curated["event_name"],
                    event_category=curated["event_category"],
                    event_date=curated_date_str,
                    start_time=curated.get("start_time"),
                    end_time=curated.get("end_time"),
                    event_location=curated["event_location"],
                    data_source="chennai_curated_events",
                    expected_attendance_category=curated.get("expected_attendance_category"),
                    affected_travel_areas=curated.get("affected_travel_areas", []),
                    confidence_level=curated.get("confidence_level", 0.85),
                )
            )

        return events

    def _convert_holiday_to_event(self, holiday: HolidayItem) -> EventItem:
        """
        Map a Calendarific HolidayItem into the unified EventItem structure.
        """
        # Determine likely affected corridors based on holiday type
        affected: List[str] = ["Citywide Public Transit"]
        types_lower = [t.lower() for t in holiday.type]

        category = "public_holiday"
        if any("religious" in t for t in types_lower):
            category = "festival"
            affected.extend(["Mylapore Temples", "Triplicane", "Thiruvanmiyur"])
        elif any("observance" in t for t in types_lower):
            category = "observance"

        # National or major state holidays impact terminal hubs
        if any(t in ("national holiday", "gazetted") for t in types_lower):
            affected.extend(["Kilambakkam (KCBT)", "Tambaram Hub", "Central Station"])

        attendance: Optional[str] = "MODERATE"
        if category == "festival":
            attendance = "HIGH"

        slug = holiday.name.lower().replace(" ", "-").replace("'", "").replace(".", "")
        return EventItem(
            event_id=f"cal-{slug}-{holiday.date}",
            event_name=holiday.name,
            event_category=category,
            event_date=holiday.date,
            start_time="00:00",
            end_time="23:59",
            event_location="Tamil Nadu / Chennai",
            data_source="calendarific_api",
            expected_attendance_category=attendance,
            affected_travel_areas=affected,
            confidence_level=0.95,
        )
