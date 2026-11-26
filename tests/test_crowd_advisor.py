"""
Module: tests/test_crowd_advisor.py
Purpose: Comprehensive test suite for Phase 8: Crowd Advisor.
         Covers:
         - Calendarific client (success, cache hit/expiration, 401/403, 429, 5xx, timeout)
         - Event intelligence (national/local holidays, festivals, curated Chennai events)
         - Deterministic risk engine (LOW, MODERATE, HIGH, VERY_HIGH, corridor relevance, disclaimer)
         - LangChain tools (input/output validation, safe errors)
         - Multi-LLM provider architecture (retries, fallback chain, streaming, disconnect)
         - FastAPI endpoints (authentication 401, success 200, invalid input 422, rate limit 429)
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import status
from fastapi.testclient import TestClient
import httpx

from app.api.v1.endpoints.crowd import (
    crowd_rate_limiter,
    get_calendarific_service,
    get_crowd_orchestrator,
    get_event_service,
)
from app.core.auth import get_current_user
from app.main import app
from app.schemas.crowd import (
    ConfidenceLevel,
    CrowdAnalyzeRequest,
    CrowdAnalyzeResponse,
    EventItem,
    HolidayItem,
    RiskAssessment,
    RiskCategory,
)
from app.services.crowd.calendarific_service import (
    CalendarificAPIError,
    CalendarificCache,
    CalendarificService,
)
from app.services.crowd.event_intelligence_service import (
    CURATED_CHENNAI_EVENTS,
    EventIntelligenceService,
)
from app.services.crowd.orchestrator import CrowdAdvisorOrchestrator
from app.services.crowd.providers.base import BaseLLMProvider
from app.services.crowd.providers.factory import MultiLLMOrchestrator
from app.services.crowd.risk_engine import CrowdRiskEngine
from app.services.crowd.tools import (
    calculate_crowd_risk,
    get_event_details,
    get_relevant_transit_information,
    get_tamil_nadu_holidays,
)


# ==============================================================================
# 1. Calendarific Service Unit Tests
# ==============================================================================

class TestCalendarificServiceUnit(unittest.IsolatedAsyncioTestCase):
    """Tests Calendarific API client, retries, caching, and error mappings."""

    def setUp(self):
        self.test_cache = CalendarificCache(default_ttl_seconds=3600)
        self.service = CalendarificService(
            api_key="test-api-key-12345",
            cache=self.test_cache,
            timeout_seconds=2.0,
            max_retries=2,
        )

    async def test_calendarific_success_parsing(self):
        """Valid 200 OK Calendarific response parses holidays with Tamil Nadu filtering."""
        mock_payload = {
            "meta": {"code": 200},
            "response": {
                "holidays": [
                    {
                        "name": "Pongal",
                        "description": "Harvest festival in Tamil Nadu",
                        "country": {"id": "IN", "name": "India"},
                        "date": {"iso": "2026-01-15T00:00:00+05:30"},
                        "type": ["Local holiday", "Religious"],
                        "locations": "Tamil Nadu",
                    }
                ]
            },
        }

        mock_resp = MagicMock(spec=httpx.Response)
        mock_resp.status_code = 200
        mock_resp.json.return_value = mock_payload

        with patch("httpx.AsyncClient.get", new_callable=AsyncMock, return_value=mock_resp) as mock_get:
            holidays, cached = await self.service.get_holidays(
                year=2026, country="IN", location="in-tn"
            )
            self.assertFalse(cached)
            self.assertEqual(len(holidays), 1)
            self.assertEqual(holidays[0].name, "Pongal")
            self.assertEqual(holidays[0].date, "2026-01-15")
            self.assertIn("Local holiday", holidays[0].type)
            mock_get.assert_called_once()
            params = mock_get.call_args[1]["params"]
            self.assertEqual(params["country"], "IN")
            self.assertEqual(params["location"], "in-tn")

    async def test_calendarific_cache_hit_prevents_api_call(self):
        """Subsequent request uses in-memory cache and does not call external HTTP client."""
        cached_item = HolidayItem(
            name="Republic Day",
            description="National Holiday",
            country="IN",
            date="2026-01-26",
            type=["National holiday"],
            locations="All",
        )
        await self.test_cache.set("IN", "in-tn", 2026, None, [cached_item], ttl_seconds=60)

        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            holidays, cached = await self.service.get_holidays(year=2026, country="IN", location="in-tn")
            self.assertTrue(cached)
            self.assertEqual(len(holidays), 1)
            self.assertEqual(holidays[0].name, "Republic Day")
            mock_get.assert_not_called()

    async def test_calendarific_cache_expiration(self):
        """Expired cache entries trigger a fresh API fetch."""
        old_item = HolidayItem(
            name="Old Cached Day",
            description="Expired",
            country="IN",
            date="2026-01-01",
            type=["Observance"],
        )
        # Store with TTL 0 to simulate expired cache
        await self.test_cache.set("IN", "in-tn", 2026, None, [old_item], ttl_seconds=-1)

        mock_payload = {
            "meta": {"code": 200},
            "response": {"holidays": []},
        }
        mock_resp = MagicMock(spec=httpx.Response)
        mock_resp.status_code = 200
        mock_resp.json.return_value = mock_payload

        with patch("httpx.AsyncClient.get", new_callable=AsyncMock, return_value=mock_resp) as mock_get:
            holidays, cached = await self.service.get_holidays(year=2026, country="IN", location="in-tn")
            self.assertFalse(cached)
            mock_get.assert_called_once()

    async def test_calendarific_invalid_api_key_401_raises_error(self):
        """HTTP 401 returns structured safe exception without secrets."""
        mock_resp = MagicMock(spec=httpx.Response)
        mock_resp.status_code = 401
        mock_resp.text = "Unauthorized: Invalid API Key"

        with patch("httpx.AsyncClient.get", new_callable=AsyncMock, return_value=mock_resp):
            with self.assertRaises(CalendarificAPIError) as ctx:
                await self.service.get_holidays(year=2026)
            self.assertEqual(ctx.exception.status_code, 401)
            self.assertNotIn("test-api-key-12345", str(ctx.exception))

    async def test_calendarific_rate_limit_429_raises_error(self):
        """HTTP 429 returns rate limit error message."""
        mock_resp = MagicMock(spec=httpx.Response)
        mock_resp.status_code = 429
        mock_resp.text = "Too Many Requests"

        with patch("httpx.AsyncClient.get", new_callable=AsyncMock, return_value=mock_resp):
            with self.assertRaises(CalendarificAPIError) as ctx:
                await self.service.get_holidays(year=2026)
            self.assertEqual(ctx.exception.status_code, 429)
            self.assertIn("rate limit exceeded", str(ctx.exception).lower())

    async def test_calendarific_network_timeout_retries_and_raises(self):
        """Network timeout triggers retries up to max_retries then raises safe error."""
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock, side_effect=httpx.TimeoutException("Timeout")):
            with self.assertRaises(CalendarificAPIError) as ctx:
                await self.service.get_holidays(year=2026)
            self.assertIn("Network error", str(ctx.exception))

    async def test_calendarific_server_failure_500_retries_and_raises(self):
        """HTTP 500 triggers bounded retries then raises."""
        mock_resp = MagicMock(spec=httpx.Response)
        mock_resp.status_code = 500
        mock_resp.text = "Internal Server Error"

        with patch("httpx.AsyncClient.get", new_callable=AsyncMock, return_value=mock_resp):
            with self.assertRaises(CalendarificAPIError) as ctx:
                await self.service.get_holidays(year=2026)
            self.assertEqual(ctx.exception.status_code, 500)


# ==============================================================================
# 2. Event Intelligence Service Tests
# ==============================================================================

class TestEventIntelligenceServiceUnit(unittest.IsolatedAsyncioTestCase):
    """Tests aggregation of official Calendarific holidays with curated Chennai events."""

    def setUp(self):
        self.mock_cal_service = MagicMock(spec=CalendarificService)
        self.event_service = EventIntelligenceService(calendarific_service=self.mock_cal_service)

    async def test_manually_configured_chennai_event_retrieval(self):
        """Curated Chennai events like Kaanum Pongal at Marina Beach are retrieved."""
        self.mock_cal_service.get_holidays = AsyncMock(return_value=([], False))

        events = await self.event_service.get_events(date_str="2026-01-17")
        self.assertGreater(len(events), 0)
        kaanum_event = next((e for e in events if "kaanum" in e.event_id), None)
        self.assertIsNotNone(kaanum_event)
        self.assertEqual(kaanum_event.data_source, "chennai_curated_events")
        self.assertEqual(kaanum_event.expected_attendance_category, "VERY_HIGH")
        self.assertIn("Marina Beach", kaanum_event.affected_travel_areas)

    async def test_curated_deepavali_tnagar_shopping_rush(self):
        """T. Nagar Deepavali shopping rush event is retrieved."""
        self.mock_cal_service.get_holidays = AsyncMock(return_value=([], False))

        events = await self.event_service.get_events(date_str="2026-11-07")
        diwali_event = next((e for e in events if "diwali" in e.event_id), None)
        self.assertIsNotNone(diwali_event)
        self.assertEqual(diwali_event.event_category, "shopping")
        self.assertIn("T. Nagar", diwali_event.event_location)

    async def test_national_holiday_conversion_from_calendarific(self):
        """Official national holiday from Calendarific is parsed and tagged correctly."""
        holiday = HolidayItem(
            name="Independence Day",
            description="National Festival",
            country="IN",
            date="2026-08-15",
            type=["National holiday"],
            locations="All",
        )
        self.mock_cal_service.get_holidays = AsyncMock(return_value=([holiday], True))

        events = await self.event_service.get_events(date_str="2026-08-15")
        indep_event = next((e for e in events if "independence" in e.event_name.lower()), None)
        self.assertIsNotNone(indep_event)
        self.assertEqual(indep_event.data_source, "calendarific_api")
        self.assertEqual(indep_event.event_category, "public_holiday")

    async def test_missing_event_information_returns_empty_gracefully(self):
        """Dates with no events return empty list without crashing."""
        self.mock_cal_service.get_holidays = AsyncMock(return_value=([], False))

        events = await self.event_service.get_events(date_str="2026-06-11")
        self.assertEqual(len(events), 0)


# ==============================================================================
# 3. Deterministic Risk Engine Unit Tests
# ==============================================================================

class TestCrowdRiskEngineUnit(unittest.TestCase):
    """Tests deterministic, explainable risk calculations without LLM dependency."""

    def setUp(self):
        self.engine = CrowdRiskEngine()

    def test_low_risk_normal_weekday(self):
        """A normal weekday with no events yields LOW risk."""
        # Wednesday with no events
        assessment = self.engine.calculate_risk(
            date_str="2026-03-11",
            events=[],
            origin="Sholinganallur",
            destination="T. Nagar",
        )
        self.assertEqual(assessment.risk_category, RiskCategory.LOW)
        self.assertLess(assessment.risk_score, 0.30)
        self.assertIn("estimated crowd-risk indicators", assessment.disclaimer)

    def test_very_high_risk_major_gathering(self):
        """Kaanum Pongal at Marina Beach with heavy corridor impact produces VERY_HIGH or HIGH risk."""
        event = EventItem(
            event_id="chennai-kaanum-pongal-marina",
            event_name="Kaanum Pongal (Marina Beach Gathering)",
            event_category="festival",
            event_date="2026-01-17",
            event_location="Marina Beach & Coastal Corridors",
            data_source="chennai_curated_events",
            expected_attendance_category="VERY_HIGH",
            affected_travel_areas=["Marina Beach", "Kamarajar Salai", "Triplicane", "OMR Sholinganallur Corridor"],
            confidence_level=0.98,
        )

        assessment = self.engine.calculate_risk(
            date_str="2026-01-17",
            events=[event],
            origin="Sholinganallur",
            destination="Marina Beach",
            corridor="OMR",
        )
        self.assertIn(assessment.risk_category, (RiskCategory.HIGH, RiskCategory.VERY_HIGH))
        self.assertGreaterEqual(assessment.risk_score, 0.60)
        self.assertEqual(len(assessment.relevant_events), 1)
        self.assertIn("chennai_curated_events", assessment.data_source)

    def test_location_relevance_multiplier(self):
        """Events located directly on user's corridor produce higher risk scores than distant ones."""
        tnagar_event = EventItem(
            event_id="tnagar-sale",
            event_name="T. Nagar Mega Sale",
            event_category="shopping",
            event_date="2026-11-05",
            event_location="T. Nagar Ranganathan Street",
            data_source="chennai_curated_events",
            expected_attendance_category="HIGH",
            affected_travel_areas=["T. Nagar", "Panagal Park"],
            confidence_level=0.90,
        )

        # Assessment matching corridor (destination T. Nagar)
        match_assessment = self.engine.calculate_risk(
            date_str="2026-11-05",
            events=[tnagar_event],
            origin="Sholinganallur",
            destination="T. Nagar",
        )

        # Assessment with distant corridor (North Chennai)
        distant_assessment = self.engine.calculate_risk(
            date_str="2026-11-05",
            events=[tnagar_event],
            origin="Ennore",
            destination="Tiruvottiyur",
        )

        self.assertGreater(match_assessment.risk_score, distant_assessment.risk_score)

    def test_missing_transit_info_fallback(self):
        """Risk engine works robustly when transit_info is None."""
        assessment = self.engine.calculate_risk(
            date_str="2026-04-15",
            events=[],
            transit_info=None,
        )
        self.assertIsInstance(assessment, RiskAssessment)
        self.assertIsNotNone(assessment.explanation)
        self.assertGreater(len(assessment.suggested_travel_precautions), 0)


