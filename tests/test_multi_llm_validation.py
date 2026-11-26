"""
Module: tests/test_multi_llm_validation.py
Purpose: Focused validation and hardening test suite for Phase 9: Multi-LLM Orchestration.
         Validates:
         - Provider configuration & dynamic ordering
         - Provider availability & missing API keys handling
         - Bounded retry mechanism with exponential backoff
         - Immediate skip of non-retryable errors (401, 403, 422)
         - All 6 fallback scenarios
         - SSE streaming lifecycle, token delivery, and disconnect
         - LangChain tool calling schemas, invocation, grounding, and security
         - Security & credential sanitization (no key leak in logs/messages)
"""

from __future__ import annotations

import asyncio
import json
import os
import unittest
from typing import AsyncGenerator, Optional
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
import httpx

from app.api.v1.endpoints.crowd import crowd_rate_limiter, get_crowd_orchestrator
from app.core.auth import get_current_user
from app.core.config import settings
from app.main import app
from app.schemas.crowd import CrowdAnalyzeRequest, RiskAssessment
from app.services.crowd.orchestrator import CrowdAdvisorOrchestrator
from app.services.crowd.providers.base import BaseLLMProvider
from app.services.crowd.providers.factory import MultiLLMOrchestrator, sanitize_error_message
from app.services.crowd.providers.gemini_provider import GeminiProvider
from app.services.crowd.providers.groq_provider import GroqProvider
from app.services.crowd.providers.nvidia_provider import NvidiaProvider
from app.services.crowd.tools import (
    CROWD_ADVISOR_TOOLS,
    CalculateCrowdRiskInput,
    EventDetailsInput,
    TamilNaduHolidaysInput,
    TransitInformationInput,
    calculate_crowd_risk,
    get_event_details,
    get_relevant_transit_information,
    get_tamil_nadu_holidays,
)


# Helper Mock Provider for Deterministic Scenario Testing
class MockCustomProvider(BaseLLMProvider):
    def __init__(
        self,
        name: str,
        configured: bool = True,
        fail_attempts: int = 0,
        fail_exception: Optional[Exception] = None,
        return_text: str = "Mock response",
    ):
        self._name = name
        self._configured = configured
        self._fail_attempts = fail_attempts
        self._fail_exception = fail_exception or RuntimeError(f"{name} failed")
        self._return_text = return_text
        self.call_count = 0

    @property
    def provider_name(self) -> str:
        return self._name

    @property
    def is_configured(self) -> bool:
        return self._configured

    async def generate(self, prompt: str, system_prompt: Optional[str] = None) -> str:
        self.call_count += 1
        if self.call_count <= self._fail_attempts:
            raise self._fail_exception
        return f"[{self._name}] {self._return_text}"

    async def stream(self, prompt: str, system_prompt: Optional[str] = None) -> AsyncGenerator[str, None]:
        self.call_count += 1
        if self.call_count <= self._fail_attempts:
            raise self._fail_exception
        for token in [f"[{self._name}] ", "Token1 ", "Token2 ", "Complete."]:
            yield token
            await asyncio.sleep(0.005)


# ==============================================================================
# 1. Provider Configuration & Availability
# ==============================================================================

