from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import httpx
import pandas as pd

import pytest

from datetime import date

from a_share_research import db, market
from a_share_research.core.market_data import (
    PERMISSION_DENIED,
    RATE_LIMITED,
    REMOTE_DISCONNECTED,
    TIMEOUT,
)
from a_share_research.core.providers.tushare_common import (
    TushareProviderBase,
    TushareRateLimiter,
    call_with_network_retry,
    classify_tushare_exception,
    compact_date,
)
from a_share_research.core.providers.tushare_financials import TushareDividendProvider, TushareFinancialProvider
from a_share_research.core.providers.tushare_fundamentals import TushareFundamentalsProvider
from a_share_research.core.providers.tushare_quotes import TushareMarketDataProvider
from a_share_research.core.providers.tushare_valuation import TushareValuationProvider


@pytest.mark.parametrize(
    "provider_type",
    [
        TushareProviderBase,
        TushareMarketDataProvider,
        TushareFundamentalsProvider,
        TushareFinancialProvider,
        TushareDividendProvider,
        TushareValuationProvider,
    ],
)
def test_provider_does_not_discover_another_projects_credentials(monkeypatch, provider_type):
    assert provider_type().token is None
    monkeypatch.setenv("TUSHARE_TOKEN", "environment-token")
    assert provider_type().token == "environment-token"
    assert provider_type(token="explicit-token").token == "explicit-token"
    assert provider_type(token="").token == ""


class _FakeClock:
    def __init__(self) -> None:
        self.current = 100.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.current

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.current += seconds


def test_rate_limiter_spaces_calls_below_configured_ceiling() -> None:
    fake = _FakeClock()
    limiter = TushareRateLimiter(calls_per_minute=120, clock=fake.monotonic, sleep=fake.sleep)

    limiter.wait()
    limiter.wait()
    limiter.wait()

    assert fake.sleeps == pytest.approx([0.5, 0.5])


def test_rate_limiter_rejects_non_positive_limit() -> None:
    with pytest.raises(ValueError, match="calls_per_minute"):
        TushareRateLimiter(calls_per_minute=0)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (RuntimeError("抱歉，您没有权限访问该接口，权限由积分决定"), PERMISSION_DENIED),
        (RuntimeError("每分钟最多访问该接口180次，访问频次超限"), RATE_LIMITED),
        (RuntimeError("request rate limit exceeded"), RATE_LIMITED),
        (RuntimeError("time limit exceeded"), TIMEOUT),
        (TimeoutError("read timed out"), TIMEOUT),
        (ConnectionError("remote disconnected"), REMOTE_DISCONNECTED),
    ],
)
def test_classify_tushare_exception_uses_stable_error_categories(
    exc: Exception,
    expected: str,
) -> None:
    code, _ = classify_tushare_exception(exc)
    assert code == expected


def test_classify_tushare_exception_redacts_token() -> None:
    code, message = classify_tushare_exception(
        RuntimeError("request failed for secret-token-123"),
        token="secret-token-123",
    )

    assert code is not None
    assert "secret-token-123" not in message
    assert "[REDACTED]" in message


def test_network_timeout_is_retried_once() -> None:
    calls = 0
    fake = _FakeClock()
    limiter = TushareRateLimiter(calls_per_minute=180, clock=fake.monotonic, sleep=fake.sleep)

    def flaky() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError("temporary")
        return "ok"

    assert call_with_network_retry(flaky, limiter=limiter) == "ok"
    assert calls == 2


def test_generic_api_error_with_timeout_text_is_not_retried() -> None:
    calls = 0
    limiter = TushareRateLimiter(calls_per_minute=180, clock=lambda: 0.0, sleep=lambda _: None)

    def fail() -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("API timeout quota message")

    with pytest.raises(RuntimeError, match="quota"):
        call_with_network_retry(fail, limiter=limiter)

    assert calls == 1


@pytest.mark.parametrize(
    ("raw_input", "expected"),
    [
        ("2026-09-03", "20260903"),
        (" 2026-09-03 ", "20260903"),
        ("20260903", "20260903"),
        (" 20260903 ", "20260903"),
        ("2026-09-03T15:30:00", "20260903"),
        (date(2026, 9, 3), "20260903"),
    ],
)
def test_compact_date_normalizes_various_inputs(raw_input: str | date, expected: str) -> None:
    assert compact_date(raw_input) == expected


def captured_market_frame():
    path = Path(__file__).resolve().parents[1] / "data" / "600519-financials.json"
    return pd.DataFrame([json.loads(path.read_text())["market"]])


