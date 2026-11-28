"""
Module: tests.test_mcp_gemini_schema_compat
Purpose: Validation tests ensuring MCP tool schemas are 100% compatible with
         Google Gemini 3.1 Flash Lite function calling and OpenAPI requirements.
         Verifies elimination of nullable anyOf / type unions, preservation of
         required parameters, safe defaults, and proper runtime parameter normalization.
"""

import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

from app.mcp.server import (
    _normalize_optional_month,
    _normalize_optional_str,
    create_mcp_server,
)
from app.services.crowd.calendarific_service import HolidayItem


class TestMCPGeminiSchemaCompatibility(unittest.IsolatedAsyncioTestCase):
    """Verifies schema definitions produced by MCP SDK for Gemini compatibility."""

    async def asyncSetUp(self):
        self.server_discord = create_mcp_server(include_github_tools=False)
        self.server_full = create_mcp_server(include_github_tools=True)

    async def test_tool_counts_and_isolation(self):
        """Verify tool counts for both server configurations."""
        tools_discord = await self.server_discord.list_tools()
        tools_full = await self.server_full.list_tools()

        self.assertEqual(len(tools_discord), 4, "Discord MCP server must have exactly 4 tools")
        self.assertEqual(len(tools_full), 11, "Standard MCP server must have exactly 11 tools")

        expected_routewise_names = {
            "get_tamil_nadu_holidays",
            "get_event_details",
            "calculate_crowd_risk",
            "get_relevant_transit_information",
        }
        discord_names = {t.name for t in tools_discord}
        self.assertEqual(discord_names, expected_routewise_names)

        full_names = {t.name for t in tools_full}
        self.assertTrue(expected_routewise_names.issubset(full_names))
        github_names = full_names - expected_routewise_names
        self.assertEqual(len(github_names), 7, "Standard MCP server must include exactly 7 GitHub tools")

    async def test_tool_names_and_descriptions_unchanged(self):
        """Tool names and descriptions must match original specifications."""
        tools = await self.server_discord.list_tools()
        tool_map = {t.name: t for t in tools}

        self.assertEqual(
            tool_map["get_tamil_nadu_holidays"].description,
            "Retrieve official national and state holidays and observances for Tamil Nadu, India. "
            "Returns holiday names, dates, and classifications.",
        )
        self.assertEqual(
            tool_map["get_event_details"].description,
            "Retrieve festival, sporting, shopping, and corridor crowd events occurring on a given date in Chennai.",
        )
        self.assertEqual(
            tool_map["calculate_crowd_risk"].description,
            "Deterministically calculate crowd risk for a specified date and transit corridor in Chennai. "
            "Returns risk category, score, factors, and precautions.",
        )
        self.assertEqual(
            tool_map["get_relevant_transit_information"].description,
            "Look up structured public transit services connecting key hubs in Chennai (e.g. Sholinganallur to T. Nagar). "
            "Uses RouteWise verified transit database.",
        )

    async def test_no_nullable_anyof_or_null_types(self):
        """
        Verify that no RouteWise tool input schemas contain `anyOf` with null
        or `type: ["...", "null"]`, which causes Gemini HTTP 400.
        """
        tools = await self.server_discord.list_tools()
        for t in tools:
            schema = t.input_schema if hasattr(t, "input_schema") else t.inputSchema
            props = schema.get("properties", {})
            for prop_name, prop_spec in props.items():
                self.assertNotIn(
                    "anyOf",
                    prop_spec,
                    f"Tool '{t.name}' property '{prop_name}' has 'anyOf' schema incompatible with Gemini: {prop_spec}",
                )
                prop_type = prop_spec.get("type")
                if isinstance(prop_type, list):
                    self.assertNotIn(
                        "null",
                        prop_type,
                        f"Tool '{t.name}' property '{prop_name}' has nullable list type: {prop_type}",
                    )
                self.assertNotEqual(
                    prop_type,
                    "null",
                    f"Tool '{t.name}' property '{prop_name}' has null type: {prop_spec}",
                )

    async def test_required_parameters_preserved(self):
        """Required parameters (year, date) must remain required."""
        tools = await self.server_discord.list_tools()
        tool_map = {t.name: t for t in tools}

        holiday_schema = tool_map["get_tamil_nadu_holidays"].input_schema
        self.assertEqual(holiday_schema.get("required"), ["year"])

        event_schema = tool_map["get_event_details"].input_schema
        self.assertEqual(event_schema.get("required"), ["date"])

        risk_schema = tool_map["calculate_crowd_risk"].input_schema
        self.assertEqual(risk_schema.get("required"), ["date"])

        transit_schema = tool_map["get_relevant_transit_information"].input_schema
        self.assertNotIn("required", transit_schema)

    async def test_safe_defaults_present(self):
        """Optional parameters must specify safe defaults (0 or '')."""
        tools = await self.server_discord.list_tools()
        tool_map = {t.name: t for t in tools}

        # Holiday tool: month
        holiday_props = tool_map["get_tamil_nadu_holidays"].input_schema["properties"]
        self.assertEqual(holiday_props["month"]["default"], 0)
        self.assertEqual(holiday_props["month"]["type"], "integer")

        # Event tool: location
        event_props = tool_map["get_event_details"].input_schema["properties"]
        self.assertEqual(event_props["location"]["default"], "")
        self.assertEqual(event_props["location"]["type"], "string")

        # Crowd risk tool: origin, destination, corridor
        risk_props = tool_map["calculate_crowd_risk"].input_schema["properties"]
        self.assertEqual(risk_props["origin"]["default"], "")
        self.assertEqual(risk_props["origin"]["type"], "string")
        self.assertEqual(risk_props["destination"]["default"], "")
        self.assertEqual(risk_props["destination"]["type"], "string")
        self.assertEqual(risk_props["corridor"]["default"], "")
        self.assertEqual(risk_props["corridor"]["type"], "string")

        # Transit tool: origin, destination
        transit_props = tool_map["get_relevant_transit_information"].input_schema["properties"]
        self.assertEqual(transit_props["origin"]["default"], "")
        self.assertEqual(transit_props["origin"]["type"], "string")
        self.assertEqual(transit_props["destination"]["default"], "")
        self.assertEqual(transit_props["destination"]["type"], "string")


