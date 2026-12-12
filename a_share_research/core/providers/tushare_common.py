from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import date, datetime
from functools import partial
from typing import Any, TypeVar, cast

import httpx
import pandas as pd

from a_share_research.core.market_data import (
    AUTH_MISSING, EMPTY_RESPONSE, INVALID_ARGUMENT, MISSING_COLUMNS, PERMISSION_DENIED, RATE_LIMITED,
    REMOTE_DISCONNECTED, SCHEMA_CHANGED, TIMEOUT, UNKNOWN_ERROR, MarketDataErrorCode, MarketDataResult, now,
)
from a_share_research.core.providers.http_common import RETRY_STATUS_CODES, make_client, redact_credentials

T = TypeVar("T")
Clock = Callable[[], float]
Sleeper = Callable[[float], None]
FrameResult = MarketDataResult[pd.DataFrame]
FrameCache = Callable[[str, dict[str, Any], Callable[[], Any], Callable[[Any], FrameResult]], FrameResult]


class TushareRateLimiter:
    """Serialized minimum-interval limiter for TuShare API calls."""

    def __init__(self, calls_per_minute: int = 180, clock: Clock = time.monotonic, sleep: Sleeper = time.sleep) -> None:
        if calls_per_minute <= 0:
            raise ValueError("calls_per_minute must be positive")
        self._minimum_interval = 60.0 / calls_per_minute
        self._clock = clock
        self._sleep = sleep
        self._last_call_at: float | None = None
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            current = self._clock()
            if self._last_call_at is not None:
                remaining = self._minimum_interval - (current - self._last_call_at)
                if remaining > 0:
                    self._sleep(remaining)
                    current = self._clock()
            self._last_call_at = current


_GLOBAL_RATE_LIMITER = TushareRateLimiter()


TUSHARE_API_URL = "http://api.waditu.com/dataapi"
_DEFAULT_HTTP_CLIENT = make_client(timeout=30.0)


class TushareAPIError(Exception):
    """An explicit rejection in the TuShare response envelope."""

    def __init__(self, message: str, *, code: int | None = None):
        self.code = code
        super().__init__(message)


class TusharePayloadError(Exception):
    """A successful HTTP response with an unreadable envelope or table."""


class TushareHTTPError(ConnectionError):
    """TuShare answered with an HTTP error status (e.g. its gateway's 502)."""

    def __init__(self, api: str, status: int) -> None:
        self.api, self.status = api, status
        super().__init__(f"TuShare {api} 返回 HTTP {status}，上游暂不可用，请稍后重试")


class TushareClient:
    """Thread-safe TuShare HTTP client replacing tushare.pro.client.DataApi."""

    def __init__(
        self,
        token: str,
        timeout: float = 30.0,
        *,
        limiter: TushareRateLimiter | None = None,
        http_client: httpx.Client | None = None,
        url: str = TUSHARE_API_URL,
    ) -> None:
        self.token = token
        self.timeout = timeout
        self._limiter = limiter
        self._http = http_client or _DEFAULT_HTTP_CLIENT
        self._url = url

    def query(self, api_name: str, fields: str = "", **kwargs: Any) -> pd.DataFrame:
        if self._limiter is not None:
            self._limiter.wait()
        params = {"ts_type_name": self._url, **kwargs}
        payload = {"api_name": api_name, "token": self.token, "params": params, "fields": fields}
        res = self._http.post(f"{self._url}/{api_name}", json=payload, timeout=self.timeout)
        status = res.status_code
        if not 200 <= status < 300:
            raise TushareHTTPError(api_name, status)
        try:
            result = res.json()
            if type(result["code"]) is not int:
                raise ValueError
            if result["code"]:
                raise TushareAPIError(redact_credentials(str(result["msg"]), self.token), code=result["code"])
            fields, rows = result["data"]["fields"], result["data"]["items"]
            if not isinstance(fields, list) or not all(isinstance(k, str) for k in fields) or len(set(fields)) != len(fields):
                raise ValueError
            if not isinstance(rows, list) or any(not isinstance(r, list) or len(r) != len(fields) for r in rows):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise TusharePayloadError(f"TuShare {api_name} 返回格式异常") from None
        return pd.DataFrame(rows, columns=fields)

    def __getattr__(self, name: str) -> Callable[..., pd.DataFrame]:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        return partial(self.query, name)


