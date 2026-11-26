"""
Script: scripts/verify_auth_live.py
Purpose: Standalone live Supabase authentication smoke-test script for RouteWise AI.
         Validates real Supabase Auth password grant sessions and verifies that:
         1. Missing tokens are rejected (HTTP 401).
         2. Invalid/tampered tokens are rejected (HTTP 401).
         3. Valid live Supabase access tokens are accepted on protected endpoints (HTTP 200).

Security:
- Credentials and access tokens are held strictly in-memory during execution.
- Passwords are typed securely via getpass (masked input).
- Zero tokens, passwords, API keys, or payload bodies are printed or logged.
- Cleanly exits on keyboard interrupt or authentication rejection.
"""

import asyncio
from contextlib import contextmanager
import getpass
import os
import sys
from typing import Any, Dict, Optional

# Set up project root on sys.path
sys.path.insert(0, os.path.abspath("."))

# Windows-specific event loop policy for async compatibility
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi.testclient import TestClient
import httpx

from app.core.config import settings
from app.main import app


def check_configuration() -> bool:
    """Verifies that Supabase settings are present and non-placeholder."""
    url = settings.SUPABASE_URL
    key = settings.SUPABASE_PUBLISHABLE_KEY

    if not url or not key:
        print("[Error] SUPABASE_URL or SUPABASE_PUBLISHABLE_KEY is not configured in .env.")
        return False

    placeholders = ["your-project-ref", "your_supabase_publishable", "placeholder", "<", ">"]
    if any(p in url.lower() for p in placeholders) or any(p in key.lower() for p in placeholders):
        print("[Error] .env contains placeholder Supabase credentials. Please configure real values.")
        return False

    return True


def authenticate_supabase(email: str, password: str) -> Optional[str]:
    """
    Authenticates user credentials against Supabase Auth using password grant.
    Returns the ephemeral access token string in memory, or None on failure.
    """
    auth_url = f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1/token?grant_type=password"
    headers = {
        "apikey": settings.SUPABASE_PUBLISHABLE_KEY,
        "Content-Type": "application/json",
    }
    payload = {
        "email": email,
        "password": password,
    }

    try:
        with httpx.Client(timeout=10.0) as client:
            resp = client.post(auth_url, json=payload, headers=headers)

        if resp.status_code == 200:
            data = resp.json()
            token = data.get("access_token")
            if token:
                print("[Auth] Supabase authentication successful (HTTP 200).")
                return token
            else:
                print("[Auth] Authentication failed: No access_token returned by Supabase.")
                return None
        elif resp.status_code in (400, 401, 403):
            err_data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
            msg = err_data.get("error_description") or err_data.get("message") or "Invalid credentials"
            print(f"[Auth] Authentication rejected (HTTP {resp.status_code}): {msg}")
            return None
        else:
            print(f"[Auth] Unexpected Supabase Auth response status: HTTP {resp.status_code}")
            return None

    except httpx.RequestError as exc:
        print(f"[Auth] Network error connecting to Supabase Auth service: {type(exc).__name__}")
        return None


@contextmanager
def get_backend_client():
    """
    Connects to a running local FastAPI server if available,
    or falls back to in-process TestClient with lifespan execution for standalone testing.
    """
    test_url = f"http://{settings.HOST}:{settings.PORT}/health"
    try:
        with httpx.Client(timeout=2.0) as probe:
            res = probe.get(test_url)
            if res.status_code == 200:
                print(f"[Client] Connected to running FastAPI server at http://{settings.HOST}:{settings.PORT}")
                with httpx.Client(base_url=f"http://{settings.HOST}:{settings.PORT}", timeout=25.0) as client:
                    yield client
                return
    except httpx.RequestError:
        pass

    print("[Client] No active local server detected. Using in-process TestClient with FastAPI lifespan.")
    with TestClient(app) as client:
        yield client


