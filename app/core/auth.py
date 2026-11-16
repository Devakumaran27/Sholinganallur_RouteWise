"""
Module: app.core.auth
Purpose: Reusable FastAPI authentication dependency for Supabase Auth.
         Validates Supabase Bearer access tokens securely using:
         1. Supabase JWKS endpoint for modern asymmetric keys (RS256, ES256).
         2. Supabase Auth /auth/v1/user endpoint for legacy symmetric keys (HS256).
         Extracts the authenticated user UUID from the verified 'sub' claim.
"""

import asyncio
import logging
from typing import Any, Dict, Optional, Set
import uuid

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import httpx
import jwt
from jwt import PyJWKClient, PyJWKClientError
from jwt.exceptions import MissingRequiredClaimError

from app.core.config import settings

logger = logging.getLogger(__name__)

# FastAPI security scheme for Swagger / OpenAPI documentation
# auto_error=False allows us to provide custom, user-friendly 401 error messages
security = HTTPBearer(auto_error=False)

# Supported asymmetric signing algorithms for Supabase JWKS verification
ASYMMETRIC_ALGORITHMS: Set[str] = {
    "RS256", "RS384", "RS512",
    "ES256", "ES384", "ES512",
    "EdDSA",
}

# Supported symmetric algorithms (delegated to Supabase Auth user-verification endpoint)
SYMMETRIC_ALGORITHMS: Set[str] = {
    "HS256", "HS384", "HS512",
}

# Cached PyJWKClient instance to avoid recreating client on every request
_jwks_client: Optional[PyJWKClient] = None
_jwks_url: Optional[str] = None


def get_jwks_client() -> PyJWKClient:
    """
    Returns a cached PyJWKClient configured with the project's Supabase JWKS URL.
    The client automatically fetches and caches public signing keys for 1 hour.
    """
    global _jwks_client, _jwks_url

    supabase_url = settings.SUPABASE_URL or ""
    expected_url = f"{supabase_url.rstrip('/')}/auth/v1/.well-known/jwks.json"

    # Refresh client if Supabase URL changed or if not initialized yet
    if _jwks_client is None or _jwks_url != expected_url:
        _jwks_url = expected_url
        _jwks_client = PyJWKClient(
            expected_url,
            cache_jwk_set=True,
            lifespan=3600,  # Cache keys in memory for 1 hour
        )

    return _jwks_client


def _validate_user_uuid(raw_id: Any, claim_name: str = "sub") -> str:
    """
    Validates that a user identifier exists and is a valid UUID string.
    Raises HTTPException(401) if missing or malformed.
    """
    if not raw_id or not str(raw_id).strip():
        logger.warning("[Auth] Token rejected: missing '%s' claim.", claim_name)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Token is missing required user {claim_name} claim.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        parsed_uuid = uuid.UUID(str(raw_id).strip())
        return str(parsed_uuid)
    except (ValueError, TypeError, AttributeError):
        logger.warning("[Auth] Token rejected: '%s' is not a valid UUID: '%s'", claim_name, raw_id)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Token user {claim_name} claim is not a valid UUID.",
            headers={"WWW-Authenticate": "Bearer"},
        )


