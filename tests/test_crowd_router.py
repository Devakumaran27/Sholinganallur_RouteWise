"""
Module: tests/test_crowd_router.py
Purpose: Unit tests for the CrowdAdvisorRouter (LangChain router for RouteWise Crowd Advisor).
         Covers:
         - Intent classification (holiday_query, event_query, crowd_risk_query, transit_query, general_transit)
         - Tool mapping and registry verification
         - Parameter extraction (dates, years, months, corridors, origins, destinations)
         - Ambiguous inputs, empty strings, and fallback behavior
         - End-to-end route_and_execute with mock and real tools
         - Safe exception handling on tool failure
         - Preservation of deterministic crowd-risk calculation values
"""

from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.schemas.crowd import RiskAssessment, RiskCategory
from app.services.crowd.calendarific_service import CalendarificService, HolidayItem
from app.services.crowd.event_intelligence_service import EventItem
from app.services.crowd.risk_engine import CrowdRiskEngine
from app.services.crowd.router import (
    CrowdAdvisorRoute,
    CrowdAdvisorRouter,
    RouteDecision,
    RouterExecutionResult,
)
from app.services.crowd.tools import (
    calculate_crowd_risk,
    get_event_details,
    get_relevant_transit_information,
    get_tamil_nadu_holidays,
)


class TestCrowdAdvisorRouterClassification(unittest.TestCase):
    """Tests intent classification and parameter extraction across all 5 routes."""

    def setUp(self):
        self.router = CrowdAdvisorRouter()

    # 1. Holiday Query Tests
    def test_classify_holiday_query_with_year_and_month(self):
        query = "Are there any public holidays in January 2026 in Tamil Nadu?"
        decision = self.router.classify(query)
        self.assertEqual(decision.route, CrowdAdvisorRoute.HOLIDAY_QUERY)
        self.assertEqual(decision.target_tool, "get_tamil_nadu_holidays")
        self.assertGreaterEqual(decision.confidence, 0.90)
        self.assertEqual(decision.extracted_params.get("year"), 2026)
        self.assertEqual(decision.extracted_params.get("month"), 1)

    def test_classify_holiday_pongal_leave(self):
        query = "When is the Pongal holiday leave in Chennai?"
        decision = self.router.classify(query)
        self.assertEqual(decision.route, CrowdAdvisorRoute.HOLIDAY_QUERY)
        self.assertEqual(decision.target_tool, "get_tamil_nadu_holidays")
        self.assertEqual(decision.extracted_params.get("year"), 2026)

    # 2. Event Query Tests
    def test_classify_event_query_with_date_and_location(self):
        query = "What festival events or gatherings are happening on 2026-01-17 around Marina Beach?"
        decision = self.router.classify(query)
        self.assertEqual(decision.route, CrowdAdvisorRoute.EVENT_QUERY)
        self.assertEqual(decision.target_tool, "get_event_details")
        self.assertEqual(decision.extracted_params.get("date"), "2026-01-17")
        self.assertIn("Marina Beach", decision.extracted_params.get("location", ""))

    def test_classify_ipl_cricket_match_event(self):
        query = "Is there an IPL cricket match or concert on 2026-04-10 in Chennai?"
        decision = self.router.classify(query)
        self.assertEqual(decision.route, CrowdAdvisorRoute.EVENT_QUERY)
        self.assertEqual(decision.target_tool, "get_event_details")
        self.assertEqual(decision.extracted_params.get("date"), "2026-04-10")

    # 3. Crowd Risk Query Tests
    def test_classify_crowd_risk_query_with_corridor(self):
        query = "What is the crowd risk score and congestion level for OMR on 2026-01-15?"
        decision = self.router.classify(query)
        self.assertEqual(decision.route, CrowdAdvisorRoute.CROWD_RISK_QUERY)
        self.assertEqual(decision.target_tool, "calculate_crowd_risk")
        self.assertEqual(decision.extracted_params.get("date"), "2026-01-15")
        self.assertEqual(decision.extracted_params.get("corridor"), "OMR")

    def test_classify_crowd_risk_how_crowded(self):
        query = "How crowded will Sholinganallur to T. Nagar be tomorrow?"
        decision = self.router.classify(query)
        self.assertEqual(decision.route, CrowdAdvisorRoute.CROWD_RISK_QUERY)
        self.assertEqual(decision.target_tool, "calculate_crowd_risk")
        self.assertEqual(decision.extracted_params.get("origin"), "Sholinganallur")
        self.assertEqual(decision.extracted_params.get("destination"), "T. Nagar")

    # 4. Transit Query Tests
    def test_classify_transit_query_routes(self):
        query = "Which bus route connects Sholinganallur to T. Nagar?"
        decision = self.router.classify(query)
        self.assertEqual(decision.route, CrowdAdvisorRoute.TRANSIT_QUERY)
        self.assertEqual(decision.target_tool, "get_relevant_transit_information")
        self.assertEqual(decision.extracted_params.get("origin"), "Sholinganallur")
        self.assertEqual(decision.extracted_params.get("destination"), "T. Nagar")

    def test_classify_transit_query_specific_bus_number(self):
        query = "What is the frequency of bus 19B from Sholinganallur?"
        decision = self.router.classify(query)
        self.assertEqual(decision.route, CrowdAdvisorRoute.TRANSIT_QUERY)
        self.assertEqual(decision.target_tool, "get_relevant_transit_information")

    # 5. General Transit / Fallback Tests
    def test_classify_empty_query_fallback(self):
        decision = self.router.classify("")
        self.assertEqual(decision.route, CrowdAdvisorRoute.GENERAL_TRANSIT)
        self.assertIsNone(decision.target_tool)
        self.assertEqual(decision.confidence, 1.0)

    def test_classify_whitespace_query_fallback(self):
        decision = self.router.classify("    ")
        self.assertEqual(decision.route, CrowdAdvisorRoute.GENERAL_TRANSIT)
        self.assertIsNone(decision.target_tool)

    def test_classify_ambiguous_greeting_fallback(self):
        decision = self.router.classify("Hello, good morning!")
        self.assertEqual(decision.route, CrowdAdvisorRoute.GENERAL_TRANSIT)
        self.assertIsNone(decision.target_tool)

    def test_classify_out_of_domain_query_fallback(self):
        decision = self.router.classify("What is the recipe for chicken biryani?")
        self.assertEqual(decision.route, CrowdAdvisorRoute.GENERAL_TRANSIT)
        self.assertIsNone(decision.target_tool)