def test_checked_client_pools_one_client_and_respects_limiter(monkeypatch):
    from a_share_research.core.providers.tushare_common import checked_client

    frame = captured_market_frame()
    reply = httpx.Response(200, content=json.dumps({"code": 0, "data": {
        "fields": list(frame.columns), "items": frame.values.tolist()}}).encode())
    calls = []

    def post(self, url, **kwargs):
        calls.append((self, kwargs))
        return reply

    monkeypatch.setattr(httpx.Client, "post", post)
    waits = []
    limiter = SimpleNamespace(wait=lambda: waits.append(1))
    client = checked_client("captured-response-only", timeout=17, limiter=limiter)
    for _ in range(2):
        pd.testing.assert_frame_equal(client.daily_basic(ts_code="600519.SH"), frame)
    with ThreadPoolExecutor(1) as pool:
        pool.submit(client.daily_basic, ts_code="600519.SH").result()
    clients = [http for http, _ in calls]
    assert clients[0] is clients[1] is clients[2]
    assert {kwargs["timeout"] for _, kwargs in calls} == {17}
    assert len(waits) == 3


@pytest.mark.parametrize("body", [b"not JSON", b"{}", b'{"code":0,"data":{"items":[[]],"fields":["x"]}}'])
def test_invalid_200_is_a_protocol_failure_not_an_internal_defect(body):
    from a_share_research.core.providers.tushare_common import checked_client, TusharePayloadError
    from a_share_research.core.market_data import SCHEMA_CHANGED

    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=body))) as http:
        client = checked_client("fixture", http_client=http, limiter=None)
        with pytest.raises(TusharePayloadError) as caught:
            client.query("daily")
        assert classify_tushare_exception(caught.value)[0] == SCHEMA_CHANGED


@pytest.mark.parametrize("status,attempts", [(200, 1), (403, 1), (502, 3)])
def test_gateway_distinguishes_business_and_http_failures(monkeypatch, status, attempts):
    from a_share_research.core.providers.tushare_common import checked_client, TushareAPIError
    calls, waits = [], []

    def reply(req):
        calls.append(req.url.path)
        # Synthetic business rejection deliberately contains misleading network text.
        return httpx.Response(status, json={"code": -1, "msg": "timeout fixture-secret"})

    monkeypatch.setattr(market.time, "sleep", waits.append)
    with httpx.Client(transport=httpx.MockTransport(reply)) as http:
        client = checked_client("fixture-secret", http_client=http, limiter=None)
        with pytest.raises(market.ScreenError) as error:
            market.trade_days(client, "20260101", "20260102")
    assert len(calls) == attempts and waits == [1, 3][:attempts - 1]
    assert "fixture-secret" not in str(error.value)
    if status == 200:
        upstream = error.value.__cause__.__cause__
        assert isinstance(upstream, TushareAPIError) and upstream.code == -1
        assert "fixture-secret" not in str(upstream)


def test_non_retryable_tushare_http_error_does_not_retry():
    from a_share_research.core.providers.tushare_common import TushareHTTPError, is_transient_network_error

    assert is_transient_network_error(TushareHTTPError("daily", 502)) is True
    assert is_transient_network_error(TushareHTTPError("daily", 429)) is True
    assert is_transient_network_error(TushareHTTPError("daily", 403)) is False
    assert is_transient_network_error(httpx.ReadTimeout("timeout")) is True


@pytest.mark.parametrize("inject_client", [False, True])
def test_provider_cache_skips_limiter_and_respects_injected_clients(monkeypatch, inject_client):
    monkeypatch.setenv("TUSHARE_CACHE", "1")
    series = json.loads((Path(__file__).parents[1] / "data/account-nav-closes-202611.json").read_text())["index"]
    day = "2026-11-12"
    frame = pd.DataFrame([{"trade_date": "20261112", "close": series[day]}])
    remote_calls, waits = [], []

    def index_daily(**kwargs):
        remote_calls.append(kwargs)
        return frame.copy()

    client = SimpleNamespace(index_daily=index_daily)
    monkeypatch.setattr(TushareMarketDataProvider, "_build_client", lambda self: client)
    kwargs = {"client": client} if inject_client else {}
    provider = TushareMarketDataProvider(token="captured-response-only", query_cache=market.cached_query,
                                         rate_limiter=SimpleNamespace(wait=lambda: waits.append(1)), **kwargs)
    for _ in range(2):
        result = provider.fetch_index_bars("H00906.CSI", day, day)
        assert result.status == "ok" and result.value["close"].tolist() == [series[day]]
    assert len(remote_calls) == len(waits) == (2 if inject_client else 1)
    assert (db.DATA / "tushare_cache.db").exists() is (not inject_client)


def test_market_query_client_uses_global_rate_limiter(monkeypatch):
    from a_share_research.core.providers import tushare_common

    waits = []
    monkeypatch.setenv("TUSHARE_TOKEN", "captured-response-only")
    monkeypatch.setenv("TUSHARE_CACHE", "0")
    monkeypatch.setattr(tushare_common._GLOBAL_RATE_LIMITER, "wait", lambda: waits.append(1))
    reply = httpx.Response(200, content=b'{"code": 0, "data": {"fields": ["ts_code"], "items": [["600519.SH"]]}}')
    monkeypatch.setattr(tushare_common._DEFAULT_HTTP_CLIENT, "post", lambda *a, **kw: reply)
    frame = market.query(market.client(), "daily", ts_code="600519.SH", trade_date="20261112")
    assert frame.to_dict("records") == [{"ts_code": "600519.SH"}]
    assert waits == [1]
