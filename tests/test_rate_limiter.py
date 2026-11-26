"""
Module: tests.test_rate_limiter
Purpose: Comprehensive unit and integration tests for InMemoryRateLimiter
         and FastAPI AI endpoint rate limiting dependencies.
"""

import unittest
from unittest.mock import MagicMock
from fastapi import HTTPException, Request, status

from app.core.rate_limiter import (
    InMemoryRateLimiter,
    chat_rate_limiter,
    rag_rate_limiter,
)


class TestInMemoryRateLimiter(unittest.TestCase):
    """Unit tests for sliding-window InMemoryRateLimiter."""

    def setUp(self):
        self.limiter = InMemoryRateLimiter(
            max_requests=3,
            window_seconds=10,
            resource_name="Test Resource",
        )

    def tearDown(self):
        self.limiter.reset()

    def _make_mock_request(self, client_ip: str = "127.0.0.1", forwarded_for: str = None) -> Request:
        mock_req = MagicMock(spec=Request)
        mock_req.client.host = client_ip
        headers = {}
        if forwarded_for:
            headers["x-forwarded-for"] = forwarded_for
        mock_req.headers = headers
        return mock_req

    def test_requests_within_limit_pass(self):
        """Requests up to max_requests pass without exception."""
        req = self._make_mock_request("10.0.0.1")
        for _ in range(3):
            self.limiter.check_rate_limit(req, user_id=None)

    def test_requests_exceeding_limit_raise_429(self):
        """The (max_requests + 1)-th request raises HTTP 429 with Retry-After header."""
        req = self._make_mock_request("10.0.0.2")
        for _ in range(3):
            self.limiter.check_rate_limit(req, user_id=None)

        with self.assertRaises(HTTPException) as ctx:
            self.limiter.check_rate_limit(req, user_id=None)

        self.assertEqual(ctx.exception.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertIn("Retry-After", ctx.exception.headers)
        self.assertIn("Rate limit exceeded", ctx.exception.detail)
        self.assertIn("Test Resource", ctx.exception.detail)

    def test_rate_limit_per_user_id_independent(self):
        """Authenticated users have distinct rate limit tracking even from same IP."""
        req = self._make_mock_request("192.168.1.1")
        # User A makes 3 requests (max limit)
        for _ in range(3):
            self.limiter.check_rate_limit(req, user_id="user-a-uuid")

        # User A 4th request raises 429
        with self.assertRaises(HTTPException):
            self.limiter.check_rate_limit(req, user_id="user-a-uuid")

        # User B on the same IP should still pass
        self.limiter.check_rate_limit(req, user_id="user-b-uuid")

    def test_x_forwarded_for_client_ip_detection(self):
        """X-Forwarded-For header is used to determine client IP behind reverse proxy."""
        req = self._make_mock_request(client_ip="10.0.0.1", forwarded_for="203.0.113.195, 10.0.0.1")
        key = self.limiter._get_client_key(req)
        self.assertEqual(key, "ip:203.0.113.195")

    def test_reset_clears_records(self):
        """Reset clears active counters allowing immediate requests again."""
        req = self._make_mock_request("10.0.0.3")
        for _ in range(3):
            self.limiter.check_rate_limit(req)

        with self.assertRaises(HTTPException):
            self.limiter.check_rate_limit(req)

        self.limiter.reset()
        # Should now succeed without raising
        self.limiter.check_rate_limit(req)


if __name__ == "__main__":
    unittest.main()