class TestParameterNormalization(unittest.TestCase):
    """Direct unit tests for parameter normalization helpers."""

    def test_normalize_month(self):
        # Missing or default 0 becomes None
        self.assertIsNone(_normalize_optional_month(0))
        self.assertIsNone(_normalize_optional_month(None))

        # Supplied valid month is preserved
        self.assertEqual(_normalize_optional_month(1), 1)
        self.assertEqual(_normalize_optional_month(11), 11)
        self.assertEqual(_normalize_optional_month(12), 12)

    def test_normalize_str(self):
        # Empty and whitespace become None
        self.assertIsNone(_normalize_optional_str(""))
        self.assertIsNone(_normalize_optional_str("   "))
        self.assertIsNone(_normalize_optional_str("\t\n"))
        self.assertIsNone(_normalize_optional_str(None))

        # Valid values preserved and whitespace trimmed
        self.assertEqual(_normalize_optional_str("Sholinganallur"), "Sholinganallur")
        self.assertEqual(_normalize_optional_str("  T. Nagar  "), "T. Nagar")
        self.assertEqual(_normalize_optional_str("OMR"), "OMR")


class TestToolExecutionWithNormalizedDefaults(unittest.IsolatedAsyncioTestCase):
    """End-to-end execution of MCP tools verifying defaults normalize properly at runtime."""

    async def asyncSetUp(self):
        self.server = create_mcp_server(include_github_tools=False)

    async def test_holiday_missing_month_becomes_none(self):
        """Calling holiday tool without month (defaults to 0) retrieves full year without validation error."""
        mock_holiday = HolidayItem(name="Pongal", date="2026-01-15", country="IN", type=["Local holiday"])
        with patch("app.services.crowd.tools.CalendarificService.get_holidays", new_callable=AsyncMock) as mock_cal:
            mock_cal.return_value = ([mock_holiday], True)
            # Call with year only (month defaults to 0)
            res = await self.server.call_tool("get_tamil_nadu_holidays", {"year": 2026})
            self.assertFalse(res.is_error)
            data = json.loads(res.content[0].text)
            self.assertEqual(data["status"], "success")
            self.assertIsNone(data["month"])

    async def test_holiday_supplied_month_preserved(self):
        """Calling holiday tool with month 11 preserves month filter."""
        mock_holiday = HolidayItem(name="Deepavali", date="2026-11-08", country="IN", type=["National holiday"])
        with patch("app.services.crowd.tools.CalendarificService.get_holidays", new_callable=AsyncMock) as mock_cal:
            mock_cal.return_value = ([mock_holiday], True)
            res = await self.server.call_tool("get_tamil_nadu_holidays", {"year": 2026, "month": 11})
            self.assertFalse(res.is_error)
            data = json.loads(res.content[0].text)
            self.assertEqual(data["status"], "success")
            self.assertEqual(data["month"], 11)

    async def test_event_empty_location_becomes_none(self):
        """Calling event tool with empty location normalizes to None."""
        with patch("app.services.crowd.event_intelligence_service.EventIntelligenceService.get_events", new_callable=AsyncMock) as mock_evt:
            mock_evt.return_value = []
            res = await self.server.call_tool("get_event_details", {"date": "2026-11-27", "location": "   "})
            self.assertFalse(res.is_error)
            data = json.loads(res.content[0].text)
            self.assertEqual(data["status"], "success")
            self.assertIsNone(data["location_filter"])

    async def test_crowd_risk_empty_strings_become_none(self):
        """Calling crowd risk with empty string parameters normalizes to None and succeeds."""
        res = await self.server.call_tool(
            "calculate_crowd_risk",
            {"date": "2026-11-27", "origin": "", "destination": "  ", "corridor": ""},
        )
        self.assertFalse(res.is_error)
        data = json.loads(res.content[0].text)
        self.assertEqual(data["status"], "success")
        self.assertIn("assessment", data)

    async def test_transit_empty_and_valid_stops(self):
        """Calling transit info with empty stops vs valid stops."""
        # Empty origin and destination normalize to None
        res_empty = await self.server.call_tool(
            "get_relevant_transit_information",
            {"origin": "", "destination": ""},
        )
        self.assertFalse(res_empty.is_error)
        data_empty = json.loads(res_empty.content[0].text)
        self.assertEqual(data_empty["status"], "success")

        # Valid origin and destination remain intact
        res_valid = await self.server.call_tool(
            "get_relevant_transit_information",
            {"origin": "Sholinganallur", "destination": "T. Nagar"},
        )
        self.assertFalse(res_valid.is_error)
        data_valid = json.loads(res_valid.content[0].text)
        self.assertEqual(data_valid["status"], "success")
        self.assertEqual(data_valid["corridor"], "Sholinganallur -> T. Nagar Direct Corridor")
        self.assertIn("19B", data_valid["direct_routes"])


if __name__ == "__main__":
    unittest.main()
