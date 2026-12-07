"""
Module: tests/test_production_security_remediation.py
Purpose: Security test suite verifying Phase 4 Critical Security Remediation:
         1. SEC-01 — Strict GitHub Token Encryption (production fail-closed & dev fallback).
         2. SEC-02 — Dedicated GITHUB_OAUTH_STATE_SECRET (production enforcement & zero public seed fallbacks).
         3. SEC-03 — Rejection of Mock GitHub OAuth Credentials in production.
         4. SEC-04 — Production Configuration Validation in Settings.enforce_production_safety().
         5. SEC-05 — Liveness (/health/live) and Readiness (/health/ready) probes.
         6. SEC-06 — Strict OAuth Nonce Atomic Storage (production fail-closed on DB pool outage & dev memory fallback).
         7. Preserved in-process MCP and internal Crowd Advisor operation.
"""

import asyncio
import base64
import hashlib
import json
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from cryptography.fernet import Fernet
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings, settings
from app.core.crypto import (
    _get_fernet,
    clear_crypto_cache,
    decrypt_token,
    encrypt_token,
    generate_encryption_key,
)
from app.main import app
from app.mcp.server import get_mcp_server
from app.services.github_service import (
    _consume_nonce_atomic,
    _consumed_nonces,
    _get_oauth_signing_key,
    clear_memory_store,
    generate_oauth_state,
    github_service,
    validate_oauth_state,
)


