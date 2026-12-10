from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from math import isfinite
from numbers import Integral, Real
from typing import Generic, Literal, TypeVar

__all__ = [
    "AUTH_MISSING",
    "CACHE_MISSING",
    "CACHE_STALE",
    "EMPTY_RESPONSE",
    "INVALID_ARGUMENT",
    "MISSING_COLUMNS",
    "PERMISSION_DENIED",
    "RATE_LIMITED",
    "REMOTE_DISCONNECTED",
    "SCHEMA_CHANGED",
    "SHANGHAI_TZ",
    "SOURCE_STALE",
    "TIMEOUT",
    "UNKNOWN_ERROR",
    "MarketDataError",
    "MarketDataErrorCode",
    "MarketDataResult",
    "MarketDataStatus",
    "ProviderTransportError",
    "compact_date",
    "months_after",
    "now",
    "positive_finite",
]

T = TypeVar("T")

# China has no DST; a fixed offset avoids a tzdata dependency on Windows.
SHANGHAI_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")

MarketDataStatus = Literal["ok", "degraded", "failed"]

REMOTE_DISCONNECTED = "REMOTE_DISCONNECTED"
TIMEOUT = "TIMEOUT"
RATE_LIMITED = "RATE_LIMITED"
EMPTY_RESPONSE = "EMPTY_RESPONSE"
SCHEMA_CHANGED = "SCHEMA_CHANGED"
MISSING_COLUMNS = "MISSING_COLUMNS"
SOURCE_STALE = "SOURCE_STALE"
UNKNOWN_ERROR = "UNKNOWN_ERROR"
AUTH_MISSING = "AUTH_MISSING"
PERMISSION_DENIED = "PERMISSION_DENIED"
INVALID_ARGUMENT = "INVALID_ARGUMENT"
CACHE_MISSING = "CACHE_MISSING"
CACHE_STALE = "CACHE_STALE"

MarketDataErrorCode = Literal[
    "REMOTE_DISCONNECTED",
    "TIMEOUT",
    "RATE_LIMITED",
    "EMPTY_RESPONSE",
    "SCHEMA_CHANGED",
    "MISSING_COLUMNS",
    "SOURCE_STALE",
    "UNKNOWN_ERROR",
    "AUTH_MISSING",
    "PERMISSION_DENIED",
    "INVALID_ARGUMENT",
    "CACHE_MISSING",
    "CACHE_STALE",
]


class ProviderTransportError(RuntimeError):
    """An external data provider failed to complete a request."""


class MarketDataError(ProviderTransportError):
    """A market data request could not supply the required observation."""


def compact_date(day: date) -> str:
    """Format a market date as YYYYMMDD."""
    return day.strftime("%Y%m%d")


def months_after(day: str | date, months: int) -> str:
    """Shift a market date by calendar months, clamping to the last day of the month."""
    if isinstance(day, str):
        day = datetime.strptime(day, "%Y%m%d").date()
    years, month_index = divmod(day.month - 1 + months, 12)
    year, month = day.year + years, month_index + 1
    return compact_date(date(year, month, min(day.day, monthrange(year, month)[1])))


def positive_finite(value: object) -> bool:
    """Whether a numeric market observation is finite and strictly positive.

    Reject booleans and non-numeric inputs before calling math.isfinite.
    """
    if isinstance(value, Decimal):
        return value.is_finite() and value > 0
    if isinstance(value, Integral):
        return not isinstance(value, bool) and bool(value > 0)
    return isinstance(value, Real) and isfinite(value) and bool(value > 0)


@dataclass(frozen=True)
class MarketDataResult(Generic[T]):
    value: T | None
    status: MarketDataStatus
    source: str
    fetched_at: str
    fallback_source: str | None = None
    fallback_reason: str | None = None
    error_code: MarketDataErrorCode | None = None
    error_message: str | None = None
    freshness_days: int | None = None
    adjusted: str = "none"
    volume_unit: str = "unknown"
    source_as_of: str | None = None
    request_fingerprint: str | None = None
    row_count: int | None = None


def now() -> str:
    """Timezone-aware Asia/Shanghai ISO-8601 timestamp for ``fetched_at``."""
    return datetime.now(SHANGHAI_TZ).isoformat()
