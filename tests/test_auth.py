"""
Module: tests/test_auth.py
Purpose: Comprehensive unit and integration tests for RouteWise Supabase Authentication:
         1. Public APIs work without authentication.
         2. Protected APIs reject missing Authorization headers (HTTP 401).
         3. Protected APIs reject invalid token formats and forged signatures (HTTP 401).
         4. Protected APIs reject expired tokens (HTTP 401).
         5. Protected APIs accept valid Supabase user tokens (HTTP 200).
         6. Modern asymmetric JWKS token verification (RS256).
         7. Legacy symmetric Supabase Auth endpoint verification (HS256).
         8. Security safeguards (algorithm 'none' rejection, claim validation).
"""

import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import status
from fastapi.testclient import TestClient
import httpx
import jwt

from app.api.v1.endpoints.chat import get_chat_service
from app.api.v1.endpoints.rag import get_rag_service
from app.core.auth import (
    ASYMMETRIC_ALGORITHMS,
    SYMMETRIC_ALGORITHMS,
    get_current_user,
    verify_token,
)
from app.core.config import settings
from app.db.pool import get_db
from app.main import app
from app.schemas.rag import ChatResponse, RAGSearchResponse


class TestAuthHelperSetup:
    """Helper utilities for generating test RSA keys and signed JWTs."""

    # Generate an in-memory RSA key pair once for fast test runs
    _private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    _public_key = _private_key.public_key()

    PRIVATE_PEM = _private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    PUBLIC_PEM = _public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )

    # Secondary untrusted key pair to test invalid signature rejections
    _untrusted_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    UNTRUSTED_PEM = _untrusted_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )

    @classmethod
    def make_rsa_token(
        cls,
        sub: str = "d3b07384-d113-494b-9c8e-0f1b2c3d4e5f",
        email: str = "commuter@example.com",
        exp_delta: int = 3600,
        issuer: str = "https://example.supabase.co/auth/v1",
        audience: str = "authenticated",
        include_audience: bool = True,
        kid: str = "test-key-id",
        private_key_pem: bytes = None,
    ) -> str:
        """Helper to create an RS256 token for testing."""
        key = private_key_pem or cls.PRIVATE_PEM
        now = int(time.time())
        payload = {
            "sub": sub,
            "email": email,
            "role": "authenticated",
            "iss": issuer,
            "iat": now,
            "exp": now + exp_delta,
        }
        if include_audience and audience is not None:
            payload["aud"] = audience
        return jwt.encode(payload, key, algorithm="RS256", headers={"kid": kid})


