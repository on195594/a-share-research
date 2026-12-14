"""HTTP clients, bounded retries, and safe errors shared by external gateways."""

from __future__ import annotations

from collections.abc import Callable, Generator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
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


def check_status(response: httpx.Response) -> None:
    if not response.is_success:
        raise httpx.HTTPStatusError(f"HTTP {response.status_code}", request=response.request, response=response)


def _with_retry[T](
    open_response: Callable[[], AbstractContextManager[httpx.Response]],
    consume: Callable[[httpx.Response], T],
    attempts: int,
    sleep: Callable[[float], None] | None,
) -> T:
    """Retry the whole read, closing each discarded response before backing off."""
    if attempts < 1:
        raise ValueError("max_attempts must be positive")
    wait = time.sleep if sleep is None else sleep
    for attempt in range(attempts):
        last = attempt + 1 == attempts
        try:
            with open_response() as response:
                if last or response.status_code not in RETRY_STATUS_CODES:
                    return consume(response)
                response.close()
        except httpx.TransportError:
            if last:
                raise
        wait(RETRY_BACKOFFS[min(attempt, len(RETRY_BACKOFFS) - 1)])
    raise AssertionError("unreachable")


def request_with_retry(
    client: Any,
    method: str,
    url: str,
    *,
    retryable: bool = True,
    max_attempts: int = 3,
    sleep: Callable[[float], None] | None = None,
    **kwargs: Any,
) -> httpx.Response:
    """Return the final buffered response to the caller, including non-success status codes."""
    sender = getattr(client, method.lower())
    return _with_retry(lambda: nullcontext(sender(url, **kwargs)), lambda response: response,
                       max_attempts if retryable else 1, sleep)


def stream_with_retry[T](
    client: Any,
    method: str,
    url: str,
    consumer: Callable[[httpx.Response], T],
    *,
    retryable: bool = True,
    max_attempts: int = 3,
    sleep: Callable[[float], None] | None = None,
    **kwargs: Any,
) -> T:
    """Consume a fresh stream from byte zero on each attempt."""
    return _with_retry(lambda: client.stream(method, url, **kwargs), consumer,
                       max_attempts if retryable else 1, sleep)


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
def transport_errors(operation: str) -> Generator[None]:
    """Keep only the operation label and HTTP status or error type at the boundary."""
    try:
        yield
    except httpx.HTTPStatusError as exc:
        raise ProviderTransportError(f"{operation}: HTTP {exc.response.status_code}") from None
    except httpx.HTTPError as exc:
        raise ProviderTransportError(f"{operation}: {type(exc).__name__}") from None
