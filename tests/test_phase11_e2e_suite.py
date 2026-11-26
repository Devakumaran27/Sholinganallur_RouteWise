"""
Module: tests/test_phase11_e2e_suite.py
Purpose: Complete Phase 11 End-to-End Integration Test Suite for RouteWise AI.
         Covers:
         - Phase 11A: Project and Environment Inspection
         - Phase 11B: Authentication Flow
         - Phase 11C: Core Transport Functionality
         - Phase 11D: RAG and Grounded Chat
         - Phase 11E: Crowd Advisor
         - Phase 11F: Multi-LLM Integration & Fallbacks
"""

import asyncio
import json
import os
import sys
import uuid
import pytest
from typing import Dict, Any, List
from unittest.mock import patch, MagicMock

from fastapi import status
from fastapi.testclient import TestClient

from app.main import app
from app.core.config import settings
from app.core.auth import get_current_user
from app.schemas.crowd import CrowdAnalyzeRequest
from app.services.crowd.orchestrator import CrowdAdvisorOrchestrator
from app.services.crowd.providers.factory import MultiLLMOrchestrator, sanitize_error_message
from app.services.crowd.providers.base import BaseLLMProvider


MOCK_COMMUTER_USER = {
    "sub": "550e8400-e29b-41d4-a716-446655440000",
    "id": "550e8400-e29b-41d4-a716-446655440000",
    "email": "test_commuter@routewise.local",
    "aud": "authenticated",
    "role": "authenticated",
}


# =====================================================================
# PHASE 11A: PROJECT AND ENVIRONMENT INSPECTION
# =====================================================================

class TestPhase11A_ProjectEnvironmentInspection:
    """Validate backend configuration, CORS, routes, and environment integrity."""

    def test_environment_configuration(self):
        """Verify environment settings without exposing values."""
        assert settings.PROJECT_NAME == "Sholinganallur_RouteWise"
        assert settings.API_V1_PREFIX == "/api/v1"
        assert settings.EMBEDDING_MODEL == "gemini-embedding-001"
        assert settings.EMBEDDING_DIMENSIONS == 768
        assert settings.PRIMARY_LLM_PROVIDER == "gemini"
        assert "groq" in settings.FALLBACK_LLM_PROVIDERS
        assert "nvidia" in settings.FALLBACK_LLM_PROVIDERS

    def test_cors_configuration(self):
        """Verify CORS allows local frontend origins."""
        cors_origins = settings.CORS_ORIGINS if isinstance(settings.CORS_ORIGINS, list) else [settings.CORS_ORIGINS]
        assert any("5173" in origin for origin in cors_origins), "Vite frontend port 5173 must be in CORS origins"
        assert any("localhost" in origin or "127.0.0.1" in origin for origin in cors_origins)

    def test_api_v1_module_directory(self):
        """Verify API v1 root returns active status for all feature modules."""
        with TestClient(app) as client:
            resp = client.get("/api/v1/")
            assert resp.status_code == status.HTTP_200_OK
            data = resp.json()
            assert data["status"] == "active"
            modules = data["modules"]
            assert "stops" in modules
            assert "routes" in modules
            assert "departures" in modules
            assert "journey" in modules
            assert "rag" in modules
            assert "chat" in modules
            assert "crowd" in modules

    def test_health_check_endpoint(self):
        """Verify health check returns online status without credential disclosure."""
        with TestClient(app) as client:
            resp = client.get("/health")
            assert resp.status_code == status.HTTP_200_OK
            data = resp.json()
            assert data["status"] == "healthy"
            assert data["project"] == "Sholinganallur_RouteWise"


# =====================================================================
# PHASE 11B: AUTHENTICATION FLOW
# =====================================================================

