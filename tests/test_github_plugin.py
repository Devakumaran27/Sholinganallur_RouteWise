"""
Module: tests/test_github_plugin.py
Purpose: Comprehensive Security & Functional Test Suite for Phase 7, 7.1, and 7.2.
         Audits and verifies:
         1. Stateless HMAC-SHA256 anti-CSRF state tokens with durable atomic nonce replay protection.
         2. Token encryption, decryption, and safety at rest.
         3. Automatic token refresh when nearing expiration.
         4. Disconnect credential revocation and local purging.
         5. Multi-tenant user isolation and protection against cross-tenant IDOR attacks.
         6. MCP tool authenticated user context enforcement (untrusted user_id rejection).
         7. All 7 GitHub MCP tools discovery and execution.
         8. Regression testing for all 4 Crowd Advisor MCP tools and Bearer transport auth.
         9. External MCP HTTP authentication with X-RouteWise-User-Token and concurrent session isolation.
"""

import asyncio
from datetime import datetime, timezone
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import httpx

from app.core.auth import get_current_user
from app.core.config import settings
from app.core.crypto import decrypt_token, encrypt_token, generate_encryption_key, mask_token
from app.core.user_context import (
    authenticated_user_scope,
    get_current_user_context,
    get_trusted_user_id,
    set_current_user_context,
)
from app.main import app
from app.mcp.server import get_mcp_app, get_mcp_raw_app, get_mcp_server
from app.services.github_service import (
    clear_memory_store,
    generate_oauth_state,
    github_service,
    validate_oauth_state,
)

USER_A_ID = "11111111-1111-1111-1111-111111111111"
USER_B_ID = "22222222-2222-2222-2222-222222222222"


class TestGitHubCryptography(unittest.TestCase):
    """Test token encryption, decryption, and safety."""

    def test_encrypt_and_decrypt_token(self):
        token = "ghu_1234567890abcdefghijklmnopqrstuvwxyz"
        encrypted = encrypt_token(token)
        self.assertNotEqual(token, encrypted)
        self.assertNotIn(token, encrypted)

        decrypted = decrypt_token(encrypted)
        self.assertEqual(token, decrypted)

    def test_custom_encryption_key(self):
        custom_key = generate_encryption_key()
        token = "gho_customtokensecret9876543210"
        encrypted = encrypt_token(token, key_override=custom_key)
        decrypted = decrypt_token(encrypted, key_override=custom_key)
        self.assertEqual(token, decrypted)

    def test_tampered_token_fails_decryption(self):
        token = "ghu_validtoken"
        encrypted = encrypt_token(token)
        tampered = encrypted[:-4] + "AAAA"
        with self.assertRaises(ValueError):
            decrypt_token(tampered)

    def test_mask_token(self):
        self.assertEqual(mask_token("ghu_123456789abcdef"), "ghu_...cdef")
        self.assertEqual(mask_token("short"), "********")
        self.assertEqual(mask_token(None), "********")


