"""Boundary checks over captured daily_basic and report_rc responses; no upstream calls."""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from threading import Barrier

import httpx
import pandas as pd
import pytest

from a_share_research import market, db, sources, valuation
from support.market_replay import CALENDAR, DATA, ROWS, DailyReports, budget_calls

MARKET = json.loads((DATA / "600519-financials.json").read_text())["market"]


def test_report_rc_boundary_preserves_verified_np_unit_and_dates():
    rows = market.report_rc_rows(pd.DataFrame(ROWS), code="603606")
    assert len(rows) == 69
    huatai = next(r for r in rows if r["org_name"] == "华泰证券" and r["quarter"] == "2028Q4"
                 and r["report_date"] == "2026-10-30")
    assert huatai["np"] == 217800
    assert huatai["np"] / 10000 == 21.78
    assert "tp" not in huatai and "report_title" not in huatai


def test_report_rc_boundary_filters_company_and_rejects_schema():
    assert market.report_rc_rows(pd.DataFrame(ROWS), code="600519") == []
    with pytest.raises(sources.SourceError, match="缺少"):
        market.report_rc_rows(pd.DataFrame(ROWS).drop(columns="np"), code="603606")


def test_pe_reference_requires_distinct_positive_trading_days():
    # This saved market response is only one day; repeating it cannot meet coverage.
    for frame in (pd.DataFrame([MARKET]), pd.DataFrame([MARKET] * 250)):
        with pytest.raises(sources.SourceError, match="仅 1 个交易日，少于 250"):
            sources.pe_quantiles(frame, "600519", MARKET["trade_date"])


@pytest.fixture
def daily_reports(monkeypatch):
    monkeypatch.delenv("TUSHARE_CACHE", raising=False)
    monkeypatch.delenv("REPORT_RC_DAILY_BUDGET", raising=False)
    # These are daily-budget/cache replays. Dedicated tests below exercise the
    # real minute pacing with controlled wall time and independent processes.
    monkeypatch.setattr(market, "REPORT_RC_MIN_INTERVAL", 0)
    monkeypatch.setenv("TUSHARE_TOKEN", "captured-response-only")
    pro = DailyReports()
    monkeypatch.setattr(market, "client", lambda: pro)
    return pro


@pytest.mark.parametrize("message", ["频次超出", "限频", "超限", "每分钟最多访问1次", "每小时最多访问10次", "每天最多访问10次"])
def test_rate_limit_stops_immediately_but_keeps_cached_days(daily_reports, message, monkeypatch):
    market.query(daily_reports, "report_rc", start_date="20260909", end_date="20260909")
    daily_reports.error = message
    # Any old 61-second retry, or other waiting, fails this test immediately.
    def no_wait(seconds):
        pytest.fail(f"unexpected sleep: {seconds}")
    monkeypatch.setattr(time, "sleep", no_wait)
    result = sources.report_rc_window("2026-09-18", code="603606")
    assert daily_reports.calls == ["20260909", "20260918"] and budget_calls() == 2
    assert result["covered_days"] == 1 and message in result["reason"]
    assert "20260909" not in result["missing_days"]


def test_window_filters_company_and_marks_cap_without_dropping_rows(daily_reports, monkeypatch):
    count = sum(r["report_date"] == "20260918" for r in ROWS)
    # Lower the threshold to this real day's row count; never invent a 3000-row response.
    monkeypatch.setattr(market, "REPORT_RC_ROW_CAP", count)
    result = sources.report_rc_window("2026-09-18", days=0, code="603606")
    assert len(result["rows"]) == count and result["truncated_days"] == ["20260918"]
    assert {r["ts_code"] for r in result["rows"]} == {"603606.SH"}
    other = sources.report_rc_window("2026-09-18", days=0, code="600519")
    assert other["rows"] == [] and other["covered_days"] == 1
    assert other["truncated_days"] == ["20260918"] and budget_calls() == 1
    monkeypatch.setattr(market, "REPORT_RC_ROW_CAP", count + 1)
    assert sources.report_rc_window("2026-09-18", days=0)["truncated_days"] == []


@pytest.mark.parametrize("budget,code,status", [(0, "603606", "unavailable"), (1, "603606", "partial"),
                                                (1, "600519", "partial"), (8, "600519", "none"), (8, "603606", "ok")])
def test_consensus_coverage_states_from_daily_responses(daily_reports, monkeypatch, budget, code, status):
    monkeypatch.setenv("REPORT_RC_DAILY_BUDGET", str(budget))
    window = sources.report_rc_window("2026-08-26", days=1, code=code)
    result = valuation.consensus(window["rows"], [2026, 2027, 2028], "2026-08-26", coverage=window)
    assert result["status"] == status
    assert result["coverage"] == {k: window[k] for k in ("trading_days", "covered_days", "truncated_days")}
    assert bool(result["years"]) == (budget > 0 and code == "603606")


def test_budget_is_atomic_across_concurrent_connections(daily_reports):
    barrier = Barrier(4)

    def reserve_worker():
        barrier.wait()
        accepted = 0
        for _ in range(4):
            try:
                market._reserve_report_rc_call()
                accepted += 1
            except market.ReportRCBudgetExhausted:
                pass
        return accepted

    with ThreadPoolExecutor(max_workers=4) as pool:
        counts = list(pool.map(lambda _: reserve_worker(), range(4)))
    assert sum(counts) == 8 and budget_calls() == 8