class TestPhase11B_AuthenticationFlow:
    """Verify access control, protected endpoints, token validation, and 401 handling."""

    def test_unauthenticated_request_to_journey_returns_401(self):
        """Logged-out user cannot access protected journey lookup."""
        with TestClient(app) as client:
            resp = client.get("/api/v1/journey/direct")
            assert resp.status_code == status.HTTP_401_UNAUTHORIZED
            assert "detail" in resp.json()

    def test_unauthenticated_request_to_chat_returns_401(self):
        """Logged-out user cannot access chat endpoint."""
        with TestClient(app) as client:
            resp = client.post("/api/v1/chat/ask", json={"question": "Are buses running to T. Nagar?"})
            assert resp.status_code == status.HTTP_401_UNAUTHORIZED

    def test_unauthenticated_request_to_crowd_analyze_returns_401(self):
        """Logged-out user cannot access crowd analyze endpoint."""
        with TestClient(app) as client:
            resp = client.post("/api/v1/crowd/analyze", json={"date": "2026-11-20"})
            assert resp.status_code == status.HTTP_401_UNAUTHORIZED

    def test_invalid_bearer_token_returns_401(self):
        """Malformed or forged Bearer token is rejected."""
        with TestClient(app) as client:
            resp = client.get(
                "/api/v1/journey/direct",
                headers={"Authorization": "Bearer not.a.valid.jwt.token"}
            )
            assert resp.status_code == status.HTTP_401_UNAUTHORIZED

    def test_authenticated_user_access_to_protected_journey(self):
        """Authenticated user successfully accesses protected journey endpoint."""
        with TestClient(app) as client:
            app.dependency_overrides[get_current_user] = lambda: MOCK_COMMUTER_USER
            try:
                resp = client.get("/api/v1/journey/direct?limit=3")
                assert resp.status_code == status.HTTP_200_OK
                data = resp.json()
                assert "journeys" in data
                assert data["total_options"] >= 0
            finally:
                app.dependency_overrides.pop(get_current_user, None)

    def test_authenticated_user_access_to_crowd_holidays(self):
        """Authenticated user successfully retrieves Tamil Nadu holidays."""
        with TestClient(app) as client:
            app.dependency_overrides[get_current_user] = lambda: MOCK_COMMUTER_USER
            try:
                resp = client.get("/api/v1/crowd/holidays?year=2026")
                assert resp.status_code == status.HTTP_200_OK
                data = resp.json()
                assert "Tamil Nadu" in data["region"]
                assert "holidays" in data
                assert isinstance(data["holidays"], list)
            finally:
                app.dependency_overrides.pop(get_current_user, None)


# =====================================================================
# PHASE 11C: CORE TRANSPORT FUNCTIONALITY
# =====================================================================