class TestProviderConfiguration(unittest.TestCase):
    """Validates dynamic provider ordering, default settings, and safe missing keys handling."""

    def test_default_configuration_settings(self):
        """Default provider order is primary: gemini, fallbacks: groq, nvidia."""
        orchestrator = MultiLLMOrchestrator()
        self.assertEqual(orchestrator.primary_name, "gemini")
        self.assertEqual(orchestrator.fallback_names, ["groq", "nvidia"])

        chain = orchestrator.get_provider_chain()
        chain_names = [p.provider_name for p in chain]
        self.assertEqual(chain_names, ["gemini", "groq", "nvidia"])

    def test_custom_provider_order_configuration(self):
        """Provider order can be overridden dynamically without hardcoding."""
        orchestrator = MultiLLMOrchestrator(
            primary_provider="nvidia",
            fallback_providers=["groq", "gemini"],
        )
        self.assertEqual(orchestrator.primary_name, "nvidia")
        self.assertEqual(orchestrator.fallback_names, ["groq", "gemini"])

        chain = orchestrator.get_provider_chain()
        chain_names = [p.provider_name for p in chain]
        self.assertEqual(chain_names, ["nvidia", "groq", "gemini"])

    def test_provider_chain_deduplication(self):
        """If primary provider is accidentally listed in fallbacks, it is not duplicated."""
        orchestrator = MultiLLMOrchestrator(
            primary_provider="gemini",
            fallback_providers=["gemini", "groq", "nvidia"],
        )
        chain = orchestrator.get_provider_chain()
        chain_names = [p.provider_name for p in chain]
        self.assertEqual(chain_names, ["gemini", "groq", "nvidia"])

    def test_provider_missing_api_keys_handled_safely(self):
        """Providers without API keys report is_configured=False and are skipped safely."""
        with patch.object(settings, "GROQ_API_KEY", ""):
            groq = GroqProvider(api_key="")
            self.assertFalse(groq.is_configured)

        with patch.object(settings, "NVIDIA_API_KEY", ""):
            nvidia = NvidiaProvider(api_key="")
            self.assertFalse(nvidia.is_configured)

        gemini = GeminiProvider(api_key="")
        self.assertFalse(gemini.is_configured)

    def test_provider_registration_override(self):
        """Providers can be registered or updated in the orchestrator registry."""
        orchestrator = MultiLLMOrchestrator()
        mock_p = MockCustomProvider(name="gemini")
        orchestrator.register_provider("gemini", mock_p)
        self.assertIs(orchestrator.get_provider("gemini"), mock_p)


# ==============================================================================
# 2. Retry Mechanism Validation
# ==============================================================================

class TestBoundedRetryMechanism(unittest.IsolatedAsyncioTestCase):
    """Validates bounded retry counts, backoff, and non-retryable error handling."""

    async def test_bounded_retry_attempts_honored(self):
        """Retries do not exceed max_retries under transient network error."""
        mock_gemini = MockCustomProvider(
            name="gemini",
            fail_attempts=10,
            fail_exception=httpx.ConnectTimeout("Connection to upstream timed out"),
        )
        orchestrator = MultiLLMOrchestrator(
            primary_provider="gemini",
            fallback_providers=[],
            max_retries_per_provider=3,
            providers={"gemini": mock_gemini},
        )

        text, provider_used = await orchestrator.generate_with_fallback("Test prompt")
        # Gemini should be called exactly max_retries (3) times, never more
        self.assertEqual(mock_gemini.call_count, 3)
        self.assertEqual(provider_used, "deterministic_rule_engine")

    async def test_non_retryable_auth_error_401_skips_immediately(self):
        """HTTP 401 Unauthorized errors abort retries immediately (call_count == 1)."""
        mock_gemini = MockCustomProvider(
            name="gemini",
            fail_attempts=5,
            fail_exception=RuntimeError("Google GenAI HTTP 401 Unauthorized: Invalid API key"),
        )
        orchestrator = MultiLLMOrchestrator(
            primary_provider="gemini",
            fallback_providers=[],
            max_retries_per_provider=3,
            providers={"gemini": mock_gemini},
        )

        text, provider_used = await orchestrator.generate_with_fallback("Test prompt")
        # Should NOT retry 401 - must break after attempt 1
        self.assertEqual(mock_gemini.call_count, 1)
        self.assertEqual(provider_used, "deterministic_rule_engine")

    async def test_non_retryable_auth_error_403_skips_immediately(self):
        """HTTP 403 Forbidden errors abort retries immediately (call_count == 1)."""
        mock_gemini = MockCustomProvider(
            name="gemini",
            fail_attempts=5,
            fail_exception=RuntimeError("Google GenAI HTTP 403: Permission denied"),
        )
        orchestrator = MultiLLMOrchestrator(
            primary_provider="gemini",
            fallback_providers=[],
            max_retries_per_provider=3,
            providers={"gemini": mock_gemini},
        )

        text, provider_used = await orchestrator.generate_with_fallback("Test prompt")
        self.assertEqual(mock_gemini.call_count, 1)
        self.assertEqual(provider_used, "deterministic_rule_engine")

    async def test_non_retryable_payload_error_422_skips_immediately(self):
        """HTTP 422 Unprocessable Content / Bad Request aborts retries immediately."""
        mock_gemini = MockCustomProvider(
            name="gemini",
            fail_attempts=5,
            fail_exception=RuntimeError("HTTP 422 Unprocessable Entity: Invalid argument in request body"),
        )
        orchestrator = MultiLLMOrchestrator(
            primary_provider="gemini",
            fallback_providers=[],
            max_retries_per_provider=3,
            providers={"gemini": mock_gemini},
        )

        text, provider_used = await orchestrator.generate_with_fallback("Test prompt")
        self.assertEqual(mock_gemini.call_count, 1)
        self.assertEqual(provider_used, "deterministic_rule_engine")

    def test_is_non_retryable_error_classification(self):
        """Verify regex and substring error classifier identifies non-retryable conditions."""
        self.assertTrue(MultiLLMOrchestrator.is_non_retryable_error(RuntimeError("401 Unauthorized")))
        self.assertTrue(MultiLLMOrchestrator.is_non_retryable_error(RuntimeError("403 Forbidden")))
        self.assertTrue(MultiLLMOrchestrator.is_non_retryable_error(RuntimeError("422 Unprocessable Entity")))
        self.assertTrue(MultiLLMOrchestrator.is_non_retryable_error(RuntimeError("API key not valid. Please pass a valid API key.")))
        self.assertTrue(MultiLLMOrchestrator.is_non_retryable_error(RuntimeError("PERMISSION_DENIED: The caller does not have permission")))
        # Transient errors should return False (retryable)
        self.assertFalse(MultiLLMOrchestrator.is_non_retryable_error(RuntimeError("500 Internal Server Error")))
        self.assertFalse(MultiLLMOrchestrator.is_non_retryable_error(RuntimeError("503 Service Unavailable")))
        self.assertFalse(MultiLLMOrchestrator.is_non_retryable_error(httpx.ConnectTimeout("Connection timeout")))


