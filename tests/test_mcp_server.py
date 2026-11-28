"""
Module: tests/test_mcp_server.py
Purpose: Test suite for Phase 2: Crowd Advisor Model Context Protocol (MCP) Server.
         Covers:
         - Tool discovery (verifying all 4 tools registered with typed schemas)
         - Tool invocation (valid execution of holidays, events, risk, transit)
         - Input validation (safely rejecting out-of-range years, bad date regex)
         - Service failure resilience (graceful error dictionaries without leaking secrets/traces)
         - MCP client adapter and LangChain router integration (CrowdAdvisorRouter.from_mcp_server)
         - Parity of deterministic crowd-risk calculation through MCP
         - Transport compatibility (Starlette HTTP application generation)
"""

from __future__ import annotations

import json
import unittest
from unittest.mock import AsyncMock, patch

from starlette.applications import Starlette

from app.mcp.adapter import MCPToolAdapter, create_mcp_tool_registry
from app.mcp.server import create_mcp_server, get_mcp_app, get_mcp_server
from app.schemas.crowd import RiskCategory
from app.services.crowd.calendarific_service import HolidayItem
from app.services.crowd.event_intelligence_service import EventIntelligenceService, EventItem
from app.services.crowd.risk_engine import CrowdRiskEngine
from app.services.crowd.router import CrowdAdvisorRoute, CrowdAdvisorRouter


class TestMCPToolDiscovery(unittest.IsolatedAsyncioTestCase):
    """Tests MCP tool discovery, descriptions, and input schemas."""

    async def asyncSetUp(self):
        self.server = create_mcp_server()

    async def test_all_four_crowd_tools_registered(self):
        """All four Crowd Advisor tools are registered on the MCP server."""
        tools = await self.server.list_tools()
        tool_names = [t.name for t in tools]

        expected_tools = [
            "get_tamil_nadu_holidays",
            "get_event_details",
            "calculate_crowd_risk",
            "get_relevant_transit_information",
        ]
        for expected in expected_tools:
            self.assertIn(expected, tool_names, f"Tool '{expected}' missing from MCP discovery")

    async def test_tool_descriptions_and_input_schemas(self):
        """Registered tools have human-readable descriptions and structured schemas."""
        tools = await self.server.list_tools()
        tool_dict = {t.name: t for t in tools}

        holiday_tool = tool_dict["get_tamil_nadu_holidays"]
        self.assertTrue(len(holiday_tool.description) > 10)
        self.assertIn("Tamil Nadu", holiday_tool.description)
        self.assertIn("properties", holiday_tool.input_schema)
        self.assertIn("year", holiday_tool.input_schema["properties"])

        risk_tool = tool_dict["calculate_crowd_risk"]
        self.assertIn("date", risk_tool.input_schema["properties"])


