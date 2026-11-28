"""
Module: tests/test_nvidia_mcp_integration.py
Purpose: Test suite for Phase 3: NVIDIA as default Crowd Advisor LLM with MCP tool-calling.
         Covers:
         - NVIDIA primary provider selection for Crowd Advisor
         - Fallback order preservation: NVIDIA -> Groq -> Gemini
         - General AI Chat provider configuration isolation (Gemini)
         - Native tool-calling between NVIDIA provider and MCP Server
         - Multi-LLM provider fallback on NVIDIA transient or auth errors
         - Authoritative deterministic crowd-risk calculation preservation
         - Internal MCP containment (no unauthenticated public HTTP endpoint mounted)
"""

from __future__ import annotations

import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.core.config import settings
from app.mcp.server import create_mcp_server
from app.schemas.crowd import CrowdAnalyzeRequest, RiskAssessment, RiskCategory
from app.services.chat_service import ChatService
from app.services.crowd.orchestrator import CrowdAdvisorOrchestrator
from app.services.crowd.providers.base import BaseLLMProvider
from app.services.crowd.providers.factory import MultiLLMOrchestrator
from app.services.crowd.providers.gemini_provider import GeminiProvider
from app.services.crowd.providers.groq_provider import GroqProvider
from app.services.crowd.providers.nvidia_provider import NvidiaProvider


class TestNvidiaCrowdAdvisorSelection(unittest.TestCase):
    """Verifies that NVIDIA is configured as the primary LLM exclusively for Crowd Advisor."""

    def test_crowd_advisor_primary_is_nvidia(self):
        """CrowdAdvisorOrchestrator selects NVIDIA as its primary provider."""
        orchestrator = CrowdAdvisorOrchestrator()
        self.assertEqual(orchestrator.llm_orchestrator.primary_name, "nvidia")

    def test_crowd_advisor_fallback_chain_order(self):
        """Fallback order for Crowd Advisor is NVIDIA -> Groq -> Gemini."""
        orchestrator = CrowdAdvisorOrchestrator()
        chain = orchestrator.llm_orchestrator.get_provider_chain()
        chain_names = [p.provider_name for p in chain]
        self.assertEqual(chain_names, ["nvidia", "groq", "gemini"])

    def test_general_chat_provider_isolation(self):
        """General AI Chat remains configured on Gemini and is unaffected by Crowd Advisor."""
        chat_service = ChatService()
        self.assertIn("gemini", chat_service.model_name.lower())
        self.assertEqual(settings.PRIMARY_LLM_PROVIDER, "gemini")


class TestNvidiaMCPToolCalling(unittest.IsolatedAsyncioTestCase):
    """Tests native tool calling between NvidiaProvider and the internal MCP server."""

    def setUp(self):
        self.provider = NvidiaProvider(api_key="nvapi-test-synthetic-key-12345")
        self.mcp_server = create_mcp_server()

    async def test_nvidia_executes_mcp_tool_when_model_requests_it(self):
        """When NVIDIA returns tool_calls, provider invokes tool via MCP and returns final answer."""
        mock_tool_call_response = {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call-test-1",
                                "type": "function",
                                "function": {
                                    "name": "get_event_details",
                                    "arguments": json.dumps({"date": "2026-01-15", "location": "Chennai"}),
                                },
                            }
                        ],
                    }
                }
            ]
        }

        mock_final_response = {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "On January 15, 2026, Chennai celebrates the Pongal festival with heavy gatherings.",
                    }
                }
            ]
        }

        mock_mcp_tool_result = {
            "status": "success",
            "date": "2026-01-15",
            "events": [{"event_name": "Pongal", "event_category": "festival"}],
        }

        with patch("httpx.AsyncClient.post") as mock_post:
            resp1 = MagicMock()
            resp1.status_code = 200
            resp1.json.return_value = mock_tool_call_response

            resp2 = MagicMock()
            resp2.status_code = 200
            resp2.json.return_value = mock_final_response

            mock_post.side_effect = [resp1, resp2]

            mock_tool_executor = AsyncMock(return_value=mock_mcp_tool_result)

            tools = [
                {
                    "name": "get_event_details",
                    "description": "Get events for date",
                    "parameters": {"type": "object", "properties": {"date": {"type": "string"}}},
                }
            ]

            advisory = await self.provider.generate(
                prompt="What events are happening in Chennai?",
                tools=tools,
                tool_executor=mock_tool_executor,
            )

            mock_tool_executor.assert_called_once_with(
                "get_event_details",
                {"date": "2026-01-15", "location": "Chennai"},
            )
            self.assertEqual(mock_post.call_count, 2)
            self.assertIn("Pongal festival", advisory)

    async def test_nvidia_single_turn_without_tool_calls(self):
        """When NVIDIA generates text directly without invoking tools, single turn completes."""
        mock_response = {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "Normal traffic expected along the OMR corridor today.",
                    }
                }
            ]
        }
        with patch("httpx.AsyncClient.post") as mock_post:
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = mock_response
            mock_post.return_value = resp

            advisory = await self.provider.generate(prompt="Status of OMR?")
            self.assertIn("Normal traffic", advisory)
            self.assertEqual(mock_post.call_count, 1)