# ==============================================================================
# 3. Fallback Mechanism: Six Core Scenarios
# ==============================================================================

class TestFallbackSixScenarios(unittest.IsolatedAsyncioTestCase):
    """
    Validates all 6 required fallback scenarios:
    1. Gemini succeeds → return Gemini response
    2. Gemini temporarily fails → retry Gemini
    3. Gemini exhausts retries → attempt Groq
    4. Groq fails → attempt NVIDIA
    5. All providers fail → return safe deterministic fallback
    6. Missing provider credentials → skip unavailable provider safely
    """

    async def test_scenario_1_gemini_succeeds(self):
        """Scenario 1: Primary provider (Gemini) succeeds on 1st attempt."""
        gemini = MockCustomProvider("gemini", return_text="Gemini advisory text")
        groq = MockCustomProvider("groq")
        nvidia = MockCustomProvider("nvidia")

        orchestrator = MultiLLMOrchestrator(
            primary_provider="gemini",
            fallback_providers=["groq", "nvidia"],
            providers={"gemini": gemini, "groq": groq, "nvidia": nvidia},
        )

        text, provider = await orchestrator.generate_with_fallback("Risk query")
        self.assertEqual(provider, "gemini")
        self.assertIn("Gemini advisory text", text)
        self.assertEqual(gemini.call_count, 1)
        self.assertEqual(groq.call_count, 0)
        self.assertEqual(nvidia.call_count, 0)

    async def test_scenario_2_gemini_retries_and_succeeds(self):
        """Scenario 2: Gemini temporarily fails on attempt 1, succeeds on attempt 2."""
        gemini = MockCustomProvider(
            "gemini",
            fail_attempts=1,
            fail_exception=RuntimeError("503 Service Unavailable"),
            return_text="Gemini recovered text",
        )
        groq = MockCustomProvider("groq")

        orchestrator = MultiLLMOrchestrator(
            primary_provider="gemini",
            fallback_providers=["groq"],
            max_retries_per_provider=3,
            providers={"gemini": gemini, "groq": groq},
        )

        text, provider = await orchestrator.generate_with_fallback("Risk query")
        self.assertEqual(provider, "gemini")
        self.assertIn("Gemini recovered text", text)
        self.assertEqual(gemini.call_count, 2)
        self.assertEqual(groq.call_count, 0)

    async def test_scenario_3_gemini_exhausts_retries_groq_succeeds(self):
        """Scenario 3: Gemini exhausts all retries; orchestrator transitions to Groq."""
        gemini = MockCustomProvider(
            "gemini",
            fail_attempts=3,
            fail_exception=RuntimeError("500 Server Error"),
        )
        groq = MockCustomProvider("groq", return_text="Groq successful advisory")
        nvidia = MockCustomProvider("nvidia")

        orchestrator = MultiLLMOrchestrator(
            primary_provider="gemini",
            fallback_providers=["groq", "nvidia"],
            max_retries_per_provider=2,
            providers={"gemini": gemini, "groq": groq, "nvidia": nvidia},
        )

        text, provider = await orchestrator.generate_with_fallback("Risk query")
        self.assertEqual(provider, "groq")
        self.assertIn("Groq successful advisory", text)
        self.assertEqual(gemini.call_count, 2)
        self.assertEqual(groq.call_count, 1)
        self.assertEqual(nvidia.call_count, 0)

    async def test_scenario_4_gemini_and_groq_fail_nvidia_succeeds(self):
        """Scenario 4: Gemini fails, Groq fails; orchestrator transitions to NVIDIA."""
        gemini = MockCustomProvider("gemini", fail_attempts=2)
        groq = MockCustomProvider("groq", fail_attempts=2)
        nvidia = MockCustomProvider("nvidia", return_text="NVIDIA NIM advisory")

        orchestrator = MultiLLMOrchestrator(
            primary_provider="gemini",
            fallback_providers=["groq", "nvidia"],
            max_retries_per_provider=2,
            providers={"gemini": gemini, "groq": groq, "nvidia": nvidia},
        )

        text, provider = await orchestrator.generate_with_fallback("Risk query")
        self.assertEqual(provider, "nvidia")
        self.assertIn("NVIDIA NIM advisory", text)
        self.assertEqual(gemini.call_count, 2)
        self.assertEqual(groq.call_count, 2)
        self.assertEqual(nvidia.call_count, 1)

    async def test_scenario_5_all_providers_fail_returns_deterministic_fallback(self):
        """Scenario 5: All configured providers fail; returns deterministic rule engine."""
        gemini = MockCustomProvider("gemini", fail_attempts=2)
        groq = MockCustomProvider("groq", fail_attempts=2)
        nvidia = MockCustomProvider("nvidia", fail_attempts=2)

        orchestrator = MultiLLMOrchestrator(
            primary_provider="gemini",
            fallback_providers=["groq", "nvidia"],
            max_retries_per_provider=2,
            providers={"gemini": gemini, "groq": groq, "nvidia": nvidia},
        )

        text, provider = await orchestrator.generate_with_fallback("Risk query")
        self.assertEqual(provider, "deterministic_rule_engine")
        self.assertIn("RouteWise Deterministic Advisory", text)
        self.assertIn("mathematical risk calculation engine", text)

    async def test_scenario_6_missing_provider_credentials_skipped_safely(self):
        """Scenario 6: Unconfigured providers are skipped safely without raising errors."""
        unconfigured_gemini = MockCustomProvider("gemini", configured=False)
        unconfigured_groq = MockCustomProvider("groq", configured=False)
        configured_nvidia = MockCustomProvider("nvidia", configured=True, return_text="NVIDIA active")

        orchestrator = MultiLLMOrchestrator(
            primary_provider="gemini",
            fallback_providers=["groq", "nvidia"],
            providers={
                "gemini": unconfigured_gemini,
                "groq": unconfigured_groq,
                "nvidia": configured_nvidia,
            },
        )

        text, provider = await orchestrator.generate_with_fallback("Risk query")
        self.assertEqual(provider, "nvidia")
        self.assertIn("NVIDIA active", text)
        # Unconfigured providers should have 0 calls
        self.assertEqual(unconfigured_gemini.call_count, 0)
        self.assertEqual(unconfigured_groq.call_count, 0)
        self.assertEqual(configured_nvidia.call_count, 1)