def checked_client(
    token: str,
    timeout: float = 30.0,
    *,
    limiter: TushareRateLimiter | None = _GLOBAL_RATE_LIMITER,
    http_client: httpx.Client | None = None,
) -> TushareClient:
    """A pooled, thread-safe TuShare client that raises on HTTP error statuses and enforces throttling."""
    return TushareClient(token=token, timeout=timeout, limiter=limiter, http_client=http_client)


NETWORK_ERRORS = (httpx.TransportError, TimeoutError, ConnectionError)
TUSHARE_ERRORS = (*NETWORK_ERRORS, TushareAPIError, TusharePayloadError, httpx.DecodingError)


def is_transient_network_error(exc: Exception) -> bool:
    if isinstance(exc, TushareHTTPError):
        return exc.status in RETRY_STATUS_CODES
    return isinstance(exc, NETWORK_ERRORS)


def call_with_network_retry(func: Callable[..., T], *args: Any, limiter: TushareRateLimiter, **kwargs: Any) -> T:
    """Retry exactly once, and only for typed transient network failures."""
    limiter.wait()
    try:
        return func(*args, **kwargs)
    except NETWORK_ERRORS as exc:
        if not is_transient_network_error(exc):
            raise
    limiter.wait()
    return func(*args, **kwargs)


def classify_tushare_exception(exc: Exception, token: str | None = None) -> tuple[MarketDataErrorCode, str]:
    message = redact_credentials(str(exc), token)
    lowered = message.lower()
    if isinstance(exc, TushareHTTPError):
        if exc.status == 429:
            code = RATE_LIMITED
        elif exc.status == 403:
            code = PERMISSION_DENIED
        elif exc.status == 401:
            code = AUTH_MISSING
        elif 400 <= exc.status < 500:
            code = INVALID_ARGUMENT
        else:
            code = REMOTE_DISCONNECTED
    elif isinstance(exc, (TusharePayloadError, httpx.DecodingError)):
        code = SCHEMA_CHANGED
    elif is_transient_network_error(exc):
        code = TIMEOUT if isinstance(exc, (TimeoutError, httpx.TimeoutException)) else REMOTE_DISCONNECTED
    elif any(marker in message for marker in ("权限", "积分")) or "permission" in lowered:
        code = PERMISSION_DENIED
    elif any(marker in message for marker in ("频次", "限频")) or "rate limit" in lowered or "over limit" in lowered:
        code = RATE_LIMITED
    elif "timeout" in lowered or "timed out" in lowered or "time limit" in lowered:
        code = TIMEOUT
    elif "disconnect" in lowered or "connection" in lowered:
        code = REMOTE_DISCONNECTED
    elif "token" in lowered or "auth" in lowered:
        code = AUTH_MISSING
    else:
        code = UNKNOWN_ERROR
    return cast(MarketDataErrorCode, code), message