class TestMCPToolInvocation(unittest.IsolatedAsyncioTestCase):
    """Tests invoking tools via the official MCP call_tool interface."""

    async def asyncSetUp(self):
        self.server = create_mcp_server()

    async def test_invoke_get_tamil_nadu_holidays_success(self):
        """get_tamil_nadu_holidays returns structured holiday data."""
        mock_holiday = HolidayItem(
            name="Pongal",
            date="2026-01-15",
            country="IN",
            type=["Local holiday"],
        )
        with patch("app.services.crowd.tools.CalendarificService.get_holidays", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = ([mock_holiday], True)
            result = await self.server.call_tool("get_tamil_nadu_holidays", {"year": 2026, "month": 1})

            self.assertFalse(result.is_error)
            parsed = json.loads(result.content[0].text)
            self.assertEqual(parsed.get("status"), "success")
            self.assertEqual(parsed.get("year"), 2026)
            self.assertEqual(parsed.get("count"), 1)

    async def test_invoke_get_event_details_success(self):
        """get_event_details returns curated Chennai events."""
        mock_event = EventItem(
            event_id="test-fest-1",
            event_name="Music Festival",
            event_category="cultural",
            event_date="2026-01-15",
            event_location="Mylapore",
            data_source="chennai_curated_events",
            expected_attendance_category="MODERATE",
            affected_travel_areas=["Mylapore"],
            confidence_level=0.9,
        )
        with patch("app.services.crowd.tools.EventIntelligenceService.get_events", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = [mock_event]
            result = await self.server.call_tool("get_event_details", {"date": "2026-01-15", "location": "Mylapore"})

            self.assertFalse(result.is_error)
            parsed = json.loads(result.content[0].text)
            self.assertEqual(parsed.get("status"), "success")
            self.assertEqual(parsed.get("count"), 1)

    @patch("app.services.crowd.tools.CalendarificService.get_holidays", new_callable=AsyncMock)
    async def test_invoke_calculate_crowd_risk_success(self, mock_holidays):
        mock_holidays.return_value = ([], False)
        """calculate_crowd_risk executes deterministic assessment."""
        result = await self.server.call_tool(
            "calculate_crowd_risk",
            {"date": "2026-11-15", "origin": "Sholinganallur", "destination": "T. Nagar"},
        )
        self.assertFalse(result.is_error)
        parsed = json.loads(result.content[0].text)
        self.assertEqual(parsed.get("status"), "success")
        self.assertIsNotNone(parsed.get("assessment"))
        self.assertIn("risk_score", parsed["assessment"])
        self.assertIn("risk_category", parsed["assessment"])

    async def test_invoke_get_relevant_transit_information_success(self):
        """get_relevant_transit_information returns Sholinganallur corridor details."""
        result = await self.server.call_tool(
            "get_relevant_transit_information",
            {"origin": "Sholinganallur", "destination": "T. Nagar"},
        )
        self.assertFalse(result.is_error)
        parsed = json.loads(result.content[0].text)
        self.assertEqual(parsed.get("status"), "success")
        self.assertIn("19B", parsed.get("direct_routes", []))


class TestMCPInputValidationAndErrorHandling(unittest.IsolatedAsyncioTestCase):
    """Tests schema validation and resilience against invalid inputs or service crashes."""

    async def asyncSetUp(self):
        self.server = create_mcp_server()

    async def test_invalid_holiday_year_rejected(self):
        """Year outside 2020-2035 returns structured error without crashing."""
        result = await self.server.call_tool("get_tamil_nadu_holidays", {"year": 1999})
        parsed = json.loads(result.content[0].text)
        self.assertEqual(parsed.get("status"), "error")
        self.assertIn("Invalid holiday parameters", parsed.get("message", ""))

    async def test_invalid_event_date_format_rejected(self):
        """Date not matching YYYY-MM-DD pattern returns structured error."""
        result = await self.server.call_tool("get_event_details", {"date": "15-01-2026"})
        parsed = json.loads(result.content[0].text)
        self.assertEqual(parsed.get("status"), "error")
        self.assertIn("Invalid event parameters", parsed.get("message", ""))

    async def test_invalid_crowd_risk_date_rejected(self):
        """Invalid crowd risk date pattern returns structured error."""
        result = await self.server.call_tool("calculate_crowd_risk", {"date": "invalid-date"})
        parsed = json.loads(result.content[0].text)
        self.assertEqual(parsed.get("status"), "error")
        self.assertIn("Invalid crowd risk parameters", parsed.get("message", ""))

    async def test_external_calendarific_exception_handled_safely(self):
        """External service crash returns safe error without leaking credentials or stack traces."""
        with patch("app.services.crowd.tools.CalendarificService.get_holidays", new_callable=AsyncMock) as mock_get:
            mock_get.side_effect = RuntimeError("External API 500 error with secret-token-xyz")
            result = await self.server.call_tool("get_tamil_nadu_holidays", {"year": 2026, "month": 1})

            parsed = json.loads(result.content[0].text)
            self.assertEqual(parsed.get("status"), "error")
            self.assertNotIn("secret-token-xyz", parsed.get("message", ""))
            self.assertIn("fallback active", parsed.get("message", ""))


class TestMCPRouterIntegrationAndParity(unittest.IsolatedAsyncioTestCase):
    """Tests integration between LangChain CrowdAdvisorRouter and MCP server."""

    async def asyncSetUp(self):
        self.server = create_mcp_server()
        self.router = CrowdAdvisorRouter.from_mcp_server(self.server)

    async def test_router_dispatches_via_mcp_client(self):
        """Router successfully executes query by dispatching to the MCP server."""
        result = await self.router.route_and_execute(
            "Which direct bus connects Sholinganallur to T. Nagar?"
        )
        self.assertTrue(result.success)
        self.assertEqual(result.route, CrowdAdvisorRoute.TRANSIT_QUERY)
        self.assertEqual(result.target_tool, "get_relevant_transit_information")
        self.assertEqual(result.tool_output.get("status"), "success")
        self.assertIn("19B", result.tool_output.get("direct_routes", []))

    async def test_deterministic_risk_parity_through_mcp(self):
        """Risk calculation through MCP matches deterministic CrowdRiskEngine calculation exactly."""
        engine = CrowdRiskEngine()
        event_service = EventIntelligenceService()
        date_str = "2026-01-15"
        origin = "Sholinganallur"
        dest = "T. Nagar"

        # 1. Direct engine assessment
        events = await event_service.get_events(date_str=date_str)
        direct_assessment = engine.calculate_risk(
            date_str=date_str,
            events=events,
            origin=origin,
            destination=dest,
        )

        # 2. Assessment through MCP server
        mcp_res = await self.server.call_tool(
            "calculate_crowd_risk",
            {"date": date_str, "origin": origin, "destination": dest},
        )
        parsed = json.loads(mcp_res.content[0].text)
        tool_assessment = parsed.get("assessment", {})

        tool_cat = tool_assessment.get("risk_category")
        expected_cat = direct_assessment.risk_category.value if hasattr(direct_assessment.risk_category, "value") else direct_assessment.risk_category
        tool_cat_val = tool_cat.value if hasattr(tool_cat, "value") else str(tool_cat)

        self.assertEqual(tool_cat_val, expected_cat)
        self.assertAlmostEqual(tool_assessment.get("risk_score"), direct_assessment.risk_score, places=2)

    async def test_mcp_tool_adapter_direct_invocation(self):
        """MCPToolAdapter directly wraps tool calls into LangChain ainvoke()."""
        adapter = MCPToolAdapter(server=self.server, tool_name="get_relevant_transit_information")
        output = await adapter.ainvoke({"origin": "Sholinganallur", "destination": "T. Nagar"})
        self.assertEqual(output.get("status"), "success")
        self.assertIn("direct_routes", output)


class TestMCPTransportCompatibility(unittest.TestCase):
    """Tests transport generation for local and Render deployments."""

    def test_mcp_streamable_http_raw_app_returns_starlette(self):
        """get_mcp_raw_app returns a Starlette ASGI app suitable for FastAPI mounting."""
        from app.mcp.server import get_mcp_raw_app
        app = get_mcp_raw_app()
        self.assertIsInstance(app, Starlette)

    def test_mcp_protected_app_wraps_with_bearer_middleware(self):
        """get_mcp_app returns an authenticated ASGI app wrapped with MCPBearerAuthMiddleware."""
        from app.mcp.server import MCPBearerAuthMiddleware
        app = get_mcp_app()
        self.assertIsInstance(app, MCPBearerAuthMiddleware)


class TestMCPAuthenticationAndHTTPTransport(unittest.IsolatedAsyncioTestCase):
    """
    Comprehensive tests for RouteWise dedicated MCP Bearer token authentication:
    - Missing Authorization header (401)
    - Malformed Bearer token (401)
    - Invalid token via constant-time rejection (401)
    - Unconfigured token on server (401)
    - Valid token initialization (200)
    - Tool discovery with authentication (200)
    - Tool execution with authentication (200)
    - Subsequent requests without authentication rejected (401)
    - Internal in-process MCP connection requires zero external tokens
    """

    TEST_TOKEN = "rtw_mcp_test_secret_token_abcdef123456"

    def setUp(self):
        from fastapi import FastAPI
        from app.mcp.server import create_mcp_server, get_mcp_app, get_mcp_raw_app

        self.server = create_mcp_server()
        self.raw_app = get_mcp_raw_app(server=self.server)
        self.protected_app = get_mcp_app(raw_app=self.raw_app, token=self.TEST_TOKEN)

        from contextlib import asynccontextmanager
        @asynccontextmanager
        async def lifespan(app: FastAPI):
            async with self.raw_app.router.lifespan_context(self.raw_app):
                yield

        self.app = FastAPI(lifespan=lifespan)
        self.app.mount("/mcp", self.protected_app)

    def test_missing_authorization_header_rejected_401(self):
        """Requests without Authorization header are rejected with HTTP 401."""
        from starlette.testclient import TestClient

        with TestClient(self.app) as client:
            payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "test-client", "version": "1.0"},
                },
            }
            res = client.post("/mcp/", json=payload)
            self.assertEqual(res.status_code, 401)
            self.assertIn("WWW-Authenticate", res.headers)
            self.assertIn("Missing Authorization header", res.json().get("detail", ""))

    def test_malformed_bearer_token_rejected_401(self):
        """Malformed authorization headers (e.g. non-Bearer or empty token) return 401."""
        from starlette.testclient import TestClient

        with TestClient(self.app) as client:
            payload = {"jsonrpc": "2.0", "id": 1, "method": "initialize"}

            # Non-bearer scheme
            res1 = client.post(
                "/mcp/",
                json=payload,
                headers={"Authorization": f"Basic {self.TEST_TOKEN}"},
            )
            self.assertEqual(res1.status_code, 401)
            self.assertIn("Malformed Bearer token", res1.json().get("detail", ""))

            # Bearer without token
            res2 = client.post(
                "/mcp/",
                json=payload,
                headers={"Authorization": "Bearer "},
            )
            self.assertEqual(res2.status_code, 401)
            self.assertIn("Malformed Bearer token", res2.json().get("detail", ""))

    def test_invalid_token_rejected_401(self):
        """Incorrect token is rejected with HTTP 401 without exposing internal details."""
        from starlette.testclient import TestClient

        with TestClient(self.app) as client:
            payload = {"jsonrpc": "2.0", "id": 1, "method": "initialize"}
            res = client.post(
                "/mcp/",
                json=payload,
                headers={"Authorization": "Bearer incorrect-token-value-99999"},
            )
            self.assertEqual(res.status_code, 401)
            self.assertIn("Invalid or unauthorized MCP access token", res.json().get("detail", ""))

    def test_unconfigured_server_token_rejected_401(self):
        """When server has no token configured, all external requests are rejected with 401."""
        from fastapi import FastAPI
        from starlette.testclient import TestClient
        from app.mcp.server import get_mcp_app, get_mcp_raw_app

        unconfigured_protected_app = get_mcp_app(server=self.server, token="")
        app_unconf = FastAPI()
        app_unconf.mount("/mcp", unconfigured_protected_app)

        with TestClient(app_unconf) as client:
            res = client.post(
                "/mcp/",
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                headers={"Authorization": f"Bearer {self.TEST_TOKEN}"},
            )
            self.assertEqual(res.status_code, 401)

    def test_valid_token_initialize_tool_discovery_and_execution_success(self):
        """Valid Bearer token allows initialize, tool discovery, and tool execution."""
        from starlette.testclient import TestClient

        with TestClient(self.app) as client:
            auth_headers = {"Authorization": f"Bearer {self.TEST_TOKEN}"}

            # 1. MCP initialize request
            init_payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "official-test-client", "version": "1.0"},
                },
            }
            res_init = client.post("/mcp/", json=init_payload, headers=auth_headers)
            self.assertEqual(res_init.status_code, 200)
            session_id = res_init.headers.get("mcp-session-id")
            self.assertIsNotNone(session_id, "MCP Streamable HTTP transport must return session ID")

            # 2. Tool discovery (tools/list) with auth
            session_headers = {
                "Authorization": f"Bearer {self.TEST_TOKEN}",
                "mcp-session-id": session_id,
            }
            list_payload = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
            res_list = client.post("/mcp/", json=list_payload, headers=session_headers)
            self.assertEqual(res_list.status_code, 200)

            # Check that all 4 tools are discovered
            self.assertIn("get_tamil_nadu_holidays", res_list.text)
            self.assertIn("get_event_details", res_list.text)
            self.assertIn("calculate_crowd_risk", res_list.text)
            self.assertIn("get_relevant_transit_information", res_list.text)

            # 3. Tool execution (tools/call) with auth
            call_payload = {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "calculate_crowd_risk",
                    "arguments": {
                        "date": "2026-11-15",
                        "origin": "Sholinganallur",
                        "destination": "T. Nagar",
                    },
                },
            }
            res_call = client.post("/mcp/", json=call_payload, headers=session_headers)
            self.assertEqual(res_call.status_code, 200)
            self.assertIn("assessment", res_call.text)
            self.assertIn("risk_score", res_call.text)

    def test_subsequent_request_without_auth_rejected_401(self):
        """Even with an established session ID, requests without Bearer token are rejected."""
        from starlette.testclient import TestClient

        with TestClient(self.app) as client:
            # Initialize with auth
            init_payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "test-client", "version": "1.0"},
                },
            }
            res_init = client.post(
                "/mcp/",
                json=init_payload,
                headers={"Authorization": f"Bearer {self.TEST_TOKEN}"},
            )
            self.assertEqual(res_init.status_code, 200)
            session_id = res_init.headers.get("mcp-session-id")

            # Subsequent request WITH session ID but WITHOUT Authorization header -> Rejected with 401
            res_subsequent = client.post(
                "/mcp/",
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                headers={"mcp-session-id": session_id},
            )
            self.assertEqual(res_subsequent.status_code, 401)
            self.assertIn("Missing Authorization header", res_subsequent.json().get("detail", ""))

    async def test_internal_in_process_mcp_requires_no_external_token(self):
        """The internal in-process MCP adapter operates directly without external client tokens."""
        from app.mcp.adapter import MCPToolAdapter

        adapter = MCPToolAdapter(server=self.server, tool_name="calculate_crowd_risk")
        # Direct invocation via python object requires no HTTP token
        res = await adapter.ainvoke({"date": "2026-11-15", "origin": "Sholinganallur", "destination": "T. Nagar"})
        self.assertEqual(res.get("status"), "success")
        self.assertIsNotNone(res.get("assessment"))