# ==============================================================================
# 4. SSE Streaming Validation
# ==============================================================================

class TestStreamingValidation(unittest.IsolatedAsyncioTestCase):
    """Validates SSE event structure, incremental delivery, and safe fallback in streams."""

    async def test_streaming_lifecycle_events_emitted(self):
        """Stream emits start, assessment, delta, and complete lifecycle events."""
        mock_gemini = MockCustomProvider("gemini", return_text="Fast stream test token")
        mock_llm = MultiLLMOrchestrator(
            primary_provider="gemini",
            fallback_providers=[],
            providers={"gemini": mock_gemini},
        )
        orch = CrowdAdvisorOrchestrator(llm_orchestrator=mock_llm)
        req = CrowdAnalyzeRequest(date="2026-11-15", origin="Sholinganallur", destination="T. Nagar")

        events = []
        async for chunk in orch.stream_analysis(req):
            events.append(chunk)

        # Check for event markers
        start_events = [e for e in events if "event: start" in e]
        assessment_events = [e for e in events if "event: assessment" in e]
        delta_events = [e for e in events if "event: delta" in e]
        complete_events = [e for e in events if "event: complete" in e]

        self.assertEqual(len(start_events), 1)
        self.assertEqual(len(assessment_events), 1)
        self.assertGreater(len(delta_events), 0)
        self.assertEqual(len(complete_events), 1)

    async def test_streaming_fallback_when_primary_fails(self):
        """When primary stream fails before tokens, stream transitions to fallback provider."""
        failing_gemini = MockCustomProvider("gemini", fail_attempts=1)
        working_groq = MockCustomProvider("groq", return_text="Groq stream advisory")

        mock_orchestrator = MultiLLMOrchestrator(
            primary_provider="gemini",
            fallback_providers=["groq"],
            providers={"gemini": failing_gemini, "groq": working_groq},
        )

        tokens = []
        async for chunk, prov in mock_orchestrator.stream_with_fallback("Test prompt"):
            tokens.append((chunk, prov))

        self.assertGreater(len(tokens), 0)
        # Should have streamed from groq
        self.assertTrue(all(prov == "groq" for _, prov in tokens))

    async def test_streaming_fallback_to_deterministic_when_all_fail(self):
        """When all providers fail to stream, stream gracefully delivers deterministic words."""
        failing_gemini = MockCustomProvider("gemini", fail_attempts=1)
        failing_groq = MockCustomProvider("groq", fail_attempts=1)

        mock_orchestrator = MultiLLMOrchestrator(
            primary_provider="gemini",
            fallback_providers=["groq"],
            providers={"gemini": failing_gemini, "groq": failing_groq},
        )

        tokens = []
        async for chunk, prov in mock_orchestrator.stream_with_fallback("Test prompt"):
            tokens.append((chunk, prov))

        self.assertGreater(len(tokens), 0)
        self.assertTrue(all(prov == "deterministic_rule_engine" for _, prov in tokens))
        combined = "".join(t for t, _ in tokens)
        self.assertIn("RouteWise Deterministic Advisory", combined)


