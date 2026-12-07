"""
Module: app.core.user_context
Purpose: Thread-safe, async-safe context variable for holding the verified, trusted
         RouteWise user identity across request lifecycles and MCP tool invocations.
         Prevents Insecure Direct Object Reference (IDOR) attacks where untrusted
         parameters attempt to impersonate or select another user's integration.
"""

from __future__ import annotations

import contextlib
from contextvars import ContextVar, Token
from typing import AsyncGenerator, Optional

# Context variable storing the verified RouteWise user UUID
_current_user_id: ContextVar[Optional[str]] = ContextVar("current_user_id", default=None)


def get_current_user_context() -> Optional[str]:
    """Returns the currently active, verified RouteWise user UUID, or None."""
    return _current_user_id.get()


def set_current_user_context(user_id: Optional[str]) -> Token:
    """Sets the active verified user UUID in context. Returns token for reset."""
    return _current_user_id.set(user_id)


def reset_current_user_context(token: Token) -> None:
    """Resets the user context to its previous state."""
    _current_user_id.reset(token)


@contextlib.asynccontextmanager
async def authenticated_user_scope(user_id: Optional[str]) -> AsyncGenerator[Optional[str], None]:
    """
    Async context manager binding a verified user UUID to the current execution context.
    Automatically cleans up upon exit.
    """
    token = set_current_user_context(user_id)
    try:
        yield user_id
    finally:
        reset_current_user_context(token)


def get_trusted_user_id(requested_user_id: Optional[str] = None) -> str:
    """
    Validates and resolves the trusted user ID for sensitive resource operations.

    Security Rules:
    1. If no authenticated user context exists, raises PermissionError.
    2. If an explicit requested_user_id is passed, it MUST strictly match the trusted context.
       Any attempt to supply a divergent user_id is rejected as an IDOR violation.
    3. Returns the verified user UUID.
    """
    context_user_id = get_current_user_context()
    if not context_user_id:
        raise PermissionError(
            "Access denied: No authenticated RouteWise user context is established. "
            "Operations cannot execute without verified user credentials."
        )

    if requested_user_id is not None and requested_user_id != context_user_id:
        raise PermissionError(
            f"Access denied: Security violation. Requested user identity '{requested_user_id}' "
            f"does not match authenticated user context '{context_user_id}'."
        )

    return context_user_id