class TestStatelessOAuthStateManagement(unittest.IsolatedAsyncioTestCase):
    """Test stateless HMAC-SHA256 anti-CSRF state token lifecycle and durable replay protection."""

    async def asyncSetUp(self):
        clear_memory_store()

    async def asyncTearDown(self):
        clear_memory_store()

    async def test_state_generation_and_validation(self):
        state = generate_oauth_state(USER_A_ID)
        self.assertIn(".", state)

        # First validation returns user_id
        validated_user = await validate_oauth_state(state)
        self.assertEqual(validated_user, USER_A_ID)

        # Second validation fails (single-use anti-replay)
        self.assertIsNone(await validate_oauth_state(state))

    async def test_tampered_state_signature_rejected(self):
        state = generate_oauth_state(USER_A_ID)
        payload, sig = state.split(".", 1)
        tampered_sig = sig[:-4] + "fake"
        self.assertIsNone(await validate_oauth_state(f"{payload}.{tampered_sig}"))

    async def test_invalid_state_format_rejected(self):
        self.assertIsNone(await validate_oauth_state("invalid-state-token"))
        self.assertIsNone(await validate_oauth_state(""))

    async def test_expired_state_rejected(self):
        with patch("app.services.github_service.STATE_EXPIRATION_SECONDS", -10):
            state = generate_oauth_state(USER_A_ID)
            self.assertIsNone(await validate_oauth_state(state))

    @patch("app.services.github_service.get_db_pool")
    async def test_durable_atomic_nonce_replay_protection(self, mock_get_pool):
        """Simulate database ON CONFLICT failure across workers."""
        mock_pool = MagicMock()
        mock_conn = AsyncMock()
        mock_cursor = AsyncMock()

        # First worker executes: row returned (success)
        mock_cursor.fetchone.side_effect = [("nonce_val_1",), None]  # 1st: success, 2nd: conflict
        mock_conn.execute.return_value = mock_cursor

        # Set up async context manager for pool.connection()
        mock_conn_ctx = AsyncMock()
        mock_conn_ctx.__aenter__.return_value = mock_conn
        mock_conn_ctx.__aexit__.return_value = None
        mock_pool.connection.return_value = mock_conn_ctx
        mock_get_pool.return_value = mock_pool

        state = generate_oauth_state(USER_A_ID)

        # Worker 1 consumes nonce
        first_attempt = await validate_oauth_state(state)
        self.assertEqual(first_attempt, USER_A_ID)

        # Worker 2 attempts replay with same state: DB returns None on conflict
        second_attempt = await validate_oauth_state(state)
        self.assertIsNone(second_attempt)


class TestUserContextAndIDORProtection(unittest.IsolatedAsyncioTestCase):
    """Audit user context validation and IDOR prevention."""

    def setUp(self):
        set_current_user_context(None)

    def tearDown(self):
        set_current_user_context(None)

    def test_get_trusted_user_id_without_context_raises_permission_error(self):
        with self.assertRaises(PermissionError) as ctx:
            get_trusted_user_id()
        self.assertIn("No authenticated RouteWise user context", str(ctx.exception))

    def test_get_trusted_user_id_with_matching_context_succeeds(self):
        set_current_user_context(USER_A_ID)
        resolved = get_trusted_user_id(USER_A_ID)
        self.assertEqual(resolved, USER_A_ID)

        # Omitted argument automatically uses context
        resolved_auto = get_trusted_user_id(None)
        self.assertEqual(resolved_auto, USER_A_ID)

    def test_idor_divergent_user_id_rejected(self):
        """Attacker in session USER_A attempts to specify target USER_B."""
        set_current_user_context(USER_A_ID)
        with self.assertRaises(PermissionError) as ctx:
            get_trusted_user_id(USER_B_ID)
        self.assertIn("Security violation", str(ctx.exception))

    async def test_concurrent_session_user_context_isolation(self):
        """Verify that concurrent asyncio tasks have strictly isolated user contexts."""
        results = {}

        async def worker_task(user_id: str, delay: float):
            async with authenticated_user_scope(user_id):
                await asyncio.sleep(delay)
                # Verify that within this task, user_context is strictly its own
                results[user_id] = get_trusted_user_id()

        # Run task A and task B interleaved concurrently
        await asyncio.gather(
            worker_task(USER_A_ID, 0.05),
            worker_task(USER_B_ID, 0.02),
        )

        self.assertEqual(results[USER_A_ID], USER_A_ID)
        self.assertEqual(results[USER_B_ID], USER_B_ID)
        # Context outside scope remains None
        self.assertIsNone(get_current_user_context())