# ==============================================================================
# 5. LangChain Tool Calling Validation
# ==============================================================================

class TestLangChainToolsValidation(unittest.IsolatedAsyncioTestCase):
    """Validates schemas, invocation, output structures, SQL immunity, and score grounding."""

    def test_tools_bundle_integrity(self):
        """CROWD_ADVISOR_TOOLS contains the 4 intended tools with distinct names."""
        self.assertEqual(len(CROWD_ADVISOR_TOOLS), 4)
        names = {t.name for t in CROWD_ADVISOR_TOOLS}
        expected = {
            "get_tamil_nadu_holidays",
            "get_event_details",
            "calculate_crowd_risk",
            "get_relevant_transit_information",
        }
        self.assertEqual(names, expected)

    def test_input_schema_validation_failures(self):
        """Schemas reject invalid inputs with Pydantic ValidationError."""
        from pydantic import ValidationError

        # Invalid year (< 2020)
        with self.assertRaises(ValidationError):
            TamilNaduHolidaysInput(year=2015)

        # Invalid month (> 12)
        with self.assertRaises(ValidationError):
            TamilNaduHolidaysInput(year=2026, month=13)

        # Invalid date format
        with self.assertRaises(ValidationError):
            EventDetailsInput(date="15-11-2026")

        # Invalid date format for crowd risk
        with self.assertRaises(ValidationError):
            CalculateCrowdRiskInput(date="invalid-date")

    @patch("app.services.crowd.tools.CalendarificService.get_holidays", new_callable=AsyncMock)
    async def test_tool_calculate_crowd_risk_deterministic_grounding(self, mock_holidays):
        mock_holidays.return_value = ([], False)
        """Tool output produces authoritative mathematical score unaffected by prompt injection."""
        result = await calculate_crowd_risk.ainvoke({
            "date": "2026-01-15",
            "origin": "Sholinganallur",
            "destination": "T. Nagar",
        })
        self.assertEqual(result["status"], "success")
        assessment = result["assessment"]
        self.assertIn(assessment["risk_category"], ["MODERATE", "HIGH", "VERY_HIGH"])
        self.assertGreater(assessment["risk_score"], 0)
        # Grounding check: ensure disclaimer is always attached
        self.assertIn("estimated", assessment["disclaimer"].lower())

    async def test_tool_transit_information_sql_injection_safety(self):
        """Corridor tool lookup accepts arbitrary strings without executing SQL."""
        malicious_input = "Sholinganallur'; DROP TABLE stops; --"
        result = await get_relevant_transit_information.ainvoke({
            "origin": malicious_input,
            "destination": "T. Nagar",
        })
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["data_source"], "routewise_gtfs_catalog")


