"""
Module: app.services.crowd.calendarific_service
Purpose: Dedicated client service for the Calendarific API v2 with caching,
         bounded retries, exponential backoff, and robust error handling.
         Retrieves holidays and observances for India and Tamil Nadu.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, List, Optional, Tuple
import httpx

from app.core.config import settings
from app.schemas.crowd import HolidayItem

logger = logging.getLogger("uvicorn.error")

CALENDARIFIC_BASE_URL = "https://calendarific.com/api/v2/holidays"


class CalendarificAPIError(Exception):
    """Custom safe exception for Calendarific API errors without exposing credentials."""
    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class CalendarificCache:
    """Thread-safe in-memory cache with TTL eviction for Calendarific holiday responses."""

    def __init__(self, default_ttl_seconds: int = 86400):
        self._cache: Dict[str, Tuple[float, List[HolidayItem]]] = {}
        self._default_ttl = default_ttl_seconds
        self._lock = asyncio.Lock()

    def _make_key(self, country: str, location: str, year: int, holiday_type: Optional[str]) -> str:
        clean_country = (country or "IN").strip().upper()
        clean_location = (location or "in-tn").strip().lower()
        clean_type = (holiday_type or "all").strip().lower()
        return f"{clean_country}:{clean_location}:{year}:{clean_type}"

    async def get(self, country: str, location: str, year: int, holiday_type: Optional[str]) -> Optional[List[HolidayItem]]:
        key = self._make_key(country, location, year, holiday_type)
        async with self._lock:
            record = self._cache.get(key)
            if not record:
                return None
            expiry, data = record
            if time.time() > expiry:
                del self._cache[key]
                return None
            return data

    async def set(
        self,
        country: str,
        location: str,
        year: int,
        holiday_type: Optional[str],
        data: List[HolidayItem],
        ttl_seconds: Optional[int] = None,
    ) -> None:
        key = self._make_key(country, location, year, holiday_type)
        ttl = ttl_seconds if ttl_seconds is not None else self._default_ttl
        expiry = time.time() + ttl
        async with self._lock:
            self._cache[key] = (expiry, data)

    async def clear(self) -> None:
        async with self._lock:
            self._cache.clear()


# Module-level singleton cache
_holiday_cache = CalendarificCache(default_ttl_seconds=settings.CROWD_CACHE_TTL_SECONDS)


class CalendarificService:
    """
    Dedicated client for Calendarific API v2.
    Protects API quota via client-side caching and enforces bounded exponential backoff retries.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        cache: Optional[CalendarificCache] = None,
        timeout_seconds: float = 10.0,
        max_retries: int = 3,
    ):
        self._api_key = api_key or settings.CALENDARIFIC_API_KEY
        self._cache = cache or _holiday_cache
        self._timeout = timeout_seconds
        self._max_retries = max_retries

    @property
    def is_configured(self) -> bool:
        return bool(self._api_key and self._api_key.strip())

    async def get_holidays(
        self,
        year: int,
        country: str = "IN",
        location: str = "in-tn",
        holiday_type: Optional[str] = None,
        bypass_cache: bool = False,
    ) -> Tuple[List[HolidayItem], bool]:
        """
        Fetch holidays for a given country, location, and year.
        Checks cache first unless bypass_cache is True.

        Returns:
            Tuple of (List[HolidayItem], cached: bool)
        """
        country = country.strip().upper()
        location = location.strip().lower()

        # Check cache
        if not bypass_cache:
            cached_data = await self._cache.get(country, location, year, holiday_type)
            if cached_data is not None:
                logger.info(
                    "[Calendarific] Cache hit for %s:%s:%d (entries: %d)",
                    country,
                    location,
                    year,
                    len(cached_data),
                )
                return cached_data, True

        if not self.is_configured:
            logger.warning("[Calendarific] API key is not configured. Returning empty holiday list.")
            return [], False

        params: Dict[str, Any] = {
            "api_key": self._api_key,
            "country": country,
            "year": year,
            "location": location,
        }
        if holiday_type:
            params["type"] = holiday_type

        holidays = await self._fetch_with_retries(params)

        # Store in cache
        await self._cache.set(country, location, year, holiday_type, holidays)
        return holidays, False

    async def get_holidays_for_date(
        self,
        target_date: str,
        country: str = "IN",
        location: str = "in-tn",
    ) -> List[HolidayItem]:
        """
        Retrieve holidays that match a specific date string (YYYY-MM-DD).
        """
        parts = target_date.strip().split("-")
        if len(parts) != 3:
            raise ValueError(f"Invalid date format '{target_date}'. Expected YYYY-MM-DD.")
        year = int(parts[0])

        holidays, _ = await self.get_holidays(year=year, country=country, location=location)
        return [h for h in holidays if h.date == target_date]

    async def _fetch_with_retries(self, params: Dict[str, Any]) -> List[HolidayItem]:
        """
        Execute API request with bounded exponential backoff for transient errors.
        """
        last_exception: Optional[Exception] = None

        for attempt in range(1, self._max_retries + 1):
            try:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    response = await client.get(CALENDARIFIC_BASE_URL, params=params)

                # Status code evaluations
                if response.status_code == 200:
                    data = response.json()
                    return self._parse_calendarific_response(data)

                elif response.status_code == 429:
                    logger.warning("[Calendarific] Rate limit exceeded (HTTP 429).")
                    raise CalendarificAPIError("Calendarific API rate limit exceeded. Please try again later.", status_code=429)

                elif response.status_code in (401, 403):
                    logger.error("[Calendarific] Authentication failed (HTTP %d). Check CALENDARIFIC_API_KEY.", response.status_code)
                    raise CalendarificAPIError("Calendarific authentication failed. Please verify API key configuration.", status_code=response.status_code)

                elif response.status_code >= 500:
                    logger.warning(
                        "[Calendarific] Server error HTTP %d (attempt %d/%d).",
                        response.status_code,
                        attempt,
                        self._max_retries,
                    )
                    last_exception = CalendarificAPIError(
                        f"Calendarific service unavailable (HTTP {response.status_code}).",
                        status_code=response.status_code,
                    )

                else:
                    logger.error("[Calendarific] Unexpected HTTP %d: %s", response.status_code, response.text[:200])
                    raise CalendarificAPIError(f"Unexpected response from holiday service (HTTP {response.status_code}).", status_code=response.status_code)

            except (httpx.TimeoutException, httpx.NetworkError) as net_err:
                logger.warning(
                    "[Calendarific] Network/Timeout error on attempt %d/%d: %s",
                    attempt,
                    self._max_retries,
                    type(net_err).__name__,
                )
                last_exception = CalendarificAPIError(f"Network error connecting to holiday service: {type(net_err).__name__}")

            # Exponential backoff before next attempt
            if attempt < self._max_retries:
                backoff_time = 0.25 * (2 ** (attempt - 1))
                await asyncio.sleep(backoff_time)

        # Retries exhausted
        if last_exception:
            raise last_exception
        raise CalendarificAPIError("Calendarific request failed after maximum retries.")

    def _parse_calendarific_response(self, data: Dict[str, Any]) -> List[HolidayItem]:
        """
        Parse Calendarific JSON payload safely into List[HolidayItem].
        """
        meta = data.get("meta", {})
        code = meta.get("code")
        if code != 200:
            msg = meta.get("error_detail") or meta.get("error_type") or f"API error code {code}"
            logger.error("[Calendarific] Response meta code %s: %s", code, msg)
            raise CalendarificAPIError(f"Holiday API returned error: {msg}", status_code=code)

        raw_holidays = data.get("response", {}).get("holidays", [])
        parsed_items: List[HolidayItem] = []

        for item in raw_holidays:
            name = item.get("name") or "Unknown Holiday"
            description = item.get("description")

            # Extract date string
            date_dict = item.get("date", {})
            iso_date = date_dict.get("iso")
            if iso_date and len(iso_date) >= 10:
                clean_date = iso_date[:10]
            else:
                raw_datetime = date_dict.get("datetime", {})
                y = raw_datetime.get("year")
                m = raw_datetime.get("month")
                d = raw_datetime.get("day")
                if y and m and d:
                    clean_date = f"{y:04d}-{m:02d}-{d:02d}"
                else:
                    continue

            # Holiday types
            raw_type = item.get("type")
            types_list = [raw_type] if isinstance(raw_type, str) else (raw_type or [])

            locations = item.get("locations")
            states = item.get("states")

            parsed_items.append(
                HolidayItem(
                    name=name,
                    description=description,
                    country=item.get("country", {}).get("id") or "IN",
                    date=clean_date,
                    type=types_list,
                    locations=locations,
                    states=states if isinstance(states, list) else None,
                )
            )

        return parsed_items