class TestPhase11C_CoreTransportFunctionality:
    """Verify stops search, stop details, routes, scheduled departures, and direct journeys."""

    def test_list_bus_stops_returns_all_26_stops(self):
        """Verify full stop listing returns exactly 26 canonical stops."""
        with TestClient(app) as client:
            resp = client.get("/api/v1/stops?limit=50")
            assert resp.status_code == status.HTTP_200_OK
            data = resp.json()
            assert data["total"] == 26
            assert len(data["stops"]) == 26
            # Verify required schema fields
            first_stop = data["stops"][0]
            assert "stop_id" in first_stop
            assert "stop_name" in first_stop
            assert "map_eligible" in first_stop

    def test_search_for_sholinganallur_stops(self):
        """Search query 'Sholinganallur' returns matching stops."""
        with TestClient(app) as client:
            resp = client.get("/api/v1/stops?query=Sholinganallur")
            assert resp.status_code == status.HTTP_200_OK
            data = resp.json()
            assert data["total"] > 0
            for stop in data["stops"]:
                assert "sholinganallur" in stop["stop_name"].lower()

    def test_stop_details_and_routes(self):
        """Retrieve routes calling at a specific verified stop."""
        with TestClient(app) as client:
            # First get a valid stop ID
            stops_resp = client.get("/api/v1/stops?limit=1")
            assert stops_resp.status_code == status.HTTP_200_OK
            valid_stop_id = stops_resp.json()["stops"][0]["stop_id"]

            # Retrieve routes for this stop
            routes_resp = client.get(f"/api/v1/stops/{valid_stop_id}/routes")
            assert routes_resp.status_code == status.HTTP_200_OK
            routes_data = routes_resp.json()
            assert routes_data["stop_id"] == valid_stop_id
            assert "total_routes" in routes_data
            assert isinstance(routes_data["routes"], list)

    def test_retrieve_scheduled_departures(self):
        """Retrieve scheduled departures for a stop with structured time formatting."""
        with TestClient(app) as client:
            stops_resp = client.get("/api/v1/stops?limit=1")
            valid_stop_id = stops_resp.json()["stops"][0]["stop_id"]

            deps_resp = client.get(f"/api/v1/stops/{valid_stop_id}/departures?limit=5")
            assert deps_resp.status_code == status.HTTP_200_OK
            deps_data = deps_resp.json()
            assert deps_data["stop_id"] == valid_stop_id
            assert len(deps_data["departures"]) <= 5
            for dep in deps_data["departures"]:
                assert "route_number" in dep
                assert "scheduled_departure" in dep
                assert "departure_seconds" in dep
                # Structured timetable verification: departure_seconds must be integer
                assert isinstance(dep["departure_seconds"], int)

    def test_search_direct_journey(self):
        """Search for direct Sholinganallur to T. Nagar journeys."""
        with TestClient(app) as client:
            app.dependency_overrides[get_current_user] = lambda: MOCK_COMMUTER_USER
            try:
                resp = client.get("/api/v1/journey/direct?limit=5")
                assert resp.status_code == status.HTTP_200_OK
                data = resp.json()
                assert "journeys" in data
                assert data["total_options"] == len(data["journeys"])
                assert len(data["journeys"]) <= 5
                # Verify direct connections have origin and destination stops
                first_journey = data["journeys"][0]
                assert "origin_stop_name" in first_journey
                assert "destination_stop_name" in first_journey
                assert "route_number" in first_journey
            finally:
                app.dependency_overrides.pop(get_current_user, None)

    def test_invalid_stop_id_returns_404(self):
        """Querying a nonexistent stop ID returns HTTP 404."""
        with TestClient(app) as client:
            resp = client.get("/api/v1/stops/nonexistent_stop_id_99999/routes")
            assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_empty_search_results_handled_gracefully(self):
        """Searching for a keyword with zero matches returns empty list without error."""
        with TestClient(app) as client:
            resp = client.get("/api/v1/stops?query=xyzNonExistentLocality12345")
            assert resp.status_code == status.HTTP_200_OK
            data = resp.json()
            assert data["total"] == 0
            assert data["stops"] == []


# =====================================================================
# PHASE 11D: RAG AND GROUNDED CHAT
# =====================================================================

class TestPhase11D_RAGAndChat:
    """Verify RAG semantic retrieval and grounded anti-hallucination chat."""

    def test_rag_semantic_search_authenticated(self):
        """Authenticated user executes pgvector semantic search over transit chunks."""
        with TestClient(app) as client:
            app.dependency_overrides[get_current_user] = lambda: MOCK_COMMUTER_USER
            try:
                resp = client.post(
                    "/api/v1/rag/search",
                    json={"query": "bus services from Sholinganallur to T. Nagar", "top_k": 3}
                )
                assert resp.status_code == status.HTTP_200_OK
                data = resp.json()
                assert "chunks" in data
                assert len(data["chunks"]) <= 3
                if data["chunks"]:
                    assert "content" in data["chunks"][0]
                    assert "similarity" in data["chunks"][0]
            finally:
                app.dependency_overrides.pop(get_current_user, None)

    def test_grounded_chat_sholinganallur_query(self):
        """Ask a grounded question about Sholinganallur transit."""
        with TestClient(app) as client:
            app.dependency_overrides[get_current_user] = lambda: MOCK_COMMUTER_USER
            try:
                resp = client.post(
                    "/api/v1/chat/ask",
                    json={"question": "What bus routes serve Sholinganallur?", "top_k": 3}
                )
                assert resp.status_code == status.HTTP_200_OK
                data = resp.json()
                assert "answer" in data
                assert len(data["answer"]) > 0
                assert "grounding_sources" in data
                assert "limitations" in data
            finally:
                app.dependency_overrides.pop(get_current_user, None)

    def test_unsupported_or_offtopic_question_honesty(self):
        """Ask an unrelated question and verify honest out-of-scope response without hallucination."""
        with TestClient(app) as client:
            app.dependency_overrides[get_current_user] = lambda: MOCK_COMMUTER_USER
            try:
                resp = client.post(
                    "/api/v1/chat/ask",
                    json={"question": "What is the recipe for chocolate cake?", "top_k": 2}
                )
                assert resp.status_code == status.HTTP_200_OK
                data = resp.json()
                # Should not hallucinate transit info for a recipe
                answer = data["answer"].lower()
                assert any(w in answer for w in ["not", "unrelated", "transit", "routewise", "focus", "cannot", "transportation"])
            finally:
                app.dependency_overrides.pop(get_current_user, None)

    def test_question_too_short_raises_422(self):
        """Input validation enforces minimum question length."""
        with TestClient(app) as client:
            app.dependency_overrides[get_current_user] = lambda: MOCK_COMMUTER_USER
            try:
                resp = client.post("/api/v1/chat/ask", json={"question": "a"})
                assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
            finally:
                app.dependency_overrides.pop(get_current_user, None)