class TestNvidiaFallbackResilience(unittest.IsolatedAsyncioTestCase):
    """Tests provider fallback when NVIDIA encounters errors."""

    async def test_nvidia_failure_falls_back_to_groq_then_gemini(self):
        """When NVIDIA fails, fallback chain advances to Groq, then Gemini."""
        mock_nvidia = MagicMock(spec=BaseLLMProvider)
        mock_nvidia.provider_name = "nvidia"
        mock_nvidia.is_configured = True
        mock_nvidia.generate = AsyncMock(side_effect=RuntimeError("NVIDIA NIM quota exhausted (HTTP 429)"))

        mock_groq = MagicMock(spec=BaseLLMProvider)
        mock_groq.provider_name = "groq"
        mock_groq.is_configured = True
        mock_groq.generate = AsyncMock(return_value="Advisory generated by Groq fallback.")

        mock_gemini = MagicMock(spec=BaseLLMProvider)
        mock_gemini.provider_name = "gemini"
        mock_gemini.is_configured = True

        orchestrator = MultiLLMOrchestrator(
            primary_provider="nvidia",
            fallback_providers=["groq", "gemini"],
            max_retries_per_provider=1,
            providers={"nvidia": mock_nvidia, "groq": mock_groq, "gemini": mock_gemini},
        )

        text, used_provider = await orchestrator.generate_with_fallback(prompt="Test prompt")
        self.assertEqual(used_provider, "groq")
        self.assertEqual(text, "Advisory generated by Groq fallback.")

    async def test_nvidia_and_groq_failure_falls_back_to_gemini(self):
        """When both NVIDIA and Groq fail, Gemini generates the response."""
        mock_nvidia = MagicMock(spec=BaseLLMProvider)
        mock_nvidia.provider_name = "nvidia"
        mock_nvidia.is_configured = True
        mock_nvidia.generate = AsyncMock(side_effect=RuntimeError("NVIDIA 503 Service Unavailable"))

        mock_groq = MagicMock(spec=BaseLLMProvider)
        mock_groq.provider_name = "groq"
        mock_groq.is_configured = True
        mock_groq.generate = AsyncMock(side_effect=RuntimeError("Groq 500 Internal Error"))

        mock_gemini = MagicMock(spec=BaseLLMProvider)
        mock_gemini.provider_name = "gemini"
        mock_gemini.is_configured = True
        mock_gemini.generate = AsyncMock(return_value="Advisory generated by Gemini second fallback.")

        orchestrator = MultiLLMOrchestrator(
            primary_provider="nvidia",
            fallback_providers=["groq", "gemini"],
            max_retries_per_provider=1,
            providers={"nvidia": mock_nvidia, "groq": mock_groq, "gemini": mock_gemini},
        )

        text, used_provider = await orchestrator.generate_with_fallback(prompt="Test prompt")
        self.assertEqual(used_provider, "gemini")
        self.assertEqual(text, "Advisory generated by Gemini second fallback.")


class TestDeterministicCrowdRiskIntegrity(unittest.IsolatedAsyncioTestCase):
    """Ensures deterministic crowd-risk scores are strictly authoritative."""

    async def test_numeric_risk_scores_unaffected_by_llm_generation(self):
        """Risk score and category in CrowdAnalyzeResponse match deterministic engine."""
        from app.schemas.crowd import ConfidenceLevel
        orchestrator = CrowdAdvisorOrchestrator()

        mock_assessment = RiskAssessment(
            risk_category=RiskCategory.HIGH,
            risk_score=0.78,
            confidence_level=ConfidenceLevel.HIGH,
            explanation="Calculated high risk due to evening rush and major events.",
            contributing_factors=["Heavy corridor volume", "Evening rush"],
            suggested_travel_precautions=["Shift departure by 45 minutes"],
            relevant_events=[],
            data_freshness="verified_gtfs_and_calendarific",
            disclaimer="Estimated crowd-risk indicators based on timetable and event data.",
        )
        orchestrator.risk_engine.calculate_risk = MagicMock(return_value=mock_assessment)
        orchestrator.llm_orchestrator.generate_with_fallback = AsyncMock(
            return_value=("High crowd advisory generated by NVIDIA.", "nvidia")
        )

        request = CrowdAnalyzeRequest(
            date="2026-01-15",
            origin="Sholinganallur",
            destination="T. Nagar",
            corridor="OMR",
        )
        response = await orchestrator.analyze(request)

        self.assertEqual(response.risk_assessment.risk_category, RiskCategory.HIGH)
        self.assertEqual(response.risk_assessment.risk_score, 0.78)
        self.assertEqual(response.llm_provider_used, "nvidia")
        self.assertIn("High crowd advisory", response.ai_advisory)


class TestInternalMCPContainment(unittest.TestCase):
    """Ensures MCP server remains protected and never exposed as an unauthenticated route."""

    def test_mcp_not_unauthenticated_on_main_app(self):
        """FastAPI application does not expose an unauthenticated /mcp route."""
        from app.main import app
        from starlette.testclient import TestClient

        with TestClient(app) as client:
            res = client.post("/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            self.assertEqual(res.status_code, 401)

        route_paths = [getattr(r, "path", "") for r in app.routes]
        self.assertNotIn("/sse", route_paths)
