"""HTTP sessions and safe errors shared by external gateways."""

from collections.abc import Collection, Iterator
from contextlib import contextmanager
import re

import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

from a_share_research.core.market_data import ProviderTransportError

DEFAULT_TIMEOUT = 10


def make_session(*, allowed_methods: Collection[str] = ("GET",)) -> requests.Session:
    """Retry transient failures for the caller's idempotent HTTPS operations."""
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=Retry(
        total=3, backoff_factor=1, status_forcelist=(500, 502, 503, 504),
        allowed_methods=frozenset(allowed_methods),
    )))
    return session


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
    except requests.RequestException as exc:
        detail = f"HTTP {exc.response.status_code}" if exc.response is not None else type(exc).__name__
        raise ProviderTransportError(f"{operation}: {detail}") from None
