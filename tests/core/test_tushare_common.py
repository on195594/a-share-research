from __future__ import annotations


import httpx

import pytest


from a_share_research import market
from a_share_research.core.market_data import (
    PERMISSION_DENIED,
    RATE_LIMITED,
    REMOTE_DISCONNECTED,
    TIMEOUT,
)
from a_share_research.core.providers.tushare_common import (
    TushareRateLimiter,
    call_with_network_retry,
    classify_tushare_exception,
)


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