class TestCrowdAdvisorRouterExecution(unittest.IsolatedAsyncioTestCase):
    """Tests asynchronous execution of mapped tools and fallback workflows."""

    def setUp(self):
        self.router = CrowdAdvisorRouter()

    async def test_route_and_execute_holiday_query(self):
        """Holiday query dispatches to get_tamil_nadu_holidays and returns structured result."""
        mock_holiday = HolidayItem(
            name="Pongal",
            date="2026-01-15",
            country="IN",
            type=["Local holiday"],
        )
        with patch("app.services.crowd.tools.CalendarificService.get_holidays", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = ([mock_holiday], True)
            result = await self.router.route_and_execute("Holidays in January 2026")

            self.assertEqual(result.route, CrowdAdvisorRoute.HOLIDAY_QUERY)
            self.assertEqual(result.target_tool, "get_tamil_nadu_holidays")
            self.assertTrue(result.success)
            self.assertIsNotNone(result.tool_output)
            self.assertEqual(result.tool_output.get("status"), "success")

    async def test_route_and_execute_event_query(self):
        """Event query dispatches to get_event_details and returns festival data."""
        mock_event = EventItem(
            event_id="test-fest-1",
            event_name="Chennai Music Festival",
            event_category="cultural",
            event_date="2026-01-15",
            event_location="Mylapore",
            data_source="chennai_curated_events",
            expected_attendance_category="MODERATE",
            affected_travel_areas=["Mylapore", "Luz Corner"],
            confidence_level=0.9,
        )
        with patch("app.services.crowd.tools.EventIntelligenceService.get_events", new_callable=AsyncMock) as mock_events:
            mock_events.return_value = [mock_event]
            result = await self.router.route_and_execute("Tell me about festival events on 2026-01-15 in Mylapore")

            self.assertEqual(result.route, CrowdAdvisorRoute.EVENT_QUERY)
            self.assertEqual(result.target_tool, "get_event_details")
            self.assertTrue(result.success)
            self.assertEqual(result.tool_output.get("status"), "success")
            self.assertEqual(result.tool_output.get("count"), 1)

    async def test_route_and_execute_transit_query(self):
        """Transit query dispatches to get_relevant_transit_information and returns routes."""
        result = await self.router.route_and_execute("Bus route from Sholinganallur to T. Nagar")
        self.assertEqual(result.route, CrowdAdvisorRoute.TRANSIT_QUERY)
        self.assertEqual(result.target_tool, "get_relevant_transit_information")
        self.assertTrue(result.success)
        self.assertEqual(result.tool_output.get("status"), "success")
        self.assertIn("19B", result.tool_output.get("direct_routes", []))

    async def test_route_and_execute_general_transit_fallback(self):
        """General transit returns guidance message without invoking any tool."""
        result = await self.router.route_and_execute("How can you assist me with transit?")
        self.assertEqual(result.route, CrowdAdvisorRoute.GENERAL_TRANSIT)
        self.assertIsNone(result.target_tool)
        self.assertTrue(result.success)
        self.assertIsNone(result.tool_output)
        self.assertIn("RouteWise AI", result.general_response)

    async def test_route_and_execute_tool_failure_safe_fallback(self):
        """When an underlying tool raises an unexpected exception, router returns graceful failure."""
        mock_tool = MagicMock()
        mock_tool.name = "get_tamil_nadu_holidays"
        mock_tool.ainvoke = AsyncMock(side_effect=RuntimeError("External service timeout"))

        router = CrowdAdvisorRouter(tools={"get_tamil_nadu_holidays": mock_tool})
        result = await router.route_and_execute("Public holidays in 2026")

        self.assertEqual(result.route, CrowdAdvisorRoute.HOLIDAY_QUERY)
        self.assertFalse(result.success)
        self.assertIn("External service timeout", result.error)
        self.assertIn("safe fallback", result.general_response)

    async def test_missing_tool_in_registry_graceful_handling(self):
        """If a tool is not found in the router's registry, it reports failure safely."""
        router = CrowdAdvisorRouter(tools={})  # Empty tool registry
        result = await router.route_and_execute("Public holidays in 2026")

        self.assertEqual(result.route, CrowdAdvisorRoute.HOLIDAY_QUERY)
        self.assertFalse(result.success)
        self.assertIn("unavailable", result.error)


class TestDeterministicCrowdRiskPreservation(unittest.IsolatedAsyncioTestCase):
    """Ensures deterministic crowd-risk calculation values are strictly preserved."""

    def setUp(self):
        self.router = CrowdAdvisorRouter()
        self.engine = CrowdRiskEngine()

    @patch.object(CalendarificService, "get_holidays", new_callable=AsyncMock)
    async def test_router_executes_identical_risk_as_engine(self, mock_holidays):
        mock_holidays.return_value = ([], False)
        """Crowd risk calculated via router matches deterministic risk engine output exactly."""
        from app.services.crowd.event_intelligence_service import EventIntelligenceService

        date_str = "2026-01-15"
        origin = "Sholinganallur"
        dest = "T. Nagar"

        # 1. Fetch events exactly as the tool does
        event_service = EventIntelligenceService()
        events = await event_service.get_events(date_str=date_str)

        # 2. Direct engine assessment
        direct_assessment = self.engine.calculate_risk(
            date_str=date_str,
            events=events,
            origin=origin,
            destination=dest,
        )

        # 3. Router routed execution
        result = await self.router.route_and_execute(
            f"Calculate crowd risk score on {date_str} from {origin} to {dest}",
            override_params={"date": date_str, "origin": origin, "destination": dest},
        )

        self.assertTrue(result.success)
        self.assertEqual(result.route, CrowdAdvisorRoute.CROWD_RISK_QUERY)
        self.assertEqual(result.target_tool, "calculate_crowd_risk")

        tool_assessment = result.tool_output.get("assessment", {})
        # Verify deterministic risk category and score match exactly
        tool_cat = tool_assessment.get("risk_category")
        expected_cat = direct_assessment.risk_category.value if hasattr(direct_assessment.risk_category, "value") else direct_assessment.risk_category
        tool_cat_val = tool_cat.value if hasattr(tool_cat, "value") else str(tool_cat)
        self.assertEqual(tool_cat_val, expected_cat)
        self.assertAlmostEqual(tool_assessment.get("risk_score"), direct_assessment.risk_score, places=2)
        self.assertIn("disclaimer", tool_assessment)


class TestLangChainRunnablePipeline(unittest.IsolatedAsyncioTestCase):
    """Verifies that the router is composed of official LangChain Runnable components."""

    def setUp(self):
        self.router = CrowdAdvisorRouter()

    def test_router_exposes_runnable_instance(self):
        """CrowdAdvisorRouter compiles and exposes a LangChain Runnable pipeline."""
        from langchain_core.runnables import Runnable
        runnable = self.router.get_runnable()
        self.assertIsInstance(runnable, Runnable)

    async def test_direct_runnable_invocation_with_string(self):
        """The compiled Runnable can be directly invoked with a string input."""
        runnable = self.router.get_runnable()
        result = await runnable.ainvoke("Bus routes between Sholinganallur and T. Nagar")
        self.assertIsInstance(result, RouterExecutionResult)
        self.assertEqual(result.route, CrowdAdvisorRoute.TRANSIT_QUERY)
        self.assertEqual(result.target_tool, "get_relevant_transit_information")
        self.assertTrue(result.success)

    async def test_direct_runnable_invocation_with_dict(self):
        """The compiled Runnable can be directly invoked with a dictionary payload."""
        runnable = self.router.get_runnable()
        result = await runnable.ainvoke({
            "query": "Is there any festival event happening?",
            "override_params": {"date": "2026-01-15", "location": "Sholinganallur"}
        })
        self.assertIsInstance(result, RouterExecutionResult)
        self.assertEqual(result.route, CrowdAdvisorRoute.EVENT_QUERY)
        self.assertEqual(result.extracted_params.get("date"), "2026-01-15")
