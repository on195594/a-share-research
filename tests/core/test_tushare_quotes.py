from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from a_share_research import market
from a_share_research.core.market_data import (
    EMPTY_RESPONSE,
    INVALID_ARGUMENT,
    MISSING_COLUMNS,
    SCHEMA_CHANGED,
    SOURCE_STALE,
)
from a_share_research.core.providers.tushare_quotes import (
    DAILY_SOURCE,
    TushareMarketDataProvider,
    _normalize_tushare_bars,
)


class _DummyClient:
    def __init__(self, value: Any) -> None:
        self._value = value

    def daily(self, **kwargs: Any) -> Any:
        return self._value

    def trade_cal(self, **kwargs: Any) -> Any:
        return self._value


@pytest.mark.parametrize("payload,error", [
    ([{"trade_date": "20260623", "close": "10.5"}], SCHEMA_CHANGED),
    (pd.DataFrame({"trade_date": ["20260623"], "close": [10.5]}), MISSING_COLUMNS),
])
def test_tushare_normalizer_refuses_bad_response_shape(payload, error):
    result = _normalize_tushare_bars(payload, DAILY_SOURCE, "close_price")
    assert result.status == "failed" and result.error_code == error


@pytest.mark.parametrize("bad_close", [float("nan"), 0.0])
def test_tushare_normalizer_rejects_invalid_prices(bad_close: float):
    result = _normalize_tushare_bars(
        pd.DataFrame(
            {
                "trade_date": ["20260623"],
                "open": [10.0],
                "high": [11.0],
                "low": [9.0],
                "close": [bad_close],
            }
        ),
        DAILY_SOURCE,
        "close_price",
    )

    assert result.status == "failed"
    assert result.error_code == SCHEMA_CHANGED


def test_tushare_normalizer_rejects_inconsistent_ohlc():
    result = _normalize_tushare_bars(
        pd.DataFrame(
            {
                "trade_date": ["20260623"],
                "open": [10.0],
                "high": [9.0],
                "low": [8.0],
                "close": [10.5],
            }
        ),
        DAILY_SOURCE,
        "close_price",
    )

    assert result.status == "failed"
    assert result.error_code == SCHEMA_CHANGED


def test_fetch_close_price_rejects_malformed_source_date():
    provider = TushareMarketDataProvider(
        token="fake-token",
        client=_DummyClient(
            pd.DataFrame(
                {
                    "trade_date": ["2026-06-1a"],
                    "open": [10.0],
                    "high": [11.0],
                    "low": [9.0],
                    "close": [10.5],
                    "vol": [100.0],
                }
            )
        ),
    )

    result = provider.fetch_close_price("600036", "2026-06-23")

    assert result.status == "failed"
    assert result.error_code == SCHEMA_CHANGED


def test_scalar_price_rejects_malformed_date():
    provider = TushareMarketDataProvider(token="fake-token")
    result = provider.fetch_close_price("600036", "not-a-date")
    assert result.status == "failed"
    assert result.error_code == INVALID_ARGUMENT
    assert result.value is None
    assert result.error_message is not None


class Client:
    def __init__(self, frame):
        self.frame = frame
        self.calls = []

    def index_daily(self, **kwargs):
        self.calls.append(kwargs)
        return self.frame

    daily = index_daily
    trade_cal = index_daily


def bars(days=("20260623", "20260622")):
    return pd.DataFrame({"trade_date": days, "open": 10, "high": 11,
                         "low": 9, "close": 10.5, "vol": 100})


@pytest.mark.parametrize("symbol", ["H00300.CSI", "H00922.CSI", "000300.SH", "399001.SZ"])
def test_index_close_only_contract(symbol):
    client = Client(pd.DataFrame({"trade_date": ["20260623", "20260622"],
                                  "close": [120.0, 110.0], "vol": [None, None]}))
    result = TushareMarketDataProvider(token="fake-token", client=client).fetch_index_bars(
        symbol, "2026-06-01", "2026-06-24"
    )
    assert result.status == "ok"
    assert list(result.value) == ["date", "close"]
    assert result.value["date"].tolist() == ["2026-06-22", "2026-06-23"]
    assert result.source == "tushare.index_daily"
    assert result.source_as_of == "2026-06-23"
    assert result.freshness_days == 1
    assert result.volume_unit == "unknown"
    assert result.row_count == 2 and result.request_fingerprint and result.fetched_at
    assert client.calls == [{"ts_code": symbol, "start_date": "20260601",
                             "end_date": "20260624", "fields": "trade_date,close"}]


@pytest.mark.parametrize(("symbol", "start", "end"), [
    ("bad.CSI", "2026-06-01", "2026-06-24"),
    ("H00300.SH", "2026-06-01", "2026-06-24"),
    ("H00300.CSI", "bad", "2026-06-24"),
    ("H00300.CSI", "2026-06-25", "2026-06-24"),
])
def test_index_invalid_request_never_calls_client(symbol, start, end):
    client = Client(None)
    result = TushareMarketDataProvider(token="fake-token", client=client).fetch_index_bars(symbol, start, end)
    assert result.error_code == INVALID_ARGUMENT
    assert not client.calls


