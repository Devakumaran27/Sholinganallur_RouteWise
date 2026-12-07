"""
Module: app.mcp.server
Purpose: Model Context Protocol (MCP) server for RouteWise Crowd Advisor.
         Exposes the four crowd intelligence tools (holidays, events, crowd risk, transit)
         as standard MCP tools using the official Python MCP SDK.
         Reuses existing domain services, enforces strict input validation,
         preserves deterministic crowd-risk computations, and prevents secret leakage.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from typing import Any, Dict, List, Optional
from pydantic import ValidationError

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.config import settings
from app.services.crowd.tools import (
    CalculateCrowdRiskInput,
    EventDetailsInput,
    TamilNaduHolidaysInput,
    TransitInformationInput,
    calculate_crowd_risk as base_calculate_crowd_risk,
    get_event_details as base_get_event_details,
    get_relevant_transit_information as base_get_relevant_transit_information,
    get_tamil_nadu_holidays as base_get_tamil_nadu_holidays,
)

logger = logging.getLogger("uvicorn.error")

SERVER_NAME = "routewise-crowd-advisor"
SERVER_VERSION = "1.0.0"


def _normalize_optional_str(val: Optional[str]) -> Optional[str]:
    """Normalize empty or whitespace-only string values to None for clean domain validation."""
    if val is None:
        return None
    trimmed = val.strip()
    return trimmed if trimmed else None


def _normalize_optional_month(val: Optional[int]) -> Optional[int]:
    """Normalize safe default month (0) or None to None for clean domain validation."""
    if val is None or val == 0:
        return None
    return val


def create_mcp_server(include_github_tools: bool = True) -> MCPServer:
    """
    Factory function that instantiates and registers tools on an official MCP Server.
    All tools reuse existing domain services and enforce Pydantic validation.
    """
    server = MCPServer(
        name=SERVER_NAME,
        version=SERVER_VERSION,
        instructions=(
            "RouteWise Crowd Advisor MCP Server provides verified public transit, "
            "holiday, festival event, and deterministic crowd-risk intelligence "
            "for the Chennai metropolitan area and Sholinganallur corridor."
        ),
    )

    # ==========================================================================
    # Tool 1: Tamil Nadu Holidays
    # ==========================================================================
    @server.tool(
        name="get_tamil_nadu_holidays",
        description="Retrieve official national and state holidays and observances for Tamil Nadu, India. Returns holiday names, dates, and classifications.",
    )
    async def get_tamil_nadu_holidays(
        year: int,
        month: int = 0,
    ) -> Dict[str, Any]:
        """Expose Tamil Nadu holiday intelligence via Calendarific API."""
        try:
            validated = TamilNaduHolidaysInput(
                year=year,
                month=_normalize_optional_month(month),
            )
        except ValidationError as val_err:
            return {
                "status": "error",
                "message": f"Invalid holiday parameters: {val_err.errors()[0]['msg']}",
                "holidays": [],
            }

        try:
            return await base_get_tamil_nadu_holidays.ainvoke(validated.model_dump())
        except Exception as exc:
            logger.error("[MCP:get_tamil_nadu_holidays] Execution failure: %s", exc)
            return {
                "status": "error",
                "message": "Failed to retrieve holidays from external provider. Safe fallback active.",
                "holidays": [],
            }

    # ==========================================================================
    # Tool 2: Event Details
    # ==========================================================================
    @server.tool(
        name="get_event_details",
        description="Retrieve festival, sporting, shopping, and corridor crowd events occurring on a given date in Chennai.",
    )
    async def get_event_details(
        date: str,
        location: str = "",
    ) -> Dict[str, Any]:
        """Expose curated Chennai event and gathering intelligence."""
        try:
            validated = EventDetailsInput(
                date=date,
                location=_normalize_optional_str(location),
            )
        except ValidationError as val_err:
            return {
                "status": "error",
                "message": f"Invalid event parameters: {val_err.errors()[0]['msg']}",
                "events": [],
            }

        try:
            return await base_get_event_details.ainvoke(validated.model_dump())
        except Exception as exc:
            logger.error("[MCP:get_event_details] Execution failure: %s", exc)
            return {
                "status": "error",
                "message": "Failed to retrieve event intelligence.",
                "events": [],
            }

    # ==========================================================================
    # Tool 3: Deterministic Crowd Risk Calculation
    # ==========================================================================
    @server.tool(
        name="calculate_crowd_risk",
        description="Deterministically calculate crowd risk for a specified date and transit corridor in Chennai. Returns risk category, score, factors, and precautions.",
    )
    async def calculate_crowd_risk(
        date: str,
        origin: str = "",
        destination: str = "",
        corridor: str = "",
    ) -> Dict[str, Any]:
        """Expose deterministic crowd risk assessment."""
        try:
            validated = CalculateCrowdRiskInput(
                date=date,
                origin=_normalize_optional_str(origin),
                destination=_normalize_optional_str(destination),
                corridor=_normalize_optional_str(corridor),
            )
        except ValidationError as val_err:
            return {
                "status": "error",
                "message": f"Invalid crowd risk parameters: {val_err.errors()[0]['msg']}",
                "assessment": None,
            }

        try:
            return await base_calculate_crowd_risk.ainvoke(validated.model_dump())
        except Exception as exc:
            logger.error("[MCP:calculate_crowd_risk] Execution failure: %s", exc)
            return {
                "status": "error",
                "message": "Failed to calculate deterministic crowd risk.",
                "assessment": None,
            }

    # ==========================================================================
    # Tool 4: Relevant Transit Information
    # ==========================================================================
    @server.tool(
        name="get_relevant_transit_information",
        description="Look up structured public transit services connecting key hubs in Chennai (e.g. Sholinganallur to T. Nagar). Uses RouteWise verified transit database.",
    )
    async def get_relevant_transit_information(
        origin: str = "",
        destination: str = "",
    ) -> Dict[str, Any]:
        """Expose verified transit services and direct corridor bus routes."""
        try:
            validated = TransitInformationInput(
                origin=_normalize_optional_str(origin),
                destination=_normalize_optional_str(destination),
            )
        except ValidationError as val_err:
            return {
                "status": "error",
                "message": f"Invalid transit parameters: {val_err.errors()[0]['msg']}",
            }

        try:
            return await base_get_relevant_transit_information.ainvoke(validated.model_dump())
        except Exception as exc:
            logger.error("[MCP:get_relevant_transit_information] Execution failure: %s", exc)
            return {
                "status": "error",
                "message": "Failed to look up transit information.",
            }

    # ==========================================================================
    # Register GitHub MCP Tools (Phase 7 Plugin Integration)
    # Optional plugin tools: only registered when GitHub integration modules are present.
    # ==========================================================================
    if include_github_tools:
        register_github_tools = None
        expected_missing_modules = {
            "app.mcp.github_tools",
            "app.core.user_context",
            "app.services.github_service",
        }
        try:
            from app.mcp.github_tools import (
                register_github_mcp_tools as register_github_tools
            )
        except ModuleNotFoundError as exc:
            if exc.name in expected_missing_modules:
                logger.info(
                    "[MCP] Optional GitHub integration tools not loaded "
                    "(expected dependency unavailable: %s).",
                    exc.name,
                )
            else:
                raise

        if register_github_tools is not None:
            register_github_tools(server)

    return server


# ==============================================================================
# MCP Bearer Token Authentication Middleware
# ==============================================================================

class MCPBearerAuthMiddleware:
    """
    ASGI middleware enforcing secure Bearer-token authentication for the
    MCP Streamable HTTP transport endpoint (/mcp).

    Features:
    - Validates token using constant-time comparison (secrets.compare_digest).
    - Intercepts all MCP requests (initialization, tool discovery, execution, streaming).
    - Rejects missing, invalid, or malformed tokens with HTTP 401 without exposing internal details.
    - Never leaks secret tokens or internal stack traces in responses.
    """

    def __init__(self, app: Optional[ASGIApp] = None, token: Optional[str] = None):
        self.app = app
        self._token = token

    @property
    def expected_token(self) -> Optional[str]:
        return self._token if self._token is not None else settings.ROUTEWISE_MCP_ACCESS_TOKEN

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        target_app = self.app or get_mcp_raw_app()

        if scope["type"] not in ("http", "websocket"):
            await target_app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        auth_bytes = headers.get(b"authorization")

        if not auth_bytes:
            response = JSONResponse(
                {
                    "error": "Unauthorized",
                    "detail": "Missing Authorization header. MCP access token required.",
                },
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return

        try:
            auth_str = auth_bytes.decode("utf-8").strip()
        except UnicodeDecodeError:
            response = JSONResponse(
                {
                    "error": "Unauthorized",
                    "detail": "Invalid Authorization header encoding.",
                },
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return

        parts = auth_str.split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
            response = JSONResponse(
                {
                    "error": "Unauthorized",
                    "detail": "Malformed Bearer token in Authorization header.",
                },
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return

        provided_token = parts[1].strip()
        expected = self.expected_token

        # Verify token using constant-time comparison to prevent timing attacks
        if not expected or not secrets.compare_digest(provided_token, expected):
            response = JSONResponse(
                {
                    "error": "Unauthorized",
                    "detail": "Invalid or unauthorized MCP access token.",
                },
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return

        # Token is authentic; resolve optional authenticated user context
        user_id: Optional[str] = None
        user_token_bytes = headers.get(b"x-routewise-user-token") or headers.get(b"x-user-authorization")
        if user_token_bytes:
            try:
                user_token_str = user_token_bytes.decode("utf-8").strip()
                if user_token_str.lower().startswith("bearer "):
                    user_token_str = user_token_str[7:].strip()
                from app.core.auth import verify_token
                verified_claims = await verify_token(user_token_str)
                user_id = verified_claims.get("id") or verified_claims.get("user_id")
            except Exception as exc:
                logger.warning("[MCP Auth] Invalid user context token supplied: %s", exc)
                response = JSONResponse(
                    {
                        "error": "Unauthorized",
                        "detail": "Invalid user authentication token provided in MCP request.",
                    },
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return

        # Proceed to target MCP transport within verified user scope
        from app.core.user_context import authenticated_user_scope
        async with authenticated_user_scope(user_id):
            await target_app(scope, receive, send)


# Global lazy singleton instances
_mcp_server_instance: Optional[MCPServer] = None
_mcp_raw_app_instance: Optional[Starlette] = None
_mcp_protected_app_instance: Optional[ASGIApp] = None


def get_mcp_server() -> MCPServer:
    """Returns the singleton in-process MCPServer instance."""
    global _mcp_server_instance
    if _mcp_server_instance is None:
        _mcp_server_instance = create_mcp_server()
    return _mcp_server_instance


def create_fresh_mcp_raw_app(server: Optional[MCPServer] = None) -> Starlette:
    """
    Creates and stores a fresh Starlette Streamable HTTP application for the MCP server.
    Ensures StreamableHTTPSessionManager can run cleanly across server and test lifespans.
    """
    global _mcp_raw_app_instance
    active_server = server or get_mcp_server()
    sec = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    raw_app = active_server.streamable_http_app(
        streamable_http_path="/",
        transport_security=sec,
    )

    # Keep the existing singleton reference reserved for the default server.
    # A separately supplied server gets its own app without replacing it.
    if server is None:
        _mcp_raw_app_instance = raw_app

    return raw_app


def get_mcp_raw_app(server: Optional[MCPServer] = None, force_new: bool = False) -> Starlette:
    """
    Returns the active Starlette Streamable HTTP application for the MCP server.
    Configured with DNS rebinding protection compatible with single-port Render deployments.
    """
    global _mcp_raw_app_instance

    # An explicit server always receives a separate application instance.
    if server is not None:
        return create_fresh_mcp_raw_app(server=server)

    if _mcp_raw_app_instance is None or force_new:
        return create_fresh_mcp_raw_app()

    return _mcp_raw_app_instance


def get_mcp_app(
    server: Optional[MCPServer] = None,
    token: Optional[str] = None,
    raw_app: Optional[Starlette] = None,
) -> ASGIApp:
    """
    Returns the authenticated ASGI application representing the MCP transport.
    Wraps the streamable HTTP transport with MCPBearerAuthMiddleware.
    Guarantees that initialization, tool discovery, tool execution, and subsequent
    requests are guarded by ROUTEWISE_MCP_ACCESS_TOKEN.
    """
    global _mcp_protected_app_instance
    if raw_app is not None:
        return MCPBearerAuthMiddleware(app=raw_app, token=token)

    if _mcp_protected_app_instance is None or server is not None or token is not None:
        protected_app = MCPBearerAuthMiddleware(app=None, token=token)
        if server is None and token is None:
            _mcp_protected_app_instance = protected_app
        return protected_app
    return _mcp_protected_app_instance


def run_stdio() -> None:
    """
    CLI entrypoint for running the MCP server over standard input/output (stdio).
    Compatible with local development and desktop MCP clients.
    """
    server = get_mcp_server()
    asyncio.run(server.run_stdio_async())


if __name__ == "__main__":
    run_stdio()