class TestAuthUnitVerification(unittest.IsolatedAsyncioTestCase):
    """Unit tests for verify_token logic (JWKS asymmetric & Supabase endpoint symmetric)."""

    def setUp(self):
        # Configure test settings
        self.orig_url = settings.SUPABASE_URL
        self.orig_key = settings.SUPABASE_PUBLISHABLE_KEY
        settings.SUPABASE_URL = "https://example.supabase.co"
        settings.SUPABASE_PUBLISHABLE_KEY = "test-publishable-anon-key"

    def tearDown(self):
        settings.SUPABASE_URL = self.orig_url
        settings.SUPABASE_PUBLISHABLE_KEY = self.orig_key

    # -------------------------------------------------------------
    # 1. Structural & Algorithm Rejections
    # -------------------------------------------------------------
    async def test_empty_token_raises_401(self):
        """Empty or whitespace-only token string raises HTTP 401."""
        with self.assertRaises(Exception) as ctx:
            await verify_token("")
        self.assertEqual(ctx.exception.status_code, status.HTTP_401_UNAUTHORIZED)

        with self.assertRaises(Exception) as ctx:
            await verify_token("   ")
        self.assertEqual(ctx.exception.status_code, status.HTTP_401_UNAUTHORIZED)

    async def test_malformed_token_raises_401(self):
        """Random string that is not a 3-part JWT raises HTTP 401."""
        with self.assertRaises(Exception) as ctx:
            await verify_token("this-is-not-a-valid-jwt-token")
        self.assertEqual(ctx.exception.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertIn("Invalid token structure", ctx.exception.detail)

    async def test_none_algorithm_attack_rejected_401(self):
        """Insecure algorithm 'none' is explicitly rejected with HTTP 401."""
        unsigned_token = jwt.encode(
            {"sub": "user-uuid", "exp": int(time.time()) + 3600},
            key="",
            algorithm="none",
        )
        with self.assertRaises(Exception) as ctx:
            await verify_token(unsigned_token)
        self.assertEqual(ctx.exception.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertIn("none", ctx.exception.detail.lower())

    async def test_unsupported_algorithm_raises_401(self):
        """Token with unsupported algorithm raises HTTP 401."""
        dummy_header = jwt.encode({"sub": "user"}, "secret", algorithm="HS256")
        # Tamper header to specify an unsupported algorithm
        with patch("jwt.get_unverified_header", return_value={"alg": "CUSTOM-UNKNOWN"}):
            with self.assertRaises(Exception) as ctx:
                await verify_token(dummy_header)
            self.assertEqual(ctx.exception.status_code, status.HTTP_401_UNAUTHORIZED)
            self.assertIn("Unsupported", ctx.exception.detail)

    # -------------------------------------------------------------
    # 2. Modern Asymmetric JWKS Verification (RS256)
    # -------------------------------------------------------------
    @patch("app.core.auth.get_jwks_client")
    async def test_asymmetric_token_success_extracts_sub(self, mock_get_jwks):
        """Valid RS256 token signed by Supabase JWKS extracts user UUID correctly."""
        mock_jwk_client = MagicMock()
        mock_signing_key = MagicMock()
        mock_signing_key.key = TestAuthHelperSetup.PUBLIC_PEM
        mock_jwk_client.get_signing_key_from_jwt.return_value = mock_signing_key
        mock_get_jwks.return_value = mock_jwk_client

        token = TestAuthHelperSetup.make_rsa_token(
            sub="00000000-1111-2222-3333-444444444444",
            email="passenger@chennaibus.in",
        )

        user = await verify_token(token)

        self.assertEqual(user["id"], "00000000-1111-2222-3333-444444444444")
        self.assertEqual(user["user_id"], "00000000-1111-2222-3333-444444444444")
        self.assertEqual(user["email"], "passenger@chennaibus.in")
        self.assertEqual(user["role"], "authenticated")
        self.assertIn("claims", user)

    @patch("app.core.auth.get_jwks_client")
    async def test_asymmetric_token_expired_raises_401(self, mock_get_jwks):
        """Expired RS256 token raises HTTP 401 with clear expiration message."""
        mock_jwk_client = MagicMock()
        mock_signing_key = MagicMock()
        mock_signing_key.key = TestAuthHelperSetup.PUBLIC_PEM
        mock_jwk_client.get_signing_key_from_jwt.return_value = mock_signing_key
        mock_get_jwks.return_value = mock_jwk_client

        # Negative exp_delta makes token already expired
        expired_token = TestAuthHelperSetup.make_rsa_token(exp_delta=-60)

        with self.assertRaises(Exception) as ctx:
            await verify_token(expired_token)

        self.assertEqual(ctx.exception.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertIn("expired", ctx.exception.detail.lower())

    @patch("app.core.auth.get_jwks_client")
    async def test_asymmetric_token_invalid_issuer_raises_401(self, mock_get_jwks):
        """RS256 token from an untrusted issuer raises HTTP 401."""
        mock_jwk_client = MagicMock()
        mock_signing_key = MagicMock()
        mock_signing_key.key = TestAuthHelperSetup.PUBLIC_PEM
        mock_jwk_client.get_signing_key_from_jwt.return_value = mock_signing_key
        mock_get_jwks.return_value = mock_jwk_client

        token = TestAuthHelperSetup.make_rsa_token(issuer="https://malicious-site.com/auth/v1")

        with self.assertRaises(Exception) as ctx:
            await verify_token(token)

        self.assertEqual(ctx.exception.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertIn("issuer", ctx.exception.detail.lower())

    @patch("app.core.auth.get_jwks_client")
    async def test_asymmetric_token_invalid_signature_raises_401(self, mock_get_jwks):
        """RS256 token signed with untrusted/forged key raises HTTP 401."""
        mock_jwk_client = MagicMock()
        mock_signing_key = MagicMock()
        mock_signing_key.key = TestAuthHelperSetup.PUBLIC_PEM  # Legitimate public key
        mock_jwk_client.get_signing_key_from_jwt.return_value = mock_signing_key
        mock_get_jwks.return_value = mock_jwk_client

        # Sign token with UNTRUSTED private key
        forged_token = TestAuthHelperSetup.make_rsa_token(
            private_key_pem=TestAuthHelperSetup.UNTRUSTED_PEM
        )

        with self.assertRaises(Exception) as ctx:
            await verify_token(forged_token)

        self.assertEqual(ctx.exception.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertIn("signature", ctx.exception.detail.lower())

    @patch("app.core.auth.get_jwks_client")
    async def test_asymmetric_token_missing_audience_raises_401(self, mock_get_jwks):
        """RS256 token missing 'aud' claim is rejected by native PyJWT audience validation."""
        mock_jwk_client = MagicMock()
        mock_signing_key = MagicMock()
        mock_signing_key.key = TestAuthHelperSetup.PUBLIC_PEM
        mock_jwk_client.get_signing_key_from_jwt.return_value = mock_signing_key
        mock_get_jwks.return_value = mock_jwk_client

        token_no_aud = TestAuthHelperSetup.make_rsa_token(include_audience=False)

        with self.assertRaises(Exception) as ctx:
            await verify_token(token_no_aud)

        self.assertEqual(ctx.exception.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertIn("audience", ctx.exception.detail.lower())

    @patch("app.core.auth.get_jwks_client")
    async def test_asymmetric_token_incorrect_audience_raises_401(self, mock_get_jwks):
        """RS256 token with non-'authenticated' audience is rejected with HTTP 401."""
        mock_jwk_client = MagicMock()
        mock_signing_key = MagicMock()
        mock_signing_key.key = TestAuthHelperSetup.PUBLIC_PEM
        mock_jwk_client.get_signing_key_from_jwt.return_value = mock_signing_key
        mock_get_jwks.return_value = mock_jwk_client

        token_bad_aud = TestAuthHelperSetup.make_rsa_token(audience="unauthenticated_guest")

        with self.assertRaises(Exception) as ctx:
            await verify_token(token_bad_aud)

        self.assertEqual(ctx.exception.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertIn("audience", ctx.exception.detail.lower())

    @patch("app.core.auth.get_jwks_client")
    async def test_asymmetric_token_invalid_uuid_raises_401(self, mock_get_jwks):
        """RS256 token with malformed/non-UUID 'sub' claim raises HTTP 401."""
        mock_jwk_client = MagicMock()
        mock_signing_key = MagicMock()
        mock_signing_key.key = TestAuthHelperSetup.PUBLIC_PEM
        mock_jwk_client.get_signing_key_from_jwt.return_value = mock_signing_key
        mock_get_jwks.return_value = mock_jwk_client

        token_bad_uuid = TestAuthHelperSetup.make_rsa_token(sub="not-a-valid-uuid-12345")

        with self.assertRaises(Exception) as ctx:
            await verify_token(token_bad_uuid)

        self.assertEqual(ctx.exception.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertIn("uuid", ctx.exception.detail.lower())

    @patch("app.core.auth.get_jwks_client")
    async def test_asymmetric_token_missing_sub_raises_401(self, mock_get_jwks):
        """RS256 token missing 'sub' claim raises HTTP 401."""
        mock_jwk_client = MagicMock()
        mock_signing_key = MagicMock()
        mock_signing_key.key = TestAuthHelperSetup.PUBLIC_PEM
        mock_jwk_client.get_signing_key_from_jwt.return_value = mock_signing_key
        mock_get_jwks.return_value = mock_jwk_client

        # Create token without 'sub'
        payload = {
            "email": "user@example.com",
            "iss": "https://example.supabase.co/auth/v1",
            "aud": "authenticated",
            "exp": int(time.time()) + 3600,
        }
        token_no_sub = jwt.encode(
            payload,
            TestAuthHelperSetup.PRIVATE_PEM,
            algorithm="RS256",
            headers={"kid": "test-key-id"},
        )

        with self.assertRaises(Exception) as ctx:
            await verify_token(token_no_sub)

        self.assertEqual(ctx.exception.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertIn("sub", ctx.exception.detail.lower())

    # -------------------------------------------------------------
    # 3. Legacy Symmetric Verification via Supabase Endpoint (HS256)
    # -------------------------------------------------------------
    @patch("httpx.AsyncClient.get")
    async def test_symmetric_token_success_via_supabase_endpoint(self, mock_http_get):
        """HS256 token verified via Supabase /auth/v1/user endpoint returns 200 and extracts UUID."""
        # Create a mock HS256 token
        hs256_token = jwt.encode({"sub": "user-hs256"}, "secret", algorithm="HS256")

        # Mock Supabase Auth /auth/v1/user response
        mock_resp = MagicMock()
        mock_resp.status_code = status.HTTP_200_OK
        mock_resp.json.return_value = {
            "id": "55555555-6666-7777-8888-999999999999",
            "aud": "authenticated",
            "email": "commuter_hs256@example.com",
            "role": "authenticated",
        }
        mock_http_get.return_value = mock_resp

        user = await verify_token(hs256_token)

        self.assertEqual(user["id"], "55555555-6666-7777-8888-999999999999")
        self.assertEqual(user["email"], "commuter_hs256@example.com")
        self.assertEqual(user["role"], "authenticated")

    @patch("httpx.AsyncClient.get")
    async def test_symmetric_token_invalid_uuid_rejected_401(self, mock_http_get):
        """HS256 user object with malformed/non-UUID 'id' raises HTTP 401."""
        hs256_token = jwt.encode({"sub": "user-hs256"}, "secret", algorithm="HS256")

        mock_resp = MagicMock()
        mock_resp.status_code = status.HTTP_200_OK
        mock_resp.json.return_value = {
            "id": "not-a-valid-uuid",
            "aud": "authenticated",
            "email": "commuter@example.com",
            "role": "authenticated",
        }
        mock_http_get.return_value = mock_resp

        with self.assertRaises(Exception) as ctx:
            await verify_token(hs256_token)

        self.assertEqual(ctx.exception.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertIn("uuid", ctx.exception.detail.lower())

    @patch("httpx.AsyncClient.get")
    async def test_symmetric_token_invalid_audience_rejected_401(self, mock_http_get):
        """HS256 user object with non-'authenticated' aud claim raises HTTP 401."""
        hs256_token = jwt.encode({"sub": "user-hs256"}, "secret", algorithm="HS256")

        mock_resp = MagicMock()
        mock_resp.status_code = status.HTTP_200_OK
        mock_resp.json.return_value = {
            "id": "55555555-6666-7777-8888-999999999999",
            "aud": "wrong-audience",
            "email": "commuter@example.com",
            "role": "authenticated",
        }
        mock_http_get.return_value = mock_resp

        with self.assertRaises(Exception) as ctx:
            await verify_token(hs256_token)

        self.assertEqual(ctx.exception.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertIn("audience", ctx.exception.detail.lower())

    @patch("httpx.AsyncClient.get")
    async def test_symmetric_token_missing_id_rejected_401(self, mock_http_get):
        """HS256 user object missing 'id' raises HTTP 401."""
        hs256_token = jwt.encode({"sub": "user-hs256"}, "secret", algorithm="HS256")

        mock_resp = MagicMock()
        mock_resp.status_code = status.HTTP_200_OK
        mock_resp.json.return_value = {
            "aud": "authenticated",
            "email": "commuter@example.com",
            "role": "authenticated",
        }
        mock_http_get.return_value = mock_resp

        with self.assertRaises(Exception) as ctx:
            await verify_token(hs256_token)

        self.assertEqual(ctx.exception.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertIn("missing", ctx.exception.detail.lower())

    @patch("httpx.AsyncClient.get")
    async def test_symmetric_token_rejected_by_supabase_raises_401(self, mock_http_get):
        """HS256 token rejected by Supabase Auth (401) raises HTTP 401."""
        hs256_token = jwt.encode({"sub": "user-hs256"}, "secret", algorithm="HS256")

        mock_resp = MagicMock()
        mock_resp.status_code = status.HTTP_401_UNAUTHORIZED
        mock_resp.json.return_value = {"message": "Invalid JWT"}
        mock_http_get.return_value = mock_resp

        with self.assertRaises(Exception) as ctx:
            await verify_token(hs256_token)

        self.assertEqual(ctx.exception.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertIn("Invalid, expired, or revoked", ctx.exception.detail)

    @patch("httpx.AsyncClient.get")
    async def test_symmetric_token_network_timeout_raises_503(self, mock_http_get):
        """Network error contacting Supabase Auth server raises HTTP 503."""
        hs256_token = jwt.encode({"sub": "user-hs256"}, "secret", algorithm="HS256")
        mock_http_get.side_effect = httpx.ConnectTimeout("Connection timed out")

        with self.assertRaises(Exception) as ctx:
            await verify_token(hs256_token)

        self.assertEqual(ctx.exception.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertIn("Unable to contact", ctx.exception.detail)


class TestPublicAPIAccessWithoutAuth(unittest.TestCase):
    """Integration tests verifying that public transit and health endpoints require NO authentication."""

    def setUp(self):
        self.client = TestClient(app, raise_server_exceptions=False)
        self.mock_conn = MagicMock()
        self.mock_cursor = AsyncMock()

        cm = AsyncMock()
        cm.__aenter__.return_value = self.mock_cursor
        cm.__aexit__.return_value = None
        self.mock_conn.cursor.return_value = cm

        async def override_get_db():
            yield self.mock_conn

        app.dependency_overrides[get_db] = override_get_db

    def tearDown(self):
        app.dependency_overrides.clear()

    def test_health_check_public_200(self):
        """GET /health is public and returns 200 without Authorization header."""
        resp = self.client.get("/health")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.json()["status"], "healthy")

    def test_root_endpoint_public_200(self):
        """GET / is public and returns 200 without Authorization header."""
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.json()["status"], "online")

    def test_database_health_public(self):
        """GET /api/database/health is public (accessible without auth; returns 200 or 503, never 401)."""
        resp = self.client.get("/api/database/health")
        self.assertNotEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_stops_search_public_200(self):
        """GET /api/v1/stops is public and returns 200 without Authorization header."""
        self.mock_cursor.fetchall.return_value = []
        resp = self.client.get("/api/v1/stops")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

    def test_stop_routes_public(self):
        """GET /api/v1/stops/{stop_id}/routes is public (no 401)."""
        self.mock_cursor.fetchone.return_value = None  # Stop not found
        resp = self.client.get("/api/v1/stops/test-stop/routes")
        self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)

    def test_stop_departures_public(self):
        """GET /api/v1/stops/{stop_id}/departures is public (no 401)."""
        self.mock_cursor.fetchone.return_value = None
        resp = self.client.get("/api/v1/stops/test-stop/departures")
        self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)


class TestProtectedAPIsEnforceAuthentication(unittest.TestCase):
    """
    Integration tests verifying that protected endpoints strictly require valid Supabase tokens:
    - GET  /api/v1/journey/direct
    - POST /api/v1/rag/search
    - POST /api/v1/chat/ask
    """

    def setUp(self):
        self.client = TestClient(app, raise_server_exceptions=False)

        # Mock DB connection
        self.mock_conn = MagicMock()
        self.mock_cursor = AsyncMock()
        cm = AsyncMock()
        cm.__aenter__.return_value = self.mock_cursor
        cm.__aexit__.return_value = None
        self.mock_conn.cursor.return_value = cm

        async def override_get_db():
            yield self.mock_conn

        app.dependency_overrides[get_db] = override_get_db

        # Mock RAG Service
        self.mock_rag_service = MagicMock()
        self.mock_rag_service.search = AsyncMock(
            return_value=RAGSearchResponse(query="Test", retrieved_count=0, chunks=[])
        )
        app.dependency_overrides[get_rag_service] = lambda: self.mock_rag_service

        # Mock Chat Service
        self.mock_chat_service = MagicMock()
        self.mock_chat_service.ask = AsyncMock(
            return_value=ChatResponse(
                question="Test question",
                answer="Test grounded answer",
                grounding_sources=[],
                structured_context_used={},
                limitations=["Test limitations"],
            )
        )
        app.dependency_overrides[get_chat_service] = lambda: self.mock_chat_service

    def tearDown(self):
        app.dependency_overrides.clear()

    # -------------------------------------------------------------
    # A. GET /api/v1/journey/direct (Protected)
    # -------------------------------------------------------------
    def test_journey_direct_rejects_missing_token_401(self):
        """GET /api/v1/journey/direct returns HTTP 401 when Authorization header is omitted."""
        resp = self.client.get("/api/v1/journey/direct")
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertIn("Authentication required", resp.json()["detail"])

    def test_journey_direct_rejects_non_bearer_header_401(self):
        """GET /api/v1/journey/direct returns HTTP 401 when non-Bearer scheme is used."""
        resp = self.client.get(
            "/api/v1/journey/direct",
            headers={"Authorization": "Basic dXNlcjpwYXNz"},
        )
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_journey_direct_rejects_invalid_token_401(self):
        """GET /api/v1/journey/direct returns HTTP 401 when token is forged or malformed."""
        resp = self.client.get(
            "/api/v1/journey/direct",
            headers={"Authorization": "Bearer bad.token.format"},
        )
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_journey_direct_accepts_valid_authenticated_user_200(self):
        """GET /api/v1/journey/direct returns HTTP 200 when valid token is verified."""
        self.mock_cursor.fetchall.return_value = []

        # Override get_current_user with an authenticated test user
        app.dependency_overrides[get_current_user] = lambda: {
            "id": "11111111-2222-3333-4444-555555555555",
            "email": "rider@chennai.in",
            "role": "authenticated",
        }

        resp = self.client.get(
            "/api/v1/journey/direct",
            headers={"Authorization": "Bearer valid-mock-token"},
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = resp.json()
        self.assertIn("total_options", data)

    # -------------------------------------------------------------
    # B. POST /api/v1/rag/search (Protected)
    # -------------------------------------------------------------
    def test_rag_search_rejects_missing_token_401(self):
        """POST /api/v1/rag/search returns HTTP 401 when Authorization header is omitted."""
        resp = self.client.post("/api/v1/rag/search", json={"query": "Direct bus to T Nagar"})
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_rag_search_rejects_empty_bearer_401(self):
        """POST /api/v1/rag/search returns HTTP 401 when token string is empty."""
        resp = self.client.post(
            "/api/v1/rag/search",
            json={"query": "Direct bus to T Nagar"},
            headers={"Authorization": "Bearer "},
        )
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_rag_search_accepts_valid_authenticated_user_200(self):
        """POST /api/v1/rag/search returns HTTP 200 when authenticated."""
        app.dependency_overrides[get_current_user] = lambda: {
            "id": "11111111-2222-3333-4444-555555555555",
            "email": "rider@chennai.in",
            "role": "authenticated",
        }

        resp = self.client.post(
            "/api/v1/rag/search",
            json={"query": "Direct bus to T Nagar"},
            headers={"Authorization": "Bearer valid-mock-token"},
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = resp.json()
        self.assertEqual(data["query"], "Test")

    # -------------------------------------------------------------
    # C. POST /api/v1/chat/ask (Protected)
    # -------------------------------------------------------------
    def test_chat_ask_rejects_missing_token_401(self):
        """POST /api/v1/chat/ask returns HTTP 401 when Authorization header is omitted."""
        resp = self.client.post("/api/v1/chat/ask", json={"question": "Which bus to T Nagar?"})
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_chat_ask_rejects_invalid_token_401(self):
        """POST /api/v1/chat/ask returns HTTP 401 when token is invalid."""
        resp = self.client.post(
            "/api/v1/chat/ask",
            json={"question": "Which bus to T Nagar?"},
            headers={"Authorization": "Bearer fake.tampered.token"},
        )
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_chat_ask_accepts_valid_authenticated_user_200(self):
        """POST /api/v1/chat/ask returns HTTP 200 when authenticated."""
        app.dependency_overrides[get_current_user] = lambda: {
            "id": "11111111-2222-3333-4444-555555555555",
            "email": "rider@chennai.in",
            "role": "authenticated",
        }

        resp = self.client.post(
            "/api/v1/chat/ask",
            json={"question": "Which bus to T Nagar?"},
            headers={"Authorization": "Bearer valid-mock-token"},
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = resp.json()
        self.assertIn("answer", data)
        self.assertEqual(data["question"], "Test question")


if __name__ == "__main__":
    unittest.main()