@pytest.mark.parametrize(("frame", "error"), [
    (pd.DataFrame(columns=["trade_date", "close"]), EMPTY_RESPONSE),
    (pd.DataFrame({"trade_date": ["20260623"]}), MISSING_COLUMNS),
    (pd.DataFrame({"trade_date": ["bad"], "close": [100]}), SCHEMA_CHANGED),
    (pd.DataFrame({"trade_date": ["20260623"] * 2, "close": [100, 101]}), SCHEMA_CHANGED),
    (pd.DataFrame({"trade_date": ["20260625"], "close": [100]}), SOURCE_STALE),
    (pd.DataFrame({"trade_date": ["20260531"], "close": [100]}), SOURCE_STALE),
    *[(pd.DataFrame({"trade_date": ["20260623"], "close": [v]}), SCHEMA_CHANGED)
      for v in (None, float("inf"), 0, -1)],
])
def test_index_fails_closed(frame, error):
    result = TushareMarketDataProvider(token="fake-token", client=Client(frame)).fetch_index_bars(
        "H00300.CSI", "2026-06-01", "2026-06-24"
    )
    assert result.status == "failed" and result.value is None
    assert result.error_code == error
    assert result.request_fingerprint


@pytest.mark.parametrize('defect, expected_error', [
    ('missing_close', MISSING_COLUMNS), ('zero_close', SCHEMA_CHANGED), ('outside_range', SOURCE_STALE),
])
@pytest.mark.parametrize('already_cached', [False, True])
def test_historical_index_cache_recovers(monkeypatch, defect, expected_error, already_cached):
    monkeypatch.setenv('TUSHARE_CACHE', '1')
    # Two real H00906 closes; the bad response changes just the column, the price or the date.
    series = json.loads((Path(__file__).parents[1] / 'data/account-nav-closes-202611.json').read_text())['index']
    day = '2026-11-12'
    good = pd.DataFrame([{'trade_date': '20261112', 'close': series[day]}])
    bad = {'missing_close': good.drop(columns='close'), 'zero_close': good.assign(close=0),
           'outside_range': pd.DataFrame([{'trade_date': '20261113', 'close': series['2026-11-13']}])}[defect]
    client = Client(bad)
    monkeypatch.setattr(TushareMarketDataProvider, '_build_client', lambda self: client)
    provider = TushareMarketDataProvider(token='offline', query_cache=market.cached_query)
    params = dict(ts_code='H00906.CSI', start_date='20261112', end_date='20261112', fields='trade_date,close')
    if already_cached:
        market.cached_query('index_daily', params, lambda: bad)
    else:
        rejected = provider.fetch_index_bars('H00906.CSI', day, day)
        assert rejected.error_code == expected_error and rejected.value is None
        assert market.cached_response('index_daily', params) is None

    client.frame = good
    for _ in range(2):
        result = provider.fetch_index_bars('H00906.CSI', day, day)
        assert result.status == 'ok' and result.value.to_dict('records') == [{'date': day, 'close': series[day]}]
    assert len(client.calls) == (1 if already_cached else 2)
    pd.testing.assert_frame_equal(market.cached_response('index_daily', params), good)


@pytest.mark.parametrize(("target", "status", "age"), [
    ("2026-06-23", "ok", 0), ("2026-06-27", "degraded", 4),
])
def test_nearest_close_retains_observation_date(target, status, age):
    client = Client(bars())
    result = TushareMarketDataProvider(token="fake-token", client=client).fetch_close_price("600036", target)
    assert result.status == status and result.value == 10.5
    assert result.source_as_of == "2026-06-23"
    assert result.freshness_days == age
    assert result.fallback_reason == ("NEAREST_AVAILABLE_PRICE" if age else None)
    assert result.row_count == 2 and result.request_fingerprint
    assert client.calls[0]["end_date"] == target.replace("-", "")


@pytest.mark.parametrize(("frame", "error"), [
    (bars().iloc[:0], EMPTY_RESPONSE),
    (bars(("20260610",)), SOURCE_STALE),
    (bars(("20260628",)), SOURCE_STALE),
])
def test_nearest_close_never_uses_unbounded_or_future_price(frame, error):
    result = TushareMarketDataProvider(token="fake-token", client=Client(frame)).fetch_close_price("600036", "2026-06-27")
    assert result.status == "failed" and result.value is None
    assert result.error_code == error


def test_default_suite_starts_without_external_credentials() -> None:
    for name in ("TUSHARE_TOKEN", "TG_TOKEN", "TG_CHAT_ID", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
        assert name not in os.environ