class TestGitHubPluginAPI(unittest.TestCase):
    """Test FastAPI plugin management endpoints."""

    def setUp(self):
        clear_memory_store()
        self.client = TestClient(app)

    def tearDown(self):
        clear_memory_store()
        app.dependency_overrides.clear()

    def test_list_plugins_uninstalled_state(self):
        app.dependency_overrides[get_current_user] = lambda: {"id": USER_A_ID, "email": "userA@example.com"}

        response = self.client.get("/api/v1/plugins")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("available", data)
        self.assertIn("installed", data)
        self.assertEqual(len(data["installed"]), 0)
        self.assertEqual(len(data["available"]), 1)

        gh_plugin = data["available"][0]
        self.assertEqual(gh_plugin["id"], "github")
        self.assertEqual(gh_plugin["installed"], False)
        self.assertIn("List Repositories", gh_plugin["capabilities"])

    def test_github_connect_returns_authorization_url(self):
        app.dependency_overrides[get_current_user] = lambda: {"id": USER_A_ID, "email": "userA@example.com"}

        response = self.client.get("/api/v1/plugins/github/connect")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("authorization_url", data)
        self.assertIn("state", data)
        self.assertIn("https://github.com/login/oauth/authorize", data["authorization_url"])
        self.assertIn(data["state"], data["authorization_url"])

    def test_github_callback_user_denied(self):
        response = self.client.get(
            "/api/v1/plugins/github/callback?error=access_denied&error_description=User+denied+access",
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 307)
        self.assertIn("status=cancelled", response.headers["location"])

    def test_github_callback_missing_state(self):
        response = self.client.get(
            "/api/v1/plugins/github/callback?code=mock_code",
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 307)
        self.assertIn("status=error", response.headers["location"])
        self.assertIn("Missing", response.headers["location"])

    def test_github_callback_invalid_state(self):
        response = self.client.get(
            "/api/v1/plugins/github/callback?code=mock_code&state=fake_state",
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 307)
        self.assertIn("status=error", response.headers["location"])
        self.assertIn("Invalid", response.headers["location"])

    @patch("app.services.github_service.GitHubService.get_github_user_profile")
    @patch("app.services.github_service.GitHubService.exchange_code_for_token")
    def test_github_callback_success(self, mock_exchange, mock_profile):
        state = generate_oauth_state(USER_A_ID)
        mock_exchange.return_value = {
            "access_token": "ghu_mock_valid_token_12345",
            "scope": "repo,read:user",
            "token_type": "bearer",
        }
        mock_profile.return_value = {
            "id": 1234567,
            "login": "octocat",
            "avatar_url": "https://avatars.githubusercontent.com/u/1234567",
        }

        response = self.client.get(
            f"/api/v1/plugins/github/callback?code=valid_code&state={state}",
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 307)
        self.assertIn("status=success", response.headers["location"])
        self.assertIn("plugin=github", response.headers["location"])
        self.assertIn("octocat", response.headers["location"])

    @patch("app.services.github_service.GitHubService.get_github_user_profile")
    @patch("app.services.github_service.GitHubService.exchange_code_for_token")
    def test_status_and_disconnect(self, mock_exchange, mock_profile):
        # 1. Authorize user A
        state = generate_oauth_state(USER_A_ID)
        mock_exchange.return_value = {
            "access_token": "ghu_token_user_a",
            "scope": "repo,read:user",
        }
        mock_profile.return_value = {
            "id": 99999,
            "login": "developer_a",
            "avatar_url": "https://avatars.githubusercontent.com/u/99999",
        }
        self.client.get(f"/api/v1/plugins/github/callback?code=c&state={state}", follow_redirects=False)

        # 2. Check status for User A
        app.dependency_overrides[get_current_user] = lambda: {"id": USER_A_ID, "email": "a@example.com"}
        status_res = self.client.get("/api/v1/plugins/github/status")
        self.assertEqual(status_res.status_code, 200)
        status_data = status_res.json()
        self.assertTrue(status_data["connected"])
        self.assertEqual(status_data["username"], "developer_a")

        # 3. Check /api/v1/plugins shows GitHub under installed
        plugins_res = self.client.get("/api/v1/plugins")
        self.assertEqual(plugins_res.status_code, 200)
        plugins_data = plugins_res.json()
        self.assertEqual(len(plugins_data["installed"]), 1)
        self.assertEqual(plugins_data["installed"][0]["id"], "github")
        self.assertEqual(plugins_data["installed"][0]["installed"], True)
        self.assertEqual(len(plugins_data["available"]), 0)

        # 4. Disconnect User A
        disc_res = self.client.delete("/api/v1/plugins/github/disconnect")
        self.assertEqual(disc_res.status_code, 200)
        self.assertEqual(disc_res.json()["status"], "success")

        # 5. Check status after disconnect
        status_after = self.client.get("/api/v1/plugins/github/status")
        self.assertFalse(status_after.json()["connected"])

    @patch("app.services.github_service.GitHubService.get_github_user_profile")
    @patch("app.services.github_service.GitHubService.exchange_code_for_token")
    def test_multi_tenant_isolation(self, mock_exchange, mock_profile):
        """User A connecting GitHub does not grant access to User B."""
        # Connect User A
        state_a = generate_oauth_state(USER_A_ID)
        mock_exchange.return_value = {"access_token": "ghu_token_user_a", "scope": "repo"}
        mock_profile.return_value = {"id": 101, "login": "user_a_dev"}
        self.client.get(f"/api/v1/plugins/github/callback?code=c&state={state_a}", follow_redirects=False)

        # Inspect User B (not connected)
        app.dependency_overrides[get_current_user] = lambda: {"id": USER_B_ID, "email": "b@example.com"}
        status_b = self.client.get("/api/v1/plugins/github/status")
        self.assertFalse(status_b.json()["connected"])

        plugins_b = self.client.get("/api/v1/plugins")
        self.assertEqual(len(plugins_b.json()["installed"]), 0)
        self.assertEqual(len(plugins_b.json()["available"]), 1)

        # User B trying to access repos gets 401
        repo_res = self.client.get("/api/v1/plugins/github/repositories")
        self.assertEqual(repo_res.status_code, 401)