class TestProductionSecurityRemediation(unittest.IsolatedAsyncioTestCase):
    """
    Automated security tests for Phase 4 remediation fixes.
    Verifies strict production fail-closed behavior, configuration gates, and development safety.
    """

    def setUp(self):
        self._orig_env = settings.ENVIRONMENT
        self._orig_enc_key = settings.GITHUB_TOKEN_ENCRYPTION_KEY
        self._orig_client_id = settings.GITHUB_CLIENT_ID
        self._orig_client_secret = settings.GITHUB_CLIENT_SECRET
        self._orig_oauth_secret = getattr(settings, "GITHUB_OAUTH_STATE_SECRET", None)
        self._orig_pub_key = settings.SUPABASE_PUBLISHABLE_KEY
        clear_crypto_cache()
        clear_memory_store()
        self.client = TestClient(app)

    def tearDown(self):
        settings.ENVIRONMENT = self._orig_env
        settings.GITHUB_TOKEN_ENCRYPTION_KEY = self._orig_enc_key
        settings.GITHUB_CLIENT_ID = self._orig_client_id
        settings.GITHUB_CLIENT_SECRET = self._orig_client_secret
        settings.GITHUB_OAUTH_STATE_SECRET = self._orig_oauth_secret
        settings.SUPABASE_PUBLISHABLE_KEY = self._orig_pub_key
        clear_crypto_cache()
        clear_memory_store()

    # --------------------------------------------------------------------------
    # 1. SEC-01: Production Encryption Key Missing or Invalid
    # --------------------------------------------------------------------------
    def test_production_encryption_key_missing_fails_closed(self):
        """In production, missing GITHUB_TOKEN_ENCRYPTION_KEY must raise RuntimeError."""
        settings.ENVIRONMENT = "production"
        settings.GITHUB_TOKEN_ENCRYPTION_KEY = None
        clear_crypto_cache()

        with self.assertRaises(RuntimeError) as ctx:
            _get_fernet()
        self.assertIn("GITHUB_TOKEN_ENCRYPTION_KEY must be configured", str(ctx.exception))

        settings.GITHUB_TOKEN_ENCRYPTION_KEY = "your_token_encryption_key_here"
        clear_crypto_cache()
        with self.assertRaises(RuntimeError) as ctx2:
            _get_fernet()
        self.assertIn("GITHUB_TOKEN_ENCRYPTION_KEY must be configured", str(ctx2.exception))

    def test_production_invalid_fernet_key_fails_closed(self):
        """In production, an invalid or non-Fernet key must raise RuntimeError."""
        settings.ENVIRONMENT = "production"
        settings.GITHUB_TOKEN_ENCRYPTION_KEY = "not-a-valid-fernet-key-not-base64"
        clear_crypto_cache()

        with self.assertRaises(RuntimeError) as ctx:
            _get_fernet()
        self.assertIn("Invalid GITHUB_TOKEN_ENCRYPTION_KEY in production", str(ctx.exception))

    # --------------------------------------------------------------------------
    # 2. SEC-02 & TASK 1: Dedicated GITHUB_OAUTH_STATE_SECRET Enforcement
    # --------------------------------------------------------------------------
    def test_production_oauth_state_secret_missing_fails_closed(self):
        """In production, missing, weak, or placeholder GITHUB_OAUTH_STATE_SECRET must raise RuntimeError."""
        settings.ENVIRONMENT = "production"
        settings.GITHUB_OAUTH_STATE_SECRET = None

        with self.assertRaises(RuntimeError) as ctx:
            _get_oauth_signing_key()
        self.assertIn("GITHUB_OAUTH_STATE_SECRET must be configured", str(ctx.exception))

        # generate_oauth_state must fail closed
        with self.assertRaises(RuntimeError):
            generate_oauth_state("user-12345")

        # Weak secret (< 16 chars) rejected
        settings.GITHUB_OAUTH_STATE_SECRET = "short_secret"
        with self.assertRaises(RuntimeError):
            _get_oauth_signing_key()

        # Placeholder secret rejected
        settings.GITHUB_OAUTH_STATE_SECRET = "your_oauth_state_secret_here"
        with self.assertRaises(RuntimeError):
            _get_oauth_signing_key()

    def test_public_key_fallback_rejected_in_production(self):
        """Production must NEVER fall back to SUPABASE_PUBLISHABLE_KEY for state signing or crypto."""
        settings.ENVIRONMENT = "production"
        settings.GITHUB_TOKEN_ENCRYPTION_KEY = None
        settings.GITHUB_OAUTH_STATE_SECRET = None
        settings.GITHUB_CLIENT_SECRET = None
        settings.SUPABASE_PUBLISHABLE_KEY = "sb_publishable_anon_key_public_12345"
        clear_crypto_cache()

        with self.assertRaises(RuntimeError):
            _get_fernet()

        with self.assertRaises(RuntimeError):
            _get_oauth_signing_key()

    async def test_valid_dedicated_oauth_state_signing_and_validation(self):
        """Valid dedicated GITHUB_OAUTH_STATE_SECRET produces verifiable states."""
        settings.ENVIRONMENT = "production"
        settings.GITHUB_OAUTH_STATE_SECRET = "strong_production_oauth_state_secret_32_chars!"

        with patch("app.services.github_service._consume_nonce_atomic", new=AsyncMock(return_value=True)):
            state = generate_oauth_state("user-prod-test-uuid")
            self.assertIn(".", state)

            validated_user = await validate_oauth_state(state)
            self.assertEqual(validated_user, "user-prod-test-uuid")

    async def test_expired_and_replayed_oauth_states_rejected(self):
        """Expired state and replayed state (already consumed nonce) are strictly rejected."""
        settings.ENVIRONMENT = "production"
        settings.GITHUB_OAUTH_STATE_SECRET = "strong_production_oauth_state_secret_32_chars!"

        # Replay test
        call_count = 0
        async def mock_consume(nonce, exp):
            nonlocal call_count
            call_count += 1
            return call_count == 1

        with patch("app.services.github_service._consume_nonce_atomic", side_effect=mock_consume):
            state = generate_oauth_state("user-replay-uuid")
            first_val = await validate_oauth_state(state)
            self.assertEqual(first_val, "user-replay-uuid")
            second_val = await validate_oauth_state(state)
            self.assertIsNone(second_val)

        # Expired test
        signing_key = _get_oauth_signing_key()
        expired_payload = {
            "sub": "user-expired-uuid",
            "exp": int(time.time()) - 100,
            "nonce": "expirednonce123456",
        }
        payload_b64 = base64.urlsafe_b64encode(json.dumps(expired_payload).encode()).decode().rstrip("=")
        import hmac
        real_sig = base64.urlsafe_b64encode(
            hmac.new(signing_key, payload_b64.encode(), hashlib.sha256).digest()
        ).decode().rstrip("=")
        expired_state = f"{payload_b64}.{real_sig}"

        self.assertIsNone(await validate_oauth_state(expired_state))

    # --------------------------------------------------------------------------
    # 3. SEC-03 & TASK 2: Rejection of Mock GitHub OAuth Credentials in Production
    # --------------------------------------------------------------------------
    def test_missing_github_oauth_credentials_in_production(self):
        """get_authorization_url raises controlled HTTPException(500) if GITHUB_CLIENT_ID is missing in prod."""
        settings.ENVIRONMENT = "production"
        settings.GITHUB_CLIENT_ID = None
        settings.GITHUB_OAUTH_STATE_SECRET = "strong_production_oauth_state_secret_32_chars!"

        with self.assertRaises(HTTPException) as ctx:
            github_service.get_authorization_url("user-prod-1")
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertIn("GITHUB_CLIENT_ID", ctx.exception.detail)

    async def test_mock_credentials_rejected_in_production(self):
        """Mock credentials are strictly rejected in production for token exchange and refresh."""
        settings.ENVIRONMENT = "production"
        settings.GITHUB_CLIENT_ID = "mock_github_client_id"
        settings.GITHUB_CLIENT_SECRET = "mock_github_client_secret"

        with self.assertRaises(HTTPException) as ctx1:
            await github_service.exchange_code_for_token("mock-code")
        self.assertEqual(ctx1.exception.status_code, 500)

        with self.assertRaises(HTTPException) as ctx2:
            await github_service.refresh_access_token("user-prod-1", "some_encrypted_token")
        self.assertEqual(ctx2.exception.status_code, 500)

    # --------------------------------------------------------------------------
    # 4. SEC-04 & TASK 3: Production Configuration Validation in Settings
    # --------------------------------------------------------------------------
    def test_production_configuration_validation_rules(self):
        """Verify enforce_production_safety rejects missing or invalid production settings."""
        # Missing valid DATABASE_URL
        with self.assertRaises(ValidationError) as ctx:
            Settings(
                ENVIRONMENT="production",
                DATABASE_URL="postgresql://postgres:your_password@db.your_project_ref.supabase.co:5432/postgres",
                GITHUB_TOKEN_ENCRYPTION_KEY=generate_encryption_key(),
                GITHUB_OAUTH_STATE_SECRET="a" * 32,
                ROUTEWISE_MCP_ACCESS_TOKEN="b" * 32,
                GEMINI_API_KEY="AIzaSyTestValidKey1234567890abcdef",
            )
        self.assertIn("DATABASE_URL", str(ctx.exception))

        # Missing GITHUB_TOKEN_ENCRYPTION_KEY
        with self.assertRaises(ValidationError) as ctx:
            Settings(
                ENVIRONMENT="production",
                DATABASE_URL="postgresql://realuser:realpass@db.prod.supabase.co:5432/postgres",
                GITHUB_TOKEN_ENCRYPTION_KEY=None,
                GITHUB_OAUTH_STATE_SECRET="a" * 32,
                ROUTEWISE_MCP_ACCESS_TOKEN="b" * 32,
                GEMINI_API_KEY="AIzaSyTestValidKey1234567890abcdef",
            )
        self.assertIn("GITHUB_TOKEN_ENCRYPTION_KEY", str(ctx.exception))

        # Weak ROUTEWISE_MCP_ACCESS_TOKEN (< 32 chars)
        with self.assertRaises(ValidationError) as ctx:
            Settings(
                ENVIRONMENT="production",
                DATABASE_URL="postgresql://realuser:realpass@db.prod.supabase.co:5432/postgres",
                GITHUB_TOKEN_ENCRYPTION_KEY=generate_encryption_key(),
                GITHUB_OAUTH_STATE_SECRET="a" * 32,
                ROUTEWISE_MCP_ACCESS_TOKEN="short_token",
                GEMINI_API_KEY="AIzaSyTestValidKey1234567890abcdef",
            )
        self.assertIn("ROUTEWISE_MCP_ACCESS_TOKEN", str(ctx.exception))

    def test_valid_alternative_llm_provider_configuration(self):
        """When Gemini is not in active providers, GEMINI_API_KEY is not enforced."""
        valid_fernet = generate_encryption_key()
        # Custom setup using Groq as primary and NVIDIA as fallback
        s = Settings(
            ENVIRONMENT="production",
            DATABASE_URL="postgresql://realuser:realpass@db.prod.supabase.co:5432/postgres",
            GITHUB_TOKEN_ENCRYPTION_KEY=valid_fernet,
            GITHUB_OAUTH_STATE_SECRET="a" * 32,
            ROUTEWISE_MCP_ACCESS_TOKEN="b" * 32,
            PRIMARY_LLM_PROVIDER="groq",
            FALLBACK_LLM_PROVIDERS="nvidia",
            CROWD_ADVISOR_PRIMARY_PROVIDER="nvidia",
            CROWD_ADVISOR_FALLBACK_PROVIDERS="groq",
            EMBEDDING_MODEL="gemini-embedding-001",
            GEMINI_API_KEY=None,  # Not required since Gemini is inactive in chat providers
            GITHUB_CLIENT_ID=None,  # GitHub disabled
            GITHUB_CLIENT_SECRET=None,
            GITHUB_APP_ID=None,
            GITHUB_APP_SLUG=None,
        )
        self.assertEqual(s.ENVIRONMENT, "production")
        self.assertFalse(s.DEBUG)

    # --------------------------------------------------------------------------
    # 5. SEC-05 & TASK 4: Liveness and Readiness Endpoints
    # --------------------------------------------------------------------------
    def test_liveness_probe_returns_200(self):
        """GET /health/live returns HTTP 200 alive."""
        response = self.client.get("/health/live")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "alive")

    def test_readiness_probe_returns_503_when_database_unavailable(self):
        """GET /health/ready returns HTTP 503 when pool is None or query fails."""
        with patch("app.main.get_db_pool", return_value=None):
            response = self.client.get("/health/ready")
            self.assertEqual(response.status_code, 503)
            data = response.json()
            self.assertEqual(data["status"], "not_ready")
            self.assertEqual(data["database"], "unavailable")

    def test_readiness_probe_returns_200_when_database_connected(self):
        """GET /health/ready returns HTTP 200 ready when pool executes SELECT 1."""
        mock_pool = MagicMock()
        mock_conn = AsyncMock()
        mock_conn.execute.return_value = None
        mock_pool.connection.return_value.__aenter__.return_value = mock_conn

        with patch("app.main.get_db_pool", return_value=mock_pool):
            response = self.client.get("/health/ready")
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual(data["status"], "ready")
            self.assertEqual(data["database"], "connected")

    # --------------------------------------------------------------------------
    # 6. SEC-06: Database Nonce Failure Causes Production Fail-Closed Behavior
    # --------------------------------------------------------------------------
    async def test_database_nonce_failure_causes_production_fail_closed(self):
        """In production, DB pool unavailability or query failure fails closed (returns False)."""
        settings.ENVIRONMENT = "production"

        with patch("app.services.github_service.get_db_pool", return_value=None):
            consumed = await _consume_nonce_atomic("test-nonce-pool-none", int(time.time()) + 300)
            self.assertFalse(consumed)
            self.assertNotIn("test-nonce-pool-none", _consumed_nonces)

        mock_pool = MagicMock()
        mock_conn = AsyncMock()
        mock_conn.execute.side_effect = RuntimeError("Database connection timed out")
        mock_pool.connection.return_value.__aenter__.return_value = mock_conn

        with patch("app.services.github_service.get_db_pool", return_value=mock_pool):
            consumed = await _consume_nonce_atomic("test-nonce-pool-exc", int(time.time()) + 300)
            self.assertFalse(consumed)
            self.assertNotIn("test-nonce-pool-exc", _consumed_nonces)

    # --------------------------------------------------------------------------
    # 7. Internal MCP & Development Compatibility
    # --------------------------------------------------------------------------
    def test_internal_crowd_advisor_mcp_still_works_in_process(self):
        """In-process MCPServer instance is accessible directly without HTTP Bearer token."""
        server = get_mcp_server()
        self.assertIsNotNone(server)
        tools = asyncio.run(server.list_tools())
        self.assertGreaterEqual(len(tools), 11)  # 4 transit crowd tools + 7 github tools

    async def test_development_behavior_remains_functional(self):
        """In development mode, safe local fallbacks continue to function without credentials."""
        settings.ENVIRONMENT = "development"
        settings.GITHUB_TOKEN_ENCRYPTION_KEY = None
        settings.GITHUB_CLIENT_SECRET = None
        settings.GITHUB_OAUTH_STATE_SECRET = None
        clear_crypto_cache()

        # Token encryption works in dev
        token = "gho_test_dev_token_12345"
        encrypted = encrypt_token(token)
        self.assertNotEqual(token, encrypted)
        self.assertEqual(decrypt_token(encrypted), token)

        # OAuth state generation and validation work in dev with in-memory fallback
        with patch("app.services.github_service.get_db_pool", return_value=None):
            state = generate_oauth_state("user-dev-local")
            self.assertEqual(await validate_oauth_state(state), "user-dev-local")
            self.assertIsNone(await validate_oauth_state(state))


if __name__ == "__main__":
    unittest.main()