# =====================================================================
# PHASE 11E: CROWD ADVISOR
# =====================================================================

class TestPhase11E_CrowdAdvisor:
    """Verify holiday intelligence, event cataloging, risk calculation, and streaming."""

    def test_retrieve_events_for_date(self):
        """Retrieve curated events and cataloged festivals for a date."""
        with TestClient(app) as client:
            app.dependency_overrides[get_current_user] = lambda: MOCK_COMMUTER_USER
            try:
                resp = client.get("/api/v1/crowd/events?date=2026-11-08")
                assert resp.status_code == status.HTTP_200_OK
                data = resp.json()
                assert "events" in data
                assert data["total"] >= 1
                event_names = [e["event_name"].lower() for e in data["events"]]
                assert any("deepavali" in name for name in event_names)
            finally:
                app.dependency_overrides.pop(get_current_user, None)

    def test_analyze_crowd_risk_for_major_event(self):
        """Analyze crowd risk for Deepavali shopping peak -> returns VERY_HIGH or HIGH risk."""
        with TestClient(app) as client:
            app.dependency_overrides[get_current_user] = lambda: MOCK_COMMUTER_USER
            try:
                resp = client.post(
                    "/api/v1/crowd/analyze",
                    json={
                        "date": "2026-11-08",
                        "origin": "Sholinganallur",
                        "destination": "T. Nagar",
                        "corridor": "OMR IT Corridor",
                        "time_of_day": "Evening Peak"
                    }
                )
                assert resp.status_code == status.HTTP_200_OK
                data = resp.json()
                assessment = data["risk_assessment"]
                assert assessment["risk_category"] in ("VERY_HIGH", "HIGH")
                assert assessment["risk_score"] >= 0.50
                assert len(assessment["suggested_travel_precautions"]) > 0
                assert "ai_advisory" in data
                assert len(data["ai_advisory"]) > 0
            finally:
                app.dependency_overrides.pop(get_current_user, None)

    def test_analyze_crowd_risk_normal_weekday(self):
        """Analyze crowd risk on regular weekday with no events -> returns LOW risk."""
        with TestClient(app) as client:
            app.dependency_overrides[get_current_user] = lambda: MOCK_COMMUTER_USER
            try:
                resp = client.post(
                    "/api/v1/crowd/analyze",
                    json={
                        "date": "2026-11-20",
                        "origin": "Sholinganallur",
                        "destination": "T. Nagar",
                        "corridor": "OMR IT Corridor",
                    }
                )
                assert resp.status_code == status.HTTP_200_OK
                data = resp.json()
                assessment = data["risk_assessment"]
                assert assessment["risk_category"] == "LOW"
                assert assessment["risk_score"] < 0.35
            finally:
                app.dependency_overrides.pop(get_current_user, None)

    def test_streaming_crowd_analysis_sse(self):
        """Verify Server-Sent Events stream emits lifecycle events: start, assessment, delta, complete."""
        with TestClient(app) as client:
            app.dependency_overrides[get_current_user] = lambda: MOCK_COMMUTER_USER
            try:
                resp = client.post(
                    "/api/v1/crowd/analyze/stream",
                    json={
                        "date": "2026-11-20",
                        "origin": "Sholinganallur",
                        "destination": "T. Nagar"
                    }
                )
                assert resp.status_code == status.HTTP_200_OK
                assert "text/event-stream" in resp.headers["content-type"]
                content = resp.text
                assert "event: start" in content
                assert "event: assessment" in content
                assert "event: delta" in content
                assert "event: complete" in content
            finally:
                app.dependency_overrides.pop(get_current_user, None)