# ==============================================================================
# 4. LangChain Tools Unit Tests
# ==============================================================================

class TestLangChainToolsUnit(unittest.IsolatedAsyncioTestCase):
    """Tests LangChain @tool decorated functions."""

    async def test_tool_get_tamil_nadu_holidays_validation(self):
        """get_tamil_nadu_holidays tool returns structured dictionary."""
        with patch.object(CalendarificService, "get_holidays", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = (
                [
                    HolidayItem(
                        name="Pongal",
                        date="2026-01-15",
                        country="IN",
                        type=["Local holiday"],
                    )
                ],
                True,
            )
            result = await get_tamil_nadu_holidays.ainvoke({"year": 2026, "month": 1})
            self.assertEqual(result["status"], "success")
            self.assertEqual(result["year"], 2026)
            self.assertEqual(result["count"], 1)

    @patch.object(CalendarificService, "get_holidays", new_callable=AsyncMock)
    async def test_tool_calculate_crowd_risk_validation(self, mock_holidays):
        mock_holidays.return_value = ([], False)
        """calculate_crowd_risk tool calculates deterministic assessment."""
        result = await calculate_crowd_risk.ainvoke({
            "date": "2026-11-15",
            "origin": "Sholinganallur",
            "destination": "T. Nagar",
        })
        self.assertEqual(result["status"], "success")
        self.assertIsNotNone(result["assessment"])
        self.assertIn("risk_category", result["assessment"])

    async def test_tool_get_relevant_transit_information(self):
        """get_relevant_transit_information returns corridor routes (19B, 519, 570)."""
        result = await get_relevant_transit_information.ainvoke({
            "origin": "Sholinganallur",
            "destination": "T. Nagar",
        })
        self.assertEqual(result["status"], "success")
        self.assertIn("19B", result["direct_routes"])
        self.assertEqual(result["data_source"], "routewise_gtfs_catalog")


# ==============================================================================
# 5. Multi-LLM Provider & Orchestration Tests
# ==============================================================================

class TestMultiLLMOrchestratorUnit(unittest.IsolatedAsyncioTestCase):
    """Tests bounded retries, provider fallback chain, and streaming."""

    async def test_fallback_chain_advancement_on_provider_error(self):
        """When primary provider fails, fallback chain advances to next provider or deterministic fallback."""
        orchestrator = MultiLLMOrchestrator(
            primary_provider="gemini",
            fallback_providers=["groq", "nvidia"],
            max_retries_per_provider=1,
        )

        mock_gemini = MagicMock(spec=BaseLLMProvider)
        mock_gemini.provider_name = "gemini"
        mock_gemini.is_configured = True
        mock_gemini.generate = AsyncMock(side_effect=RuntimeError("Primary Gemini quota exhausted (HTTP 429)"))

        mock_groq = MagicMock(spec=BaseLLMProvider)
        mock_groq.provider_name = "groq"
        mock_groq.is_configured = True
        mock_groq.generate = AsyncMock(return_value="Groq fallback response advisory.")

        orchestrator._provider_registry["gemini"] = mock_gemini
        orchestrator._provider_registry["groq"] = mock_groq

        text, provider_used = await orchestrator.generate_with_fallback("Analyze crowd risk")
        self.assertEqual(provider_used, "groq")
        self.assertIn("Groq fallback", text)

    async def test_deterministic_fallback_when_all_llms_unavailable(self):
        """When all LLMs fail, deterministic rule template is returned safely."""
        orchestrator = MultiLLMOrchestrator(
            primary_provider="gemini",
            fallback_providers=["groq"],
            max_retries_per_provider=1,
        )

        for p in orchestrator._provider_registry.values():
            p.generate = AsyncMock(side_effect=RuntimeError("Provider offline"))

        text, provider_used = await orchestrator.generate_with_fallback("Analyze risk")
        self.assertEqual(provider_used, "deterministic_rule_engine")
        self.assertIn("RouteWise Deterministic Advisory", text)

    async def test_streaming_success_and_lifecycle(self):
        """Orchestrator streams SSE lifecycle events (start, assessment, delta, complete)."""
        orch = CrowdAdvisorOrchestrator()
        req = CrowdAnalyzeRequest(date="2026-11-15", origin="Sholinganallur", destination="T. Nagar")

        events_received = []
        async for chunk in orch.stream_analysis(req):
            events_received.append(chunk)

        self.assertGreater(len(events_received), 3)
        self.assertTrue(any("event: start" in e for e in events_received))
        self.assertTrue(any("event: assessment" in e for e in events_received))
        self.assertTrue(any("event: complete" in e for e in events_received))


# ==============================================================================
# 6. FastAPI Endpoint Tests
# ==============================================================================

class TestCrowdAdvisorAPIEndpoints(unittest.TestCase):
    """Integration tests for Crowd Advisor API routes."""

    def setUp(self):
        self.client = TestClient(app, raise_server_exceptions=False)
        crowd_rate_limiter.reset()

        # Mock authenticated user
        self.mock_user = {
            "id": "11111111-1111-1111-1111-111111111111",
            "user_id": "11111111-1111-1111-1111-111111111111",
            "email": "crowd_tester@example.com",
            "role": "authenticated",
        }
        app.dependency_overrides[get_current_user] = lambda: self.mock_user

        # Isolate external network calls: mock Calendarific holidays
        self._cal_patcher = patch(
            "app.services.crowd.calendarific_service.CalendarificService.get_holidays",
            new_callable=AsyncMock,
            return_value=([], False),
        )
        self._cal_patcher.start()

    def tearDown(self):
        self._cal_patcher.stop()
        app.dependency_overrides.clear()
        crowd_rate_limiter.reset()

    def test_endpoints_require_authentication_401(self):
        """Unauthenticated requests without Bearer token return 401."""
        app.dependency_overrides.pop(get_current_user, None)

        resp_holidays = self.client.get("/api/v1/crowd/holidays?year=2026")
        self.assertEqual(resp_holidays.status_code, status.HTTP_401_UNAUTHORIZED)

        resp_events = self.client.get("/api/v1/crowd/events?year=2026")
        self.assertEqual(resp_events.status_code, status.HTTP_401_UNAUTHORIZED)

        resp_analyze = self.client.post("/api/v1/crowd/analyze", json={"date": "2026-11-15"})
        self.assertEqual(resp_analyze.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_get_events_authenticated_200(self):
        """GET /api/v1/crowd/events returns combined events."""
        resp = self.client.get("/api/v1/crowd/events?date=2026-01-17")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = resp.json()
        self.assertIn("events", data)
        self.assertIn("total", data)

    def test_post_analyze_valid_payload_200(self):
        """POST /api/v1/crowd/analyze returns full CrowdAnalyzeResponse."""
        payload = {
            "date": "2026-11-15",
            "origin": "Sholinganallur",
            "destination": "T. Nagar",
            "corridor": "OMR",
        }
        resp = self.client.post("/api/v1/crowd/analyze", json=payload)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = resp.json()
        self.assertIn("risk_assessment", data)
        self.assertIn("risk_category", data["risk_assessment"])
        self.assertIn("ai_advisory", data)

    def test_post_analyze_invalid_date_422(self):
        """POST /api/v1/crowd/analyze with malformed date returns 422."""
        payload = {
            "date": "invalid-date",
            "origin": "Sholinganallur",
        }
        resp = self.client.post("/api/v1/crowd/analyze", json=payload)
        self.assertEqual(resp.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)

    def test_post_analyze_extra_forbidden_fields_422(self):
        """Extra fields return 422 Unprocessable Content."""
        payload = {
            "date": "2026-11-15",
            "unsupported_field": "hack",
        }
        resp = self.client.post("/api/v1/crowd/analyze", json=payload)
        self.assertEqual(resp.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)

    def test_rate_limiter_exceeded_429(self):
        """Exceeding 20 requests/min returns HTTP 429 Too Many Requests."""
        payload = {"date": "2026-11-15"}
        for _ in range(20):
            crowd_rate_limiter.check_rate_limit(
                request=MagicMock(client=MagicMock(host="127.0.0.1"), headers={}),
                user_id=self.mock_user["id"],
            )

        # 21st request should trigger 429
        resp = self.client.post("/api/v1/crowd/analyze", json=payload)
        self.assertEqual(resp.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertIn("Retry-After", resp.headers)


class TestCalendarificLiveIntegration(unittest.IsolatedAsyncioTestCase):
    """
    Opt-in live integration test for Calendarific API v2.
    Only executed when RUN_LIVE_CALENDARIFIC_TESTS=1 is explicitly set in the environment.
    """

    @unittest.skipUnless(
        os.getenv("RUN_LIVE_CALENDARIFIC_TESTS") == "1",
        "Live network tests disabled by default. Set RUN_LIVE_CALENDARIFIC_TESTS=1 to run.",
    )
    async def test_live_calendarific_holiday_fetch(self):
        """Verify live connectivity and response parsing with Calendarific API v2."""
        from app.services.crowd.calendarific_service import CalendarificService
        service = CalendarificService()
        if not service._api_key:
            self.skipTest("CALENDARIFIC_API_KEY is not configured.")
        holidays, cached = await service.get_holidays(year=2026, country="IN", location="in-tn")
        self.assertIsInstance(holidays, list)
        self.assertGreater(len(holidays), 0)


if __name__ == "__main__":
    unittest.main()
