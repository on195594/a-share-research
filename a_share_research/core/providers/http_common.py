"""HTTP clients, bounded retries, and safe errors shared by external gateways."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
import re
import time
from typing import Any

import httpx

from a_share_research.core.market_data import ProviderTransportError

DEFAULT_TIMEOUT = 10.0
RETRY_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
RETRY_BACKOFFS = (0.5, 1.5)


def make_client(
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float | httpx.Timeout = DEFAULT_TIMEOUT,
) -> httpx.Client:
    """Create a thread-safe HTTP client with redirects disabled."""
    return httpx.Client(
        headers=dict(headers or {}),
        timeout=timeout,
        follow_redirects=False,
        trust_env=True,
    )


def check_status(response: Any) -> None:
    """Raise HTTPStatusError for non-2xx HTTP statuses (including 3xx when redirects are disabled)."""
    if isinstance(response, httpx.Response):
        if response.is_error or not 200 <= response.status_code < 300:
            request = response._request if response._request is not None else httpx.Request("GET", "https://invalid.local")
            raise httpx.HTTPStatusError(f"HTTP {response.status_code}", request=request, response=response)
        return
    status = getattr(response, "status_code", None)
    if type(status) is int and not 200 <= status < 300:
        response.raise_for_status()
        request = httpx.Request("GET", "https://invalid.local")
        raise httpx.HTTPStatusError(f"HTTP {status}", request=request, response=response)
    response.raise_for_status()


def request_with_retry(
    client: Any,
    method: str,
    url: str,
    *,
    retryable: bool = True,
    max_attempts: int = 3,
    sleep: Callable[[float], None] | None = None,
    **kwargs: Any,
) -> Any:
    """Run an HTTP request with bounded exponential backoff for transient transport/5xx errors."""
    attempts = max_attempts if retryable else 1
    sender = getattr(client, method.lower())
    wait = time.sleep if sleep is None else sleep
    for attempt in range(attempts):
        try:
            response = sender(url, **kwargs)
        except httpx.TransportError:
            if attempt + 1 >= attempts:
                raise
        else:
            status = getattr(response, "status_code", 200)
            if not (retryable and status in RETRY_STATUS_CODES and attempt + 1 < attempts):
                return response
            close = getattr(response, "close", None)
            if callable(close):
                close()
        backoff = RETRY_BACKOFFS[min(attempt, len(RETRY_BACKOFFS) - 1)]
        wait(backoff)
    raise AssertionError("unreachable")


def redact_credentials(message: str, *secrets: str | None) -> str:
    for secret in secrets:
        if secret:
            message = message.replace(secret, "[REDACTED]")
    message = re.sub(r'\basr_[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])', '[REDACTED]', message)
    message = re.sub(r'(https?://)[^/@\s]+@', r'\1[REDACTED]@', message)
    message = re.sub(r'(?i)(Bearer\s+)\S+', r'\1[REDACTED]', message)
    return re.sub(r"""(?ix)(\b(?:access_token|refresh_token|token|client_secret|api[_-]?key|password)\b["']?\s*[:=]\s*)
                      (?:"[^"]*"|'[^']*'|[^&\s,;]+)""", r'\1[REDACTED]', message)


@contextmanager
def transport_errors(operation: str) -> Iterator[None]:
    """Keep only the operation label and HTTP status or error type at the boundary."""
    try:
        yield
    except httpx.HTTPStatusError as exc:
        raise ProviderTransportError(f"{operation}: HTTP {exc.response.status_code}") from None
    except httpx.HTTPError as exc:
        raise ProviderTransportError(f"{operation}: {type(exc).__name__}") from None