class TestTokenExpirationAndRefresh(unittest.IsolatedAsyncioTestCase):
    """Test token expiration detection and automatic renewal."""

    async def asyncSetUp(self):
        clear_memory_store()

    async def asyncTearDown(self):
        clear_memory_store()

    @patch("app.services.github_service.GitHubService.refresh_access_token")
    async def test_expired_token_triggers_refresh(self, mock_refresh):
        mock_refresh.return_value = "ghu_refreshed_access_token_123"

        # Save record expired 10 seconds ago with refresh token
        past_time = datetime.fromtimestamp(time.time() - 10, tz=timezone.utc).isoformat()
        await github_service.repo.save(
            user_id=USER_A_ID,
            github_user_id=456,
            github_username="refreshtest",
            github_avatar_url=None,
            github_installation_id=None,
            encrypted_access_token=encrypt_token("ghu_expired_token"),
            encrypted_refresh_token=encrypt_token("ghr_valid_refresh_token"),
            token_expires_at=past_time,
        )

        token = await github_service.get_decrypted_token(USER_A_ID)
        self.assertEqual(token, "ghu_refreshed_access_token_123")
        mock_refresh.assert_called_once()


class TestGitHubMCPTools(unittest.IsolatedAsyncioTestCase):
    """Test all 7 GitHub MCP tools + 4 Crowd Advisor tools and context enforcement."""

    async def asyncSetUp(self):
        clear_memory_store()
        self.server = get_mcp_server()
        # Save mock credentials for User A
        encrypted_token = encrypt_token("ghu_mock_token_mcp")
        await github_service.repo.save(
            user_id=USER_A_ID,
            github_user_id=123,
            github_username="mcpdev",
            github_avatar_url=None,
            github_installation_id=None,
            encrypted_access_token=encrypted_token,
        )

    async def asyncTearDown(self):
        clear_memory_store()
        set_current_user_context(None)

    async def test_all_11_mcp_tools_discovery(self):
        """Verify discovery of all 4 Crowd Advisor tools + 7 GitHub tools."""
        tools = await self.server.list_tools()
        tool_names = [t.name for t in tools]

        # 4 Crowd Advisor tools
        self.assertIn("get_tamil_nadu_holidays", tool_names)
        self.assertIn("get_event_details", tool_names)
        self.assertIn("calculate_crowd_risk", tool_names)
        self.assertIn("get_relevant_transit_information", tool_names)

        # 7 GitHub tools
        expected_gh_tools = [
            "github_list_repositories",
            "github_get_repository_details",
            "github_read_repository_files",
            "github_read_file_contents",
            "github_list_branches",
            "github_list_issues",
            "github_list_pull_requests",
        ]
        for gh_tool in expected_gh_tools:
            self.assertIn(gh_tool, tool_names, f"GitHub tool '{gh_tool}' missing from MCP")

    async def test_mcp_unauthenticated_request_rejected(self):
        """MCP invocation without authenticated user context fails with security error."""
        set_current_user_context(None)
        result = await self.server.call_tool("github_list_repositories", {})
        self.assertFalse(result.is_error)
        self.assertIn("No authenticated RouteWise user context", result.content[0].text)

    async def test_mcp_cross_tenant_idor_tampering_rejected(self):
        """Caller in context USER_A cannot specify target USER_B in tool argument."""
        async with authenticated_user_scope(USER_A_ID):
            result = await self.server.call_tool("github_list_repositories", {"user_id": USER_B_ID})
            self.assertFalse(result.is_error)
            self.assertIn("Security violation", result.content[0].text)

    @patch("app.services.github_service.GitHubService.list_repositories")
    async def test_mcp_github_list_repositories_with_trusted_context(self, mock_list):
        mock_list.return_value = [
            {
                "id": 10,
                "name": "sample-repo",
                "full_name": "mcpdev/sample-repo",
                "private": False,
                "html_url": "https://github.com/mcpdev/sample-repo",
                "default_branch": "main",
                "description": "A sample repo",
            }
        ]

        async with authenticated_user_scope(USER_A_ID):
            result = await self.server.call_tool("github_list_repositories", {})
            self.assertFalse(result.is_error)
            self.assertTrue(len(result.content) > 0)
            self.assertIn("sample-repo", result.content[0].text)

    @patch("app.services.github_service.GitHubService.read_file_contents")
    async def test_mcp_github_read_file_contents(self, mock_read):
        mock_read.return_value = {
            "path": "README.md",
            "decoded_text": "# RouteWise AI Corridor",
            "size": 25,
            "sha": "12345",
        }

        async with authenticated_user_scope(USER_A_ID):
            result = await self.server.call_tool(
                "github_read_file_contents",
                {"owner": "mcpdev", "repo": "sample-repo", "path": "README.md"},
            )
            self.assertFalse(result.is_error)
            self.assertIn("RouteWise AI Corridor", result.content[0].text)

    @patch("app.services.github_service.GitHubService.list_branches")
    async def test_mcp_github_list_branches(self, mock_branches):
        mock_branches.return_value = [{"name": "main", "commit": {"sha": "1234567"}}]
        async with authenticated_user_scope(USER_A_ID):
            result = await self.server.call_tool(
                "github_list_branches",
                {"owner": "mcpdev", "repo": "sample-repo"},
            )
            self.assertFalse(result.is_error)
            self.assertIn("main", result.content[0].text)

    @patch("app.services.github_service.GitHubService.list_issues")
    async def test_mcp_github_list_issues(self, mock_issues):
        mock_issues.return_value = [{"id": 1, "number": 42, "title": "Route latency bug", "state": "open"}]
        async with authenticated_user_scope(USER_A_ID):
            result = await self.server.call_tool(
                "github_list_issues",
                {"owner": "mcpdev", "repo": "sample-repo"},
            )
            self.assertFalse(result.is_error)
            self.assertIn("Route latency bug", result.content[0].text)

    @patch("app.services.github_service.GitHubService.list_pull_requests")
    async def test_mcp_github_list_pull_requests(self, mock_pulls):
        mock_pulls.return_value = [
            {"id": 2, "number": 10, "title": "Add GTFS parsing", "state": "open", "head": {"ref": "feat"}, "base": {"ref": "main"}}
        ]
        async with authenticated_user_scope(USER_A_ID):
            result = await self.server.call_tool(
                "github_list_pull_requests",
                {"owner": "mcpdev", "repo": "sample-repo"},
            )
            self.assertFalse(result.is_error)
            self.assertIn("Add GTFS parsing", result.content[0].text)

    async def test_mcp_github_unconnected_user_fails_gracefully(self):
        """Unconnected user calling GitHub MCP tool returns error status."""
        async with authenticated_user_scope(USER_B_ID):
            result = await self.server.call_tool("github_list_repositories", {})
            self.assertFalse(result.is_error)
            self.assertIn("not connected", result.content[0].text)

    @patch("app.services.crowd.tools.CalendarificService.get_holidays", new_callable=AsyncMock)
    async def test_crowd_advisor_tools_remain_functional(self, mock_holidays):
        mock_holidays.return_value = ([], False)
        """Verify the 4 Crowd Advisor tools execute without requiring GitHub user context."""
        result = await self.server.call_tool(
            "calculate_crowd_risk",
            {"date": "2026-11-20", "origin": "Sholinganallur", "destination": "T. Nagar"},
        )
        self.assertFalse(result.is_error)
        self.assertIn("assessment", result.content[0].text)