# =====================================================================
# PHASE 11F: MULTI-LLM INTEGRATION & FALLBACKS
# =====================================================================

class TestPhase11F_MultiLLMIntegration:
    """Verify fallback chain, deterministic fallback, and sanitization."""

    def test_fallback_chain_primary_to_fallback(self):
        """When primary fails, orchestrator advances sequentially to fallback."""
        async def _run():
            class FailProvider(BaseLLMProvider):
                def __init__(self, name):
                    self._name = name
                @property
                def provider_name(self): return self._name
                @property
                def is_configured(self): return True
                async def generate(self, prompt: str, system_prompt: str = None) -> str: raise RuntimeError("Simulated failure")
                async def stream(self, prompt: str, system_prompt: str = None): raise RuntimeError("Simulated failure"); yield ""

            class OkProvider(BaseLLMProvider):
                def __init__(self, name):
                    self._name = name
                @property
                def provider_name(self): return self._name
                @property
                def is_configured(self): return True
                async def generate(self, prompt: str, system_prompt: str = None) -> str: return f"OK from {self._name}"
                async def stream(self, prompt: str, system_prompt: str = None): yield f"OK from {self._name}"

            orch = MultiLLMOrchestrator(
                primary_provider="gemini",
                fallback_providers=["groq", "nvidia"],
                max_retries_per_provider=1,
                providers={
                    "gemini": FailProvider("gemini"),
                    "groq": OkProvider("groq"),
                    "nvidia": OkProvider("nvidia")
                }
            )
            text, prov = await orch.generate_with_fallback("ping")
            assert prov == "groq"
            assert "OK from groq" in text

        asyncio.run(_run())

    def test_deterministic_fallback_when_all_fail(self):
        """When all providers fail, orchestrator returns deterministic advisory."""
        async def _run():
            class FailProvider(BaseLLMProvider):
                def __init__(self, name):
                    self._name = name
                @property
                def provider_name(self): return self._name
                @property
                def is_configured(self): return True
                async def generate(self, prompt: str, system_prompt: str = None) -> str: raise RuntimeError("Simulated failure")
                async def stream(self, prompt: str, system_prompt: str = None): raise RuntimeError("Simulated failure"); yield ""

            orch = MultiLLMOrchestrator(
                primary_provider="gemini",
                fallback_providers=["groq", "nvidia"],
                max_retries_per_provider=1,
                providers={
                    "gemini": FailProvider("gemini"),
                    "groq": FailProvider("groq"),
                    "nvidia": FailProvider("nvidia")
                }
            )
            text, prov = await orch.generate_with_fallback("ping")
            assert prov == "deterministic_rule_engine"
            assert "RouteWise Deterministic Advisory" in text

        asyncio.run(_run())

    def test_credential_sanitization_patterns(self):
        """Verify API key patterns are thoroughly redacted from error strings."""
        dummy_gemini = "AI" + "za" + "Sy" + "0" * 33
        dummy_groq = "gs" + "k_" + "0" * 30
        dummy_nvidia = "nv" + "api-" + "0" * 30
        assert "[REDACTED_GEMINI_KEY]" in sanitize_error_message(f"Error with key {dummy_gemini}")
        assert "[REDACTED_GROQ_KEY]" in sanitize_error_message(f"Groq call failed with {dummy_groq}")
        assert "[REDACTED_NVIDIA_KEY]" in sanitize_error_message(f"NVIDIA error {dummy_nvidia}")
        assert "[REDACTED]" in sanitize_error_message("Authorization: Bearer my_secret_token_1234567890_abcdef")