def test_research_passes_market_date_and_company_and_replay_never_fetches(daily_reports, monkeypatch):
    from support.valuation import assumptions, material

    from a_share_research import research

    original = sources.report_rc_window
    calls = []

    def window(as_of, **kwargs):
        calls.append((as_of, kwargs))
        return original(as_of, **kwargs)

    monkeypatch.setattr(sources, "report_rc_window", window)
    mat = material()
    result = research.calculate_valuation(assumptions(), mat)
    assert calls == [(mat.market_date, {"code": mat.code})]
    assert result["consensus"]["status"] == "partial"
    assert result["consensus"]["coverage"]["covered_days"] == 8
    assert len(calls) == 1 and budget_calls() == 8


@pytest.mark.parametrize("message,seconds", [
    ("抱歉，您每分钟最多访问该接口1次", 61),
    ("抱歉，您访问接口(report_rc)频率超限(1次/分钟)", 61),
    ("每小时最多访问10次", 3601),
    ("连接超时", 300),
])
def test_upstream_failure_sets_durable_cooldown(daily_reports, monkeypatch, message, seconds):
    monkeypatch.setattr(market, "REPORT_RC_MIN_INTERVAL", 61)
    daily_reports.error = message
    before = datetime.now(db.SHANGHAI)
    result = sources.report_rc_window("2026-09-18")
    assert daily_reports.calls == ["20260918"] and result["covered_days"] == 0
    assert (datetime.fromisoformat(market.report_rc_status()["retry_at"]) - before).total_seconds() >= seconds
    sources.report_rc_window("2026-09-18")
    assert daily_reports.calls == ["20260918"] and budget_calls() == 1
    assert market.cached_response("report_rc", dict(start_date="20260918", end_date="20260918")) is None


def test_provider_daily_limit_defers_to_next_shanghai_day(daily_reports):
    daily_reports.error = "每天最多访问10次"
    sources.report_rc_window("2026-09-18")
    retry = datetime.fromisoformat(market.report_rc_status()["retry_at"])
    assert retry.date() == datetime.now(db.SHANGHAI).date() + timedelta(days=1)
    assert retry.hour == retry.minute == retry.second == 0


def test_truncated_window_cannot_claim_complete_consensus(daily_reports, monkeypatch):
    count = sum(r["report_date"] == "20260918" for r in ROWS)
    monkeypatch.setattr(market, "REPORT_RC_ROW_CAP", count)
    window = sources.report_rc_window("2026-09-18", days=0)
    result = valuation.consensus(window["rows"], [2026, 2027, 2028], "2026-09-18", coverage=window)
    assert result["status"] == "partial"


def test_idle_backfill_resumes_one_day_per_tick_and_across_budget_days(daily_reports, monkeypatch):
    from a_share_research import consensus_backfill

    class Clock(datetime):
        current = datetime(2026, 9, 19, 9, tzinfo=db.SHANGHAI)

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(sources, "datetime", Clock)
    monkeypatch.setattr(market, "datetime", Clock)
    monkeypatch.setattr(consensus_backfill, "datetime", Clock)
    monkeypatch.setattr(market, "REPORT_RC_MIN_INTERVAL", 61)
    monkeypatch.setattr(consensus_backfill, "_next_tick", 0)
    expected = sorted([d for d in CALENDAR if "20260620" <= d <= "20260918"], reverse=True)
    for n in range(1, 9):
        monkeypatch.setattr(consensus_backfill, "_next_tick", 0)
        assert consensus_backfill.tick()
        assert len(daily_reports.calls) == n and daily_reports.calls == expected[:n]
        state = consensus_backfill.status()
        assert state["backfill"]["covered_days"] == n
        assert state["pacing"]["used"] == n
        # Even with a reset in-memory timer, persisted scheduling prevents a call.
        monkeypatch.setattr(consensus_backfill, "_next_tick", 0)
        assert not consensus_backfill.tick()
        Clock.current += timedelta(seconds=62)
    assert "20260917" in state["backfill"]["empty_days"]
    monkeypatch.setattr(consensus_backfill, "_next_tick", 0)
    assert not consensus_backfill.tick() and len(daily_reports.calls) == 8
    Clock.current += timedelta(days=1)
    monkeypatch.setattr(consensus_backfill, "_next_tick", 0)
    assert consensus_backfill.tick()
    assert daily_reports.calls == expected[:9] and market.report_rc_status()["used"] == 1
    assert consensus_backfill.status()["backfill"]["covered_days"] == 9


@pytest.mark.parametrize("age", [0, 14, 15])
def test_combined_valuation_fetches_daily_basic_once(monkeypatch, age):
    close_day = date.fromisoformat(MARKET["trade_date"])

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.combine(close_day + timedelta(days=age), cls.min.time(), tz)

    monkeypatch.setattr(sources, "datetime", Clock)
    monkeypatch.setenv("TUSHARE_TOKEN", "captured-response-only")
    calls = []
    # Replay a captured raw row at the HTTP boundary through the real provider.
    body = json.dumps({"code": 0, "data": {"fields": list(MARKET), "items": [list(MARKET.values())]}}).encode()

    def post(client, url, json, timeout):
        calls.append(json)
        return httpx.Response(200, content=body)

    monkeypatch.setattr(httpx.Client, "post", post)
    if age > 14:
        with pytest.raises(sources.SourceError, match="no valuation rows"):
            sources.valuation_with_history("600519")
        return
    latest, history = sources.valuation_with_history("600519")
    assert latest == MARKET
    # A single captured day cannot supply 250 distinct PE observations; this
    # remains a nonfatal evidence gap in gather and must not trigger another fetch.
    with pytest.raises(sources.SourceError, match="少于 250"):
        sources.pe_quantiles(history, "600519", latest["trade_date"])
    assert len(calls) == 1 and calls[0]["api_name"] == "daily_basic"
    # The one window still reaches five years before a close that is two weeks old.
    boundary = close_day.replace(year=close_day.year - 5)
    assert calls[0]["params"]["start_date"] <= boundary.strftime("%Y%m%d")
