"""
Module: app.services.github_service
Purpose: Hardened GitHub Integration Service for Sholinganallur_RouteWise.
         Implements:
         1. Stateless HMAC-SHA256 signed anti-CSRF state tokens (resilient across multi-worker & restarts).
         2. GitHub App user-to-server authorization alignment with minimum permissions.
         3. Encrypted multi-tenant credential storage with user isolation.
         4. Automatic token refresh when nearing expiration.
         5. Remote token revocation on user disconnect.
         6. Scoped read-only repository inspection (repos, files, branches, issues, PRs).
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
import secrets
import time
from typing import Any, Dict, List, Optional, Set, Tuple

import httpx
from fastapi import HTTPException, status

from app.core.config import settings
from app.core.crypto import decrypt_token, encrypt_token, mask_token
from app.db.pool import get_db_pool

logger = logging.getLogger("uvicorn.error")

GITHUB_API_BASE = "https://api.github.com"
GITHUB_OAUTH_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
GITHUB_OAUTH_TOKEN_URL = "https://github.com/login/oauth/access_token"

# State expiration in seconds (10 minutes)
STATE_EXPIRATION_SECONDS = 600

# Consumed nonces cache to prevent replay attacks
_consumed_nonces: Dict[str, float] = {}

# In-memory storage fallback for unit test and mock environments
_in_memory_integrations: Dict[str, Dict[str, Any]] = {}


def clear_memory_store() -> None:
    """Testing utility to reset in-memory nonces and integration records."""
    global _consumed_nonces, _in_memory_integrations
    _consumed_nonces.clear()
    _in_memory_integrations.clear()


def _get_oauth_signing_key() -> bytes:
    """
    Derives a secure signing key for anti-CSRF state HMAC tokens.
    Uses GITHUB_OAUTH_STATE_SECRET exclusively.
    In production (ENVIRONMENT=production):
    - Strictly requires dedicated GITHUB_OAUTH_STATE_SECRET (>= 16 characters).
    - Rejects missing, mock, or placeholder secrets.
    - Never falls back to SUPABASE_PUBLISHABLE_KEY or static development strings.
    - Never uses GITHUB_CLIENT_SECRET.
    - Raises RuntimeError if the required secret is missing or weak.

    In development / test environments:
    - Uses GITHUB_OAUTH_STATE_SECRET if provided, otherwise falls back to a deterministic local dev seed.
    """
    is_production = (getattr(settings, "ENVIRONMENT", "") or "").strip().lower() == "production"

    if is_production:
        secret = (getattr(settings, "GITHUB_OAUTH_STATE_SECRET", None) or "").strip()
        if not secret or secret in ("your_oauth_state_secret_here", "mock_oauth_state_secret") or len(secret) < 16:
            raise RuntimeError(
                "GITHUB_OAUTH_STATE_SECRET must be configured with at least 16 characters in production."
            )
        return hashlib.sha256(secret.encode("utf-8")).digest()

    secret = getattr(settings, "GITHUB_OAUTH_STATE_SECRET", None) or "routewise-development-oauth-state-secret"
    return hashlib.sha256(secret.encode("utf-8")).digest()


# ==============================================================================
# 1. Stateless Anti-CSRF OAuth State Management
# ==============================================================================

def generate_oauth_state(user_id: str) -> str:
    """
    Generates a cryptographically signed, timestamped, stateless anti-CSRF state token.
    Enables zero-downtime verification across multiple Uvicorn workers and process restarts.
    """
    _cleanup_consumed_nonces()
    signing_key = _get_oauth_signing_key()

    nonce = secrets.token_hex(16)
    exp = int(time.time()) + STATE_EXPIRATION_SECONDS

    payload_dict = {
        "sub": user_id,
        "exp": exp,
        "nonce": nonce,
    }
    payload_json = json.dumps(payload_dict, separators=(",", ":"))
    payload_b64 = base64.urlsafe_b64encode(payload_json.encode("utf-8")).decode("utf-8").rstrip("=")

    # Generate HMAC-SHA256 signature
    sig = hmac.new(signing_key, payload_b64.encode("utf-8"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("utf-8").rstrip("=")

    return f"{payload_b64}.{sig_b64}"


async def _consume_nonce_atomic(nonce: str, exp: int) -> bool:
    """
    Atomically attempts to consume a nonce in shared durable storage (PostgreSQL).
    Returns True if successfully consumed (single-use), False if already consumed (replay).
    In production (ENVIRONMENT=production):
    - Strictly requires durable PostgreSQL connection pool and table execution.
    - Fails closed (returns False) if database pool is unavailable or database query fails.
    - Never falls back to process-local in-memory tracking in production.

    In development / test environments:
    - Falls back to in-memory cache if database pool is unavailable.
    """
    is_production = (getattr(settings, "ENVIRONMENT", "") or "").strip().lower() == "production"

    pool = get_db_pool()
    if pool is not None:
        try:
            async with pool.connection() as conn:
                cursor = await conn.execute(
                    """
                    INSERT INTO public.oauth_consumed_nonces (nonce, expires_at)
                    VALUES (%s, to_timestamp(%s))
                    ON CONFLICT (nonce) DO NOTHING
                    RETURNING nonce;
                    """,
                    (nonce, exp),
                )
                row = await cursor.fetchone()
                return row is not None
        except Exception as exc:
            logger.warning("[GitHub OAuth] DB nonce check note (%s).", exc)
            if is_production:
                logger.error("[GitHub OAuth] Durable nonce consumption failed in production. Failing closed.")
                return False

    if is_production:
        logger.error(
            "[GitHub OAuth] Database connection pool unavailable for nonce consumption in production. Failing closed."
        )
        return False

    # In-memory fallback (development / test environments only)
    _cleanup_consumed_nonces()
    if nonce in _consumed_nonces:
        return False
    _consumed_nonces[nonce] = float(exp)
    return True


async def validate_oauth_state(state: str) -> Optional[str]:
    """
    Validates the anti-CSRF state token.
    1. Verifies HMAC-SHA256 signature.
    2. Enforces expiration timestamp.
    3. Atomically consumes nonce via durable storage to prevent replay attacks across workers.
    Returns the bound user_id on success, or None on verification failure.
    """
    if not state or "." not in state:
        logger.warning("[GitHub OAuth] Invalid state format.")
        return None

    parts = state.split(".", 1)
    if len(parts) != 2:
        return None

    payload_b64, provided_sig_b64 = parts

    # Recompute expected signature
    try:
        signing_key = _get_oauth_signing_key()
    except RuntimeError as exc:
        logger.error("[GitHub OAuth] State validation rejected: %s", exc)
        return None

    expected_sig = hmac.new(signing_key, payload_b64.encode("utf-8"), hashlib.sha256).digest()
    expected_sig_b64 = base64.urlsafe_b64encode(expected_sig).decode("utf-8").rstrip("=")

    if not secrets.compare_digest(provided_sig_b64, expected_sig_b64):
        logger.warning("[GitHub OAuth] State signature verification failed. Possible tampering.")
        return None

    try:
        # Restore padding if needed
        rem = len(payload_b64) % 4
        padded = payload_b64 + ("=" * (4 - rem) if rem else "")
        payload_bytes = base64.urlsafe_b64decode(padded)
        data = json.loads(payload_bytes.decode("utf-8"))
    except Exception as exc:
        logger.warning("[GitHub OAuth] Failed to decode state payload: %s", exc)
        return None

    exp = data.get("exp", 0)
    if time.time() > exp:
        logger.warning("[GitHub OAuth] State has expired.")
        return None

    nonce = data.get("nonce")
    if not nonce:
        logger.warning("[GitHub OAuth] State token missing nonce.")
        return None

    consumed = await _consume_nonce_atomic(nonce, exp)
    if not consumed:
        logger.warning("[GitHub OAuth] State replay detected: nonce already consumed.")
        return None

    return data.get("sub")


def _cleanup_consumed_nonces() -> None:
    """Prunes expired nonces from memory."""
    now = time.time()
    expired = [k for k, exp in _consumed_nonces.items() if exp < now]
    for k in expired:
        _consumed_nonces.pop(k, None)


# ==============================================================================
# 2. Encrypted Integration Repository
# ==============================================================================

class GitHubIntegrationRepository:
    """
    Multi-tenant repository for encrypted GitHub credentials.
    Uses PostgreSQL via connection pool when available; falls back to isolated
    in-memory storage during unit tests and local mock runs.
    """

    @staticmethod
    async def get_by_user_id(user_id: str) -> Optional[Dict[str, Any]]:
        pool = get_db_pool()
        if pool is not None:
            try:
                async with pool.connection() as conn:
                    cursor = await conn.execute(
                        """
                        SELECT id, user_id, github_user_id, github_username, github_avatar_url,
                               github_installation_id, encrypted_access_token, encrypted_refresh_token,
                               token_expires_at, scope, created_at, updated_at
                        FROM public.user_github_integrations
                        WHERE user_id = %s;
                        """,
                        (user_id,),
                    )
                    row = await cursor.fetchone()
                    if row:
                        return {
                            "id": str(row[0]),
                            "user_id": str(row[1]),
                            "github_user_id": row[2],
                            "github_username": row[3],
                            "github_avatar_url": row[4],
                            "github_installation_id": row[5],
                            "encrypted_access_token": row[6],
                            "encrypted_refresh_token": row[7],
                            "token_expires_at": row[8].isoformat() if row[8] else None,
                            "scope": row[9],
                            "created_at": row[10].isoformat() if row[10] else None,
                            "updated_at": row[11].isoformat() if row[11] else None,
                        }
            except Exception as exc:
                logger.warning("[GitHubRepo] PostgreSQL lookup error (%s), checking in-memory store.", exc)

        return _in_memory_integrations.get(user_id)

    @staticmethod
    async def save(
        user_id: str,
        github_user_id: int,
        github_username: str,
        github_avatar_url: Optional[str],
        github_installation_id: Optional[int],
        encrypted_access_token: str,
        encrypted_refresh_token: Optional[str] = None,
        token_expires_at: Optional[str] = None,
        scope: Optional[str] = None,
    ) -> Dict[str, Any]:
        record = {
            "id": f"gh-int-{user_id}",
            "user_id": user_id,
            "github_user_id": github_user_id,
            "github_username": github_username,
            "github_avatar_url": github_avatar_url,
            "github_installation_id": github_installation_id,
            "encrypted_access_token": encrypted_access_token,
            "encrypted_refresh_token": encrypted_refresh_token,
            "token_expires_at": token_expires_at,
            "scope": scope,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }

        pool = get_db_pool()
        if pool is not None:
            try:
                async with pool.connection() as conn:
                    await conn.execute(
                        """
                        INSERT INTO public.user_github_integrations (
                            user_id, github_user_id, github_username, github_avatar_url,
                            github_installation_id, encrypted_access_token, encrypted_refresh_token,
                            token_expires_at, scope, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                        ON CONFLICT (user_id) DO UPDATE SET
                            github_user_id = EXCLUDED.github_user_id,
                            github_username = EXCLUDED.github_username,
                            github_avatar_url = EXCLUDED.github_avatar_url,
                            github_installation_id = EXCLUDED.github_installation_id,
                            encrypted_access_token = EXCLUDED.encrypted_access_token,
                            encrypted_refresh_token = EXCLUDED.encrypted_refresh_token,
                            token_expires_at = EXCLUDED.token_expires_at,
                            scope = EXCLUDED.scope,
                            updated_at = NOW();
                        """,
                        (
                            user_id,
                            github_user_id,
                            github_username,
                            github_avatar_url,
                            github_installation_id,
                            encrypted_access_token,
                            encrypted_refresh_token,
                            token_expires_at,
                            scope,
                        ),
                    )
            except Exception as exc:
                logger.warning("[GitHubRepo] PostgreSQL insert error (%s), saving to in-memory store.", exc)

        _in_memory_integrations[user_id] = record
        return record

    @staticmethod
    async def delete_by_user_id(user_id: str) -> bool:
        deleted = False
        pool = get_db_pool()
        if pool is not None:
            try:
                async with pool.connection() as conn:
                    cursor = await conn.execute(
                        "DELETE FROM public.user_github_integrations WHERE user_id = %s;",
                        (user_id,),
                    )
                    deleted = cursor.rowcount > 0
            except Exception as exc:
                logger.warning("[GitHubRepo] PostgreSQL delete error (%s).", exc)

        if user_id in _in_memory_integrations:
            _in_memory_integrations.pop(user_id, None)
            deleted = True

        return deleted


# ==============================================================================
# 3. GitHub Service Implementation
# ==============================================================================

class GitHubService:
    """
    Service orchestrating GitHub App authorization, token lifecycle, automatic
    token renewal, revocation, and repository inspection.
    """

    def __init__(self, repo: type[GitHubIntegrationRepository] = GitHubIntegrationRepository):
        self.repo = repo

    def get_authorization_url(self, user_id: str) -> Tuple[str, str]:
        """
        Builds the GitHub App user authorization URL.
        When configured as a GitHub App (GITHUB_APP_SLUG or GITHUB_APP_ID set),
        permissions are controlled by the App settings (Contents, Issues, PRs, Metadata)
        without requiring broad OAuth scopes.
        """
        is_production = (getattr(settings, "ENVIRONMENT", "") or "").strip().lower() == "production"
        client_id = (settings.GITHUB_CLIENT_ID or "").strip()
        if is_production:
            if not client_id or client_id in ("mock_github_client_id", "your_github_client_id_here"):
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="GitHub OAuth credentials (GITHUB_CLIENT_ID) are not configured in production.",
                )
        else:
            client_id = client_id or "mock_github_client_id"

        callback_url = settings.GITHUB_CALLBACK_URL or "http://localhost:8000/api/v1/plugins/github/callback"
        state = generate_oauth_state(user_id)

        # For GitHub App, user-to-server tokens derive permissions from the App definition
        if settings.GITHUB_APP_ID or settings.GITHUB_APP_SLUG:
            auth_url = (
                f"{GITHUB_OAUTH_AUTHORIZE_URL}?"
                f"client_id={client_id}&"
                f"redirect_uri={callback_url}&"
                f"state={state}"
            )
        else:
            # Fallback for OAuth App with minimum required scopes
            scope = "repo,read:user"
            auth_url = (
                f"{GITHUB_OAUTH_AUTHORIZE_URL}?"
                f"client_id={client_id}&"
                f"redirect_uri={callback_url}&"
                f"scope={scope}&"
                f"state={state}"
            )

        return auth_url, state

    async def exchange_code_for_token(self, code: str) -> Dict[str, Any]:
        """
        Exchanges the authorization code for GitHub access credentials.
        """
        is_production = (getattr(settings, "ENVIRONMENT", "") or "").strip().lower() == "production"
        client_id = (settings.GITHUB_CLIENT_ID or "").strip()
        client_secret = (settings.GITHUB_CLIENT_SECRET or "").strip()
        if is_production:
            if not client_id or client_id in ("mock_github_client_id", "your_github_client_id_here") or \
               not client_secret or client_secret in ("mock_github_client_secret", "your_github_client_secret_here"):
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="GitHub OAuth credentials (CLIENT_ID / CLIENT_SECRET) are not configured in production.",
                )
        else:
            client_id = client_id or "mock_github_client_id"
            client_secret = client_secret or "mock_github_client_secret"

        callback_url = settings.GITHUB_CALLBACK_URL or "http://localhost:8000/api/v1/plugins/github/callback"

        payload = {
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "redirect_uri": callback_url,
        }
        headers = {"Accept": "application/json"}

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(GITHUB_OAUTH_TOKEN_URL, json=payload, headers=headers)

            if response.status_code != 200:
                logger.error("[GitHub OAuth] Token exchange error: HTTP %s", response.status_code)
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Failed to exchange authorization code with GitHub.",
                )

            data = response.json()
            if "error" in data:
                logger.error("[GitHub OAuth] GitHub returned OAuth error: %s", data.get("error_description"))
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"GitHub OAuth error: {data.get('error_description', data.get('error'))}",
                )

            return data

        except httpx.RequestError as exc:
            logger.error("[GitHub OAuth] Network failure during token exchange: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Network error communicating with GitHub authorization server.",
            )

    async def refresh_access_token(self, user_id: str, encrypted_refresh_token: str) -> str:
        """
        Uses the refresh token to obtain a fresh access token for the user.
        Updates the stored encrypted access and refresh tokens.
        """
        is_production = (getattr(settings, "ENVIRONMENT", "") or "").strip().lower() == "production"
        client_id = (settings.GITHUB_CLIENT_ID or "").strip()
        client_secret = (settings.GITHUB_CLIENT_SECRET or "").strip()
        if is_production:
            if not client_id or client_id in ("mock_github_client_id", "your_github_client_id_here") or \
               not client_secret or client_secret in ("mock_github_client_secret", "your_github_client_secret_here"):
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="GitHub OAuth credentials (CLIENT_ID / CLIENT_SECRET) are not configured in production.",
                )
        else:
            client_id = client_id or "mock_github_client_id"
            client_secret = client_secret or "mock_github_client_secret"

        try:
            refresh_token = decrypt_token(encrypted_refresh_token)
        except Exception as exc:
            logger.error("[GitHub Refresh] Failed to decrypt refresh token for %s: %s", user_id, exc)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid refresh token. Please reconnect GitHub.",
            )

        payload = {
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }
        headers = {"Accept": "application/json"}

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(GITHUB_OAUTH_TOKEN_URL, json=payload, headers=headers)

            if response.status_code != 200:
                logger.error("[GitHub Refresh] Failed to refresh token: HTTP %s", response.status_code)
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="GitHub token refresh failed. Please reconnect your account.",
                )

            data = response.json()
            new_access_token = data.get("access_token")
            new_refresh_token = data.get("refresh_token")
            expires_in = data.get("expires_in")

            if not new_access_token:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="GitHub did not return a new access token.",
                )

            expires_at = None
            if expires_in:
                expires_at = datetime.fromtimestamp(time.time() + int(expires_in), tz=timezone.utc).isoformat()

            existing = await self.repo.get_by_user_id(user_id) or {}
            await self.repo.save(
                user_id=user_id,
                github_user_id=existing.get("github_user_id", 0),
                github_username=existing.get("github_username", "unknown"),
                github_avatar_url=existing.get("github_avatar_url"),
                github_installation_id=existing.get("github_installation_id"),
                encrypted_access_token=encrypt_token(new_access_token),
                encrypted_refresh_token=encrypt_token(new_refresh_token) if new_refresh_token else encrypted_refresh_token,
                token_expires_at=expires_at,
                scope=data.get("scope", existing.get("scope")),
            )

            logger.info("[GitHub Refresh] Successfully refreshed token for user %s", user_id)
            return new_access_token

        except httpx.RequestError as exc:
            logger.error("[GitHub Refresh] Network error: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Network error refreshing GitHub credentials.",
            )

    async def get_github_user_profile(self, access_token: str) -> Dict[str, Any]:
        """Fetches the authenticated GitHub user profile."""
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "RouteWise-App",
        }

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(f"{GITHUB_API_BASE}/user", headers=headers)

            if response.status_code != 200:
                logger.error("[GitHub API] Failed to fetch user profile: HTTP %s", response.status_code)
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Failed to verify GitHub user profile with access token.",
                )

            return response.json()

        except httpx.RequestError as exc:
            logger.error("[GitHub API] Network failure fetching user profile: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Network error communicating with GitHub API.",
            )

    async def save_connection(
        self,
        user_id: str,
        token_data: Dict[str, Any],
        user_profile: Dict[str, Any],
        installation_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Encrypts credentials and persists integration record."""
        raw_token = token_data.get("access_token")
        if not raw_token:
            raise ValueError("Token data missing access_token.")

        encrypted_access_token = encrypt_token(raw_token)
        encrypted_refresh_token = (
            encrypt_token(token_data["refresh_token"])
            if token_data.get("refresh_token")
            else None
        )

        expires_at = None
        expires_in = token_data.get("expires_in")
        if expires_in:
            expires_at = datetime.fromtimestamp(time.time() + int(expires_in), tz=timezone.utc).isoformat()

        return await self.repo.save(
            user_id=user_id,
            github_user_id=user_profile.get("id", 0),
            github_username=user_profile.get("login", "unknown"),
            github_avatar_url=user_profile.get("avatar_url"),
            github_installation_id=installation_id,
            encrypted_access_token=encrypted_access_token,
            encrypted_refresh_token=encrypted_refresh_token,
            token_expires_at=expires_at,
            scope=token_data.get("scope"),
        )

    async def get_connection_status(self, user_id: str) -> Dict[str, Any]:
        """Retrieves public status without disclosing tokens."""
        record = await self.repo.get_by_user_id(user_id)
        if not record:
            return {"connected": False}

        return {
            "connected": True,
            "username": record.get("github_username"),
            "avatar_url": record.get("github_avatar_url"),
            "github_user_id": record.get("github_user_id"),
            "connected_at": record.get("created_at"),
            "scope": record.get("scope"),
        }

    async def disconnect(self, user_id: str) -> bool:
        """
        Revokes the remote token via GitHub API and deletes the local record.
        """
        record = await self.repo.get_by_user_id(user_id)
        if record and record.get("encrypted_access_token"):
            client_id = settings.GITHUB_CLIENT_ID
            client_secret = settings.GITHUB_CLIENT_SECRET
            if client_id and client_secret:
                try:
                    decrypted_token = decrypt_token(record["encrypted_access_token"])
                    auth_header = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
                    headers = {
                        "Authorization": f"Basic {auth_header}",
                        "Accept": "application/vnd.github+json",
                    }
                    async with httpx.AsyncClient(timeout=5.0) as client:
                        await client.request(
                            "DELETE",
                            f"{GITHUB_API_BASE}/applications/{client_id}/token",
                            headers=headers,
                            json={"access_token": decrypted_token},
                        )
                except Exception as exc:
                    logger.debug("[GitHub Disconnect] Remote revocation note: %s", exc)

        return await self.repo.delete_by_user_id(user_id)

    async def get_decrypted_token(self, user_id: str) -> str:
        """
        Securely retrieves and decrypts the user's access token.
        Automatically triggers token refresh if nearing expiration.
        """
        record = await self.repo.get_by_user_id(user_id)
        if not record or not record.get("encrypted_access_token"):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="GitHub account is not connected for this user.",
            )

        # Check token expiration
        expires_at_str = record.get("token_expires_at")
        refresh_token = record.get("encrypted_refresh_token")
        if expires_at_str and refresh_token:
            try:
                exp_dt = datetime.fromisoformat(expires_at_str.replace("Z", "+00:00"))
                # If expiring in less than 5 minutes or already expired
                if exp_dt.timestamp() < time.time() + 300:
                    logger.info("[GitHub Token] Token expiring soon for user %s. Initiating refresh.", user_id)
                    return await self.refresh_access_token(user_id, refresh_token)
            except Exception as parse_err:
                logger.warning("[GitHub Token] Could not parse expiration: %s", parse_err)

        try:
            return decrypt_token(record["encrypted_access_token"])
        except Exception as exc:
            logger.error("[GitHubService] Token decryption failed for user %s: %s", user_id, exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to decrypt GitHub credentials. Please reconnect your account.",
            )

    # ==========================================================================
    # 4. GitHub REST Operations (Scoped to User's Credential)
    # ==========================================================================

    async def _make_request(
        self,
        user_id: str,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
    ) -> Any:
        token = await self.get_decrypted_token(user_id)
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "RouteWise-App",
        }
        url = f"{GITHUB_API_BASE}{path}"

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.request(method, url, headers=headers, params=params)

            if response.status_code == 404:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Resource not found on GitHub: {path}",
                )
            elif response.status_code == 403:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="GitHub API rate limit exceeded or access forbidden.",
                )
            elif response.status_code == 401:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="GitHub authentication expired or revoked. Please reconnect.",
                )
            elif response.status_code >= 400:
                raise HTTPException(
                    status_code=response.status_code,
                    detail=f"GitHub API error: {response.text[:200]}",
                )

            return response.json()

        except httpx.RequestError as exc:
            logger.error("[GitHub API] Network request error (%s %s): %s", method, path, exc)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Unable to contact GitHub API.",
            )

    async def list_repositories(self, user_id: str) -> List[Dict[str, Any]]:
        """List accessible repositories for the user."""
        data = await self._make_request(user_id, "GET", "/user/repos", {"sort": "updated", "per_page": 50})
        if isinstance(data, list):
            return data
        return []

    async def get_repository_details(self, user_id: str, owner: str, repo: str) -> Dict[str, Any]:
        """Get details for a specific repository."""
        return await self._make_request(user_id, "GET", f"/repos/{owner}/{repo}")

    async def list_repository_files(
        self, user_id: str, owner: str, repo: str, path: str = ""
    ) -> List[Dict[str, Any]]:
        """List files and folders at a repository path."""
        clean_path = path.strip("/")
        endpoint = f"/repos/{owner}/{repo}/contents/{clean_path}" if clean_path else f"/repos/{owner}/{repo}/contents"
        data = await self._make_request(user_id, "GET", endpoint)
        if isinstance(data, list):
            return data
        elif isinstance(data, dict):
            return [data]
        return []

    async def read_file_contents(
        self, user_id: str, owner: str, repo: str, path: str, ref: Optional[str] = None
    ) -> Dict[str, Any]:
        """Read and decode file contents at a repository path."""
        clean_path = path.strip("/")
        params = {"ref": ref} if ref else None
        data = await self._make_request(user_id, "GET", f"/repos/{owner}/{repo}/contents/{clean_path}", params=params)

        # Attempt decoding if base64 encoded
        decoded_text = None
        if isinstance(data, dict) and data.get("encoding") == "base64" and data.get("content"):
            try:
                raw_bytes = base64.b64decode(data["content"].encode("utf-8"))
                decoded_text = raw_bytes.decode("utf-8", errors="replace")
            except Exception:
                decoded_text = None

        if isinstance(data, dict):
            data["decoded_text"] = decoded_text
        return data

    async def list_branches(self, user_id: str, owner: str, repo: str) -> List[Dict[str, Any]]:
        """List branches of a repository."""
        data = await self._make_request(user_id, "GET", f"/repos/{owner}/{repo}/branches")
        if isinstance(data, list):
            return data
        return []

    async def list_issues(
        self, user_id: str, owner: str, repo: str, state: str = "open"
    ) -> List[Dict[str, Any]]:
        """List issues for a repository."""
        data = await self._make_request(
            user_id, "GET", f"/repos/{owner}/{repo}/issues", {"state": state, "per_page": 30}
        )
        if isinstance(data, list):
            return [issue for issue in data if "pull_request" not in issue]
        return []

    async def list_pull_requests(
        self, user_id: str, owner: str, repo: str, state: str = "open"
    ) -> List[Dict[str, Any]]:
        """List pull requests for a repository."""
        data = await self._make_request(
            user_id, "GET", f"/repos/{owner}/{repo}/pulls", {"state": state, "per_page": 30}
        )
        if isinstance(data, list):
            return data
        return []


# Singleton service instance
github_service = GitHubService()
