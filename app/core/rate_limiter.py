"""
Module: app.core.rate_limiter
Purpose: Lightweight in-memory sliding-window rate limiter for expensive AI endpoints
         (Chat / Ask and RAG / Search) to prevent quota exhaustion and cost spikes.

Limitations:
This implementation maintains an in-memory sliding window per process. In multi-instance
or multi-worker deployments (e.g. multiple Render instances or multi-worker Uvicorn),
each process maintains an independent window. For horizontally scaled distributed
clusters, a centralized cache (such as Redis) should be used.
"""

import time
from collections import defaultdict, deque
from typing import Dict, Optional
from fastapi import Depends, HTTPException, Request, status

from app.core.auth import get_current_user


class InMemoryRateLimiter:
    """
    Sliding-window rate limiter tracking requests per unique client key
    (authenticated user UUID or client IP).
    """

    def __init__(self, max_requests: int, window_seconds: int, resource_name: str = "AI"):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.resource_name = resource_name
        self._requests: Dict[str, deque] = defaultdict(deque)

    def _get_client_key(self, request: Request, user_id: Optional[str] = None) -> str:
        """Extracts a unique client identifier preferring authenticated user_id over client IP."""
        if user_id:
            return f"user:{user_id}"

        forwarded_for = request.headers.get("x-forwarded-for")
        if forwarded_for:
            client_ip = forwarded_for.split(",")[0].strip()
            return f"ip:{client_ip}"

        client_host = request.client.host if request.client else "unknown"
        return f"ip:{client_host}"

    def check_rate_limit(self, request: Request, user_id: Optional[str] = None) -> None:
        """
        Validates current client request count within the sliding window.
        Raises HTTPException 429 if the request quota is exceeded.
        """
        key = self._get_client_key(request, user_id)
        now = time.time()
        window_start = now - self.window_seconds

        timestamps = self._requests[key]

        # Evict timestamps older than the sliding window
        while timestamps and timestamps[0] < window_start:
            timestamps.popleft()

        if len(timestamps) >= self.max_requests:
            oldest_timestamp = timestamps[0]
            retry_after = max(1, int(oldest_timestamp + self.window_seconds - now) + 1)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    f"Too many requests to {self.resource_name}. "
                    f"Rate limit exceeded ({self.max_requests} requests per {self.window_seconds}s). "
                    f"Please try again in {retry_after} seconds."
                ),
                headers={"Retry-After": str(retry_after)},
            )

        timestamps.append(now)

    def reset(self) -> None:
        """Clears all stored rate limit records (primarily for testing)."""
        self._requests.clear()


# Pre-configured rate limiter singletons for expensive AI endpoints
chat_rate_limiter = InMemoryRateLimiter(
    max_requests=15,
    window_seconds=60,
    resource_name="Transit Chat Assistant",
)

rag_rate_limiter = InMemoryRateLimiter(
    max_requests=30,
    window_seconds=60,
    resource_name="RAG Semantic Search",
)


async def rate_limit_chat_dependency(
    request: Request,
    current_user: dict = Depends(get_current_user),
) -> None:
    """FastAPI dependency for chat endpoint rate limiting."""
    user_id = current_user.get("id") or current_user.get("user_id") or current_user.get("sub")
    chat_rate_limiter.check_rate_limit(request, user_id=str(user_id) if user_id else None)


async def rate_limit_rag_dependency(
    request: Request,
    current_user: dict = Depends(get_current_user),
) -> None:
    """FastAPI dependency for RAG search endpoint rate limiting."""
    user_id = current_user.get("id") or current_user.get("user_id") or current_user.get("sub")
    rag_rate_limiter.check_rate_limit(request, user_id=str(user_id) if user_id else None)