def request_fingerprint(endpoint: str, params: Mapping[str, Any]) -> str:
    payload = json.dumps({"endpoint": endpoint, "params": dict(params)}, ensure_ascii=False,
                         separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def parse_date(value: str | date) -> date:
    """Parse ``date``, ISO ``YYYY-MM-DD[...]`` or TuShare ``YYYYMMDD`` input."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value).strip()
    if "-" in raw[:10]:
        return date.fromisoformat(raw[:10])
    return datetime.strptime(raw[:8], "%Y%m%d").date()


def date_range(start_date: str, end_date: str) -> tuple[date, date]:
    start, end = parse_date(start_date), parse_date(end_date)
    if start > end:
        raise ValueError("start_date must not be after end_date")
    return start, end


def compact_date(value: str | date) -> str:
    return parse_date(value).strftime("%Y%m%d")


def normalize_date_value(value: Any) -> Any:
    if value is None or pd.isna(value):
        return pd.NA
    raw = str(value).strip()
    if not raw:
        return pd.NA
    return parse_date(raw).isoformat()


def normalize_columns(frame: pd.DataFrame, dates: tuple[str, ...], numbers: tuple[str, ...] = ()) -> pd.DataFrame:
    normalized = frame.copy()
    for column in dates:
        if column in normalized:
            normalized[column] = normalized[column].map(normalize_date_value)
    for column in numbers:
        if column in normalized:
            normalized[column] = pd.to_numeric(normalized[column], errors="raise")
    return normalized


class TushareProviderBase:
    """Shared token, client, throttling, retry, and raw-frame validation."""

    def __init__(self, token: str | None = None, client: Any | None = None,
                 rate_limiter: TushareRateLimiter | None = None, query_cache: FrameCache | None = None) -> None:
        self.token = token if token is not None else os.environ.get("TUSHARE_TOKEN")
        self._client = client
        self._query_cache = query_cache if client is None else None
        self._rate_limiter = rate_limiter or (_GLOBAL_RATE_LIMITER if client is None else TushareRateLimiter(10**9))
        # Exception behind the latest failed request; MarketDataResult is a serialized contract and stays exception-free.
        self.last_error: Exception | None = None

    def _request_frame(
        self, source: str, endpoint: str, params: Mapping[str, Any],
        required_columns: set[str], allow_empty: bool = False,
        *, normalize: Callable[[FrameResult], FrameResult] | None = None,
    ) -> FrameResult:
        self.last_error = None
        fingerprint = request_fingerprint(endpoint, params)
        if not self.token:
            return _failure(source, fingerprint, AUTH_MISSING, "TUSHARE_TOKEN is not configured")

        def fetcher():
            method = getattr(self._client, endpoint)
            return call_with_network_retry(method, limiter=self._rate_limiter, **dict(params))

        def decode(value: Any) -> FrameResult:
            if value is None:
                return _failure(source, fingerprint, EMPTY_RESPONSE)
            if not isinstance(value, pd.DataFrame):
                return _failure(source, fingerprint, SCHEMA_CHANGED, f"expected pandas.DataFrame, got {type(value).__name__}")
            missing = required_columns - set(value.columns)
            if missing:
                return _failure(source, fingerprint, MISSING_COLUMNS, f"missing columns: {sorted(missing)}")
            if value.empty and not allow_empty:
                return _failure(source, fingerprint, EMPTY_RESPONSE)
            raw = MarketDataResult(value.copy(), "ok", source, now(), request_fingerprint=fingerprint, row_count=len(value))
            return normalize(raw) if normalize is not None else raw

        try:
            if self._client is None:
                self._client = self._build_client()
            # A caller that still has endpoint checks to run must not publish the raw frame.
            if self._query_cache is not None and normalize is not None:
                return self._query_cache(endpoint, dict(params), fetcher, decode)
            value = fetcher()
        except TUSHARE_ERRORS as exc:
            self.last_error = exc
            code, message = classify_tushare_exception(exc, self.token)
            return _failure(source, fingerprint, code, message)
        return decode(value)

    def _build_client(self) -> Any:
        # _request_frame already waits on self._rate_limiter before dispatching.
        return checked_client(cast(str, self.token), limiter=None)


def _failure(source: str, fingerprint: str | None, code: MarketDataErrorCode, message: str | None = None) -> FrameResult:
    return MarketDataResult(None, "failed", source, now(), error_code=code, error_message=message,
                            request_fingerprint=fingerprint)


def invalid_argument_result(source: str, exc: Exception) -> MarketDataResult[Any]:
    """Structured failure for caller input rejected before any remote request."""
    return _failure(source, None, INVALID_ARGUMENT, str(exc))


def schema_failure_result(result: MarketDataResult[Any], exc: Exception) -> MarketDataResult[Any]:
    """Structured failure for a fetched payload that could not be normalized."""
    return MarketDataResult(None, "failed", result.source, result.fetched_at, error_code=SCHEMA_CHANGED,
                            error_message=str(exc), request_fingerprint=result.request_fingerprint, row_count=result.row_count)


def replace_frame_result(result: FrameResult, frame: pd.DataFrame, source_as_of: str | None) -> FrameResult:
    freshness = result.freshness_days
    if freshness is None:
        freshness = _freshness_days(result.fetched_at, source_as_of)
    return replace(result, value=frame, source_as_of=source_as_of, freshness_days=freshness, row_count=len(frame))


def _freshness_days(fetched_at: str, source_as_of: str | None) -> int | None:
    if source_as_of is None:
        return None
    try:
        return (datetime.fromisoformat(fetched_at).date() - date.fromisoformat(source_as_of[:10])).days
    except ValueError:
        return None