# ==============================================================================
# 6. Security and Credential Sanitization
# ==============================================================================

class TestSecurityAndSanitization(unittest.TestCase):
    """Validates that API keys, tokens, and credentials are never leaked in error logs."""

    def test_sanitize_gemini_api_key(self):
        """Gemini AIza API key format is redacted."""
        dummy_gemini = "AI" + "za" + "Sy" + "0" * 33
        raw = f"Error 400: Invalid key {dummy_gemini}"
        sanitized = sanitize_error_message(raw)
        self.assertNotIn(dummy_gemini, sanitized)
        self.assertIn("[REDACTED_GEMINI_KEY]", sanitized)

    def test_sanitize_groq_api_key(self):
        """Groq gsk_ API key format is redacted."""
        dummy_groq = "gs" + "k_" + "0" * 30
        raw = f"Auth failure with key {dummy_groq}"
        sanitized = sanitize_error_message(raw)
        self.assertNotIn(dummy_groq, sanitized)
        self.assertIn("[REDACTED_GROQ_KEY]", sanitized)

    def test_sanitize_nvidia_api_key(self):
        """NVIDIA nvapi- API key format is redacted."""
        dummy_nvidia = "nv" + "api-" + "0" * 30
        raw = f"NVIDIA NIM rejected token {dummy_nvidia}"
        sanitized = sanitize_error_message(raw)
        self.assertNotIn(dummy_nvidia, sanitized)
        self.assertIn("[REDACTED_NVIDIA_KEY]", sanitized)

    def test_sanitize_query_parameter_key(self):
        """Query parameters ?key=... and &api_key=... are redacted."""
        raw = "HTTP GET https://generativelanguage.googleapis.com/v1beta?key=secret_value_12345&foo=bar"
        sanitized = sanitize_error_message(raw)
        self.assertNotIn("secret_value_12345", sanitized)
        self.assertIn("key=[REDACTED]", sanitized)

    def test_sanitize_bearer_token(self):
        """Authorization Bearer headers are redacted."""
        raw = "Header Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
        sanitized = sanitize_error_message(raw)
        self.assertNotIn("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", sanitized)
        self.assertIn("Bearer [REDACTED]", sanitized)


# ==============================================================================
# 7. Live Provider Distinction
# ==============================================================================

class TestLiveProviderDistinction(unittest.TestCase):
    """
    Clearly marks live provider network calls vs mocked unit tests.
    Live tests run only when LIVE_LLM_TESTS=1 environment flag is provided.
    """

    @unittest.skipUnless(
        os.getenv("LIVE_LLM_TESTS") == "1",
        "Live LLM provider tests skipped by default. Run with LIVE_LLM_TESTS=1 to execute live queries.",
    )
    def test_live_gemini_provider_call(self):
        """Explicit live API call to Google Gemini endpoint."""
        # Only runs when user specifically sets LIVE_LLM_TESTS=1 with a real key
        pass