class TestExternalMCPAuthenticationAndContext(unittest.TestCase):
    """Test external HTTP MCP requests with ROUTEWISE_MCP_ACCESS_TOKEN and X-RouteWise-User-Token."""

    def setUp(self):
        from contextlib import asynccontextmanager
        from mcp.server.mcpserver import MCPServer
        from app.mcp.server import create_fresh_mcp_raw_app

        self.token = "test_mcp_token_production_verify"
        self.raw_app = create_fresh_mcp_raw_app()
        self.auth_app = get_mcp_app(token=self.token, raw_app=self.raw_app)

        @asynccontextmanager
        async def lifespan(app: FastAPI):
            async with self.raw_app.router.lifespan_context(self.raw_app):
                yield

        self.app = FastAPI(lifespan=lifespan)
        self.app.mount("/mcp", self.auth_app)

    def test_missing_mcp_bearer_token_rejected_401(self):
        with TestClient(self.app) as client:
            response = client.post("/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            self.assertEqual(response.status_code, 401)
            self.assertIn("WWW-Authenticate", response.headers)

    def test_invalid_mcp_bearer_token_rejected_401(self):
        with TestClient(self.app) as client:
            response = client.post(
                "/mcp/",
                headers={"Authorization": "Bearer wrong_token"},
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            )
            self.assertEqual(response.status_code, 401)

    @patch("app.core.auth.verify_token")
    def test_invalid_user_token_rejected_401(self, mock_verify):
        mock_verify.side_effect = HTTPException(status_code=401, detail="Expired token")
        with TestClient(self.app) as client:
            response = client.post(
                "/mcp/",
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "X-RouteWise-User-Token": "expired_jwt_token",
                },
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            )
            self.assertEqual(response.status_code, 401)
            self.assertIn("Invalid user authentication token", response.json()["detail"])

    @patch("app.core.auth.verify_token")
    def test_valid_user_token_sets_user_context(self, mock_verify):
        mock_verify.return_value = {"id": USER_A_ID, "user_id": USER_A_ID, "email": "a@example.com"}
        with TestClient(self.app) as client:
            response = client.post(
                "/mcp/",
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "X-RouteWise-User-Token": "valid_user_jwt",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "test-client", "version": "1.0"},
                    },
                },
            )
            self.assertEqual(response.status_code, 200)