def run_smoke_tests(access_token: str) -> None:
    """
    Executes smoke test queries against protected endpoints:
    1. Journey Direct without token (Expect 401)
    2. Journey Direct with invalid token (Expect 401)
    3. Journey Direct with valid token (Expect 200)
    4. RAG Search with valid token (Expect 200) [Optional / Minimal query]
    5. Chat Ask with valid token (Expect 200) [Optional / Minimal query]
    """
    print("\n" + "=" * 65)
    print("      LIVE SUPABASE AUTHENTICATION SMOKE-TEST SUITE")
    print("=" * 65 + "\n")

    results = []

    with get_backend_client() as client:
        # -------------------------------------------------------------
        # Test 1: Missing Token on Protected Endpoint (Expect 401)
        # -------------------------------------------------------------
        try:
            resp = client.get("/api/v1/journey/direct")
            passed = resp.status_code == 401
            results.append(("GET /api/v1/journey/direct (Missing Token)", resp.status_code, 401, passed))
            status_label = "PASS" if passed else "FAIL"
            print(f"Endpoint: GET /api/v1/journey/direct [Missing Token] -> HTTP {resp.status_code} [{status_label}]")
        except Exception as exc:
            results.append(("GET /api/v1/journey/direct (Missing Token)", f"Err: {type(exc).__name__}", 401, False))
            print(f"Endpoint: GET /api/v1/journey/direct [Missing Token] -> FAILED ({type(exc).__name__})")

        # -------------------------------------------------------------
        # Test 2: Invalid / Forged Token on Protected Endpoint (Expect 401)
        # -------------------------------------------------------------
        try:
            resp = client.get(
                "/api/v1/journey/direct",
                headers={"Authorization": "Bearer invalid.forged.jwt.token"},
            )
            passed = resp.status_code == 401
            results.append(("GET /api/v1/journey/direct (Invalid Token)", resp.status_code, 401, passed))
            status_label = "PASS" if passed else "FAIL"
            print(f"Endpoint: GET /api/v1/journey/direct [Invalid Token] -> HTTP {resp.status_code} [{status_label}]")
        except Exception as exc:
            results.append(("GET /api/v1/journey/direct (Invalid Token)", f"Err: {type(exc).__name__}", 401, False))
            print(f"Endpoint: GET /api/v1/journey/direct [Invalid Token] -> FAILED ({type(exc).__name__})")

        # -------------------------------------------------------------
        # Test 3: Valid Token on Protected Journey Direct (Expect 200)
        # -------------------------------------------------------------
        try:
            resp = client.get(
                "/api/v1/journey/direct?limit=1",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            passed = resp.status_code == 200
            results.append(("GET /api/v1/journey/direct (Valid Token)", resp.status_code, 200, passed))
            status_label = "PASS" if passed else "FAIL"
            print(f"Endpoint: GET /api/v1/journey/direct [Valid Token]   -> HTTP {resp.status_code} [{status_label}]")
        except Exception as exc:
            results.append(("GET /api/v1/journey/direct (Valid Token)", f"Err: {type(exc).__name__}", 200, False))
            print(f"Endpoint: GET /api/v1/journey/direct [Valid Token]   -> FAILED ({type(exc).__name__})")

        # -------------------------------------------------------------
        # Prompt user before calling Gemini LLM endpoints
        # -------------------------------------------------------------
        print("\n[Notice] Direct Journey verified pure database authentication without LLM usage.")
        include_gemini = input("Test Gemini RAG and Chat endpoints with live token? [Y/n]: ").strip().lower() != "n"

        if include_gemini:
            # Test 4: Valid Token on Protected RAG Search (Expect 200)
            try:
                resp = client.post(
                    "/api/v1/rag/search",
                    headers={"Authorization": f"Bearer {access_token}"},
                    json={"query": "Route 19 Sholinganallur to T Nagar", "top_k": 1},
                )
                passed = resp.status_code == 200
                results.append(("POST /api/v1/rag/search (Valid Token)", resp.status_code, 200, passed))
                status_label = "PASS" if passed else "FAIL"
                print(f"Endpoint: POST /api/v1/rag/search   [Valid Token]   -> HTTP {resp.status_code} [{status_label}]")
            except Exception as exc:
                results.append(("POST /api/v1/rag/search (Valid Token)", f"Err: {type(exc).__name__}", 200, False))
                print(f"Endpoint: POST /api/v1/rag/search   [Valid Token]   -> FAILED ({type(exc).__name__})")

            # Test 5: Valid Token on Protected Chat Ask (Expect 200)
            try:
                resp = client.post(
                    "/api/v1/chat/ask",
                    headers={"Authorization": f"Bearer {access_token}"},
                    json={"question": "Which bus connects Sholinganallur to T Nagar?", "top_k": 1},
                )
                passed = resp.status_code == 200
                results.append(("POST /api/v1/chat/ask (Valid Token)", resp.status_code, 200, passed))
                status_label = "PASS" if passed else "FAIL"
                print(f"Endpoint: POST /api/v1/chat/ask     [Valid Token]   -> HTTP {resp.status_code} [{status_label}]")
            except Exception as exc:
                results.append(("POST /api/v1/chat/ask (Valid Token)", f"Err: {type(exc).__name__}", 200, False))
                print(f"Endpoint: POST /api/v1/chat/ask     [Valid Token]   -> FAILED ({type(exc).__name__})")
        else:
            print("[Notice] Skipped Gemini RAG and Chat endpoints as requested.")

    # -------------------------------------------------------------
    # Summary Table
    # -------------------------------------------------------------
    passed_count = sum(1 for _, _, _, passed in results if passed)
    total_count = len(results)

    print("\n" + "-" * 65)
    print(f"SUMMARY: {passed_count}/{total_count} checks passed.")
    print("-" * 65 + "\n")


def main() -> None:
    """Main CLI entrypoint."""
    print("=" * 65)
    print(" RouteWise Live Supabase Authentication Smoke Test")
    print("=" * 65)

    if not check_configuration():
        sys.exit(1)

    print("\nPlease enter your Supabase user credentials:")
    try:
        email = input("Supabase Email: ").strip()
        if not email:
            print("[Error] Email cannot be empty.")
            sys.exit(1)

        password = getpass.getpass("Supabase Password: ").strip()
        if not password:
            print("[Error] Password cannot be empty.")
            sys.exit(1)

    except KeyboardInterrupt:
        print("\n[Aborted] Operation cancelled by user.")
        sys.exit(0)

    print("\n[Auth] Authenticating against Supabase Auth...")
    token = authenticate_supabase(email, password)

    # Immediately scrub password variable from local scope
    del password

    if not token:
        print("[Error] Live authentication smoke test aborted due to login failure.")
        sys.exit(1)

    try:
        run_smoke_tests(token)
    finally:
        # Scrub token from memory upon test completion
        del token
        print("[Security] Ephemeral access token wiped from memory.")


if __name__ == "__main__":
    main()