async def _verify_asymmetric_token(token: str, alg: str) -> Dict[str, Any]:
    """
    Verifies an asymmetrically signed JWT (e.g. RS256, ES256) using Supabase JWKS.

    Steps:
    1. Fetch public signing key from Supabase JWKS (.well-known/jwks.json).
    2. Validate cryptographic signature against the public key.
    3. Validate token expiration ('exp').
    4. Validate issuer ('iss') matches the project's Supabase Auth URL.
    5. Verify audience ('aud') is 'authenticated'.
    6. Extract user UUID from the verified 'sub' claim.
    """
    supabase_url = settings.SUPABASE_URL
    if not supabase_url:
        logger.error("[Auth] SUPABASE_URL is not configured.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Authentication service is not properly configured on server.",
        )

    expected_issuer = f"{supabase_url.rstrip('/')}/auth/v1"
    jwks_client = get_jwks_client()

    try:
        # Resolve signing key matching 'kid' in token header (non-blocking thread pool)
        signing_key = await asyncio.to_thread(jwks_client.get_signing_key_from_jwt, token)

        # Securely decode and verify signature, expiry, issuer, and audience
        payload = jwt.decode(
            token,
            signing_key.key,
            algorithms=[alg],
            issuer=expected_issuer,
            audience="authenticated",
            options={
                "verify_signature": True,
                "verify_exp": True,
                "verify_iss": True,
                "verify_aud": True,
            },
        )

        # Validate user UUID from verified subject (sub) claim
        user_id = _validate_user_uuid(payload.get("sub"), claim_name="sub")

        return {
            "id": user_id,
            "user_id": user_id,
            "email": payload.get("email"),
            "role": payload.get("role", "authenticated"),
            "claims": payload,
        }

    except jwt.ExpiredSignatureError:
        logger.warning("[Auth] Asymmetric token has expired.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication token has expired. Please sign in again.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except jwt.InvalidIssuerError as exc:
        logger.warning("[Auth] Asymmetric token invalid issuer: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token issuer.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except (jwt.InvalidAudienceError, MissingRequiredClaimError) as exc:
        logger.warning("[Auth] Asymmetric token audience validation failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing token audience. Expected 'authenticated'.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except jwt.InvalidSignatureError as exc:
        logger.warning("[Auth] Asymmetric token signature verification failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token signature.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except PyJWKClientError as exc:
        logger.warning("[Auth] JWKS signing key lookup failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unable to verify token signature with key provider.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except jwt.PyJWTError as exc:
        logger.warning("[Auth] JWT validation error: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token.",
            headers={"WWW-Authenticate": "Bearer"},
        )


async def _verify_symmetric_token_via_supabase(token: str) -> Dict[str, Any]:
    """
    Verifies a legacy symmetrically signed token (HS256) via Supabase Auth's
    supported user-verification endpoint (GET /auth/v1/user).

    Why this approach?
    In symmetric signing, verifying locally requires the project's secret JWT secret.
    To avoid exposing secret keys or service_role keys to the application server,
    we delegate verification to Supabase's secure Auth server using the public anon/publishable key.
    This also guarantees that revoked users or logged-out sessions are rejected.
    """
    supabase_url = settings.SUPABASE_URL
    publishable_key = settings.SUPABASE_PUBLISHABLE_KEY

    if not supabase_url:
        logger.error("[Auth] SUPABASE_URL is not configured.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Authentication service is not properly configured on server.",
        )

    endpoint = f"{supabase_url.rstrip('/')}/auth/v1/user"
    headers = {
        "Authorization": f"Bearer {token}",
        "apikey": publishable_key or "",
    }

    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            response = await client.get(endpoint, headers=headers)

        if response.status_code == status.HTTP_200_OK:
            user_data = response.json()

            # Enforce Supabase audience policy
            aud = user_data.get("aud")
            if aud != "authenticated":
                logger.warning("[Auth] Supabase /auth/v1/user returned invalid audience: '%s'", aud)
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid user audience. Expected 'authenticated'.",
                    headers={"WWW-Authenticate": "Bearer"},
                )

            # Validate user UUID from provider response
            user_id = _validate_user_uuid(user_data.get("id"), claim_name="id")

            return {
                "id": user_id,
                "user_id": user_id,
                "email": user_data.get("email"),
                "role": user_data.get("role", "authenticated"),
                "claims": user_data,
            }

        elif response.status_code in (
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ):
            logger.warning(
                "[Auth] Supabase /auth/v1/user rejected token with HTTP %s",
                response.status_code,
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid, expired, or revoked authentication token.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        else:
            logger.error(
                "[Auth] Supabase Auth unexpected status code: %s",
                response.status_code,
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Authentication service is temporarily unavailable.",
            )

    except httpx.RequestError as exc:
        logger.error("[Auth] Network error reaching Supabase Auth: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to contact authentication service. Please try again shortly.",
        )


async def verify_token(token: str) -> Dict[str, Any]:
    """
    Securely inspects and verifies a Supabase access token.

    Rules:
    - Never trusts a token just because it decodes.
    - Inspects unverified header to determine signing algorithm ('alg').
    - If asymmetric (RS256, ES256, etc.), verifies via Supabase JWKS.
    - If legacy symmetric (HS256), verifies via Supabase /auth/v1/user endpoint.
    - Disallows 'none' and unrecognized algorithms.
    """
    if not token or not token.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication token must not be empty.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # 1. Read unverified header to determine the token's algorithm
    try:
        unverified_header = jwt.get_unverified_header(token)
    except Exception as exc:
        logger.warning("[Auth] Token header parsing failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token structure. Token could not be parsed.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    alg = unverified_header.get("alg")

    # 2. Prevent insecure 'none' algorithm or missing algorithm attacks
    if not alg or alg.strip().lower() == "none":
        logger.warning("[Auth] Token rejected: algorithm is missing or 'none'.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unsigned or algorithm 'none' tokens are not allowed.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # 3. Route to the appropriate secure verification method
    if alg in ASYMMETRIC_ALGORITHMS:
        return await _verify_asymmetric_token(token, alg)
    elif alg in SYMMETRIC_ALGORITHMS:
        return await _verify_symmetric_token_via_supabase(token)
    else:
        logger.warning("[Auth] Unsupported signing algorithm: '%s'", alg)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Unsupported token signing algorithm: {alg}",
            headers={"WWW-Authenticate": "Bearer"},
        )


async def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> Dict[str, Any]:
    """
    FastAPI reusable dependency for endpoints requiring authentication.

    Usage:
        @router.get("/protected")
        async def protected_endpoint(user: dict = Depends(get_current_user)):
            return {"user_id": user["id"], "email": user["email"]}

    Returns:
        Dict with keys: 'id' (user UUID), 'user_id', 'email', 'role', 'claims'.
    Raises:
        HTTPException(401) if token is missing, invalid, or expired.
    """
    if not credentials or not credentials.credentials or not credentials.credentials.strip():
        logger.warning("[Auth] Missing or empty Bearer token in request.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required. Please provide a valid Bearer token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return await verify_token(credentials.credentials.strip())
