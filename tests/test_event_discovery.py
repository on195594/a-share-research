"""Unit and real-fixture tests for slow-lane Signal A event discovery."""

from contextlib import closing
from copy import deepcopy
from datetime import datetime
import json
import math
from pathlib import Path

import httpx
import pandas as pd
import pytest

from support.continuation import insert_captured_report
from a_share_research.report import DiscoveryScreenRun
from a_share_research import api_keys, db, event_discovery, market, research_queries, service, sources
from a_share_research.policy import registry
from a_share_research.tools import advisor_text
from support.policy import bind_empty_ledger, scoped_parameters
from support.valuation import BODY, RECORD

DATA = Path(__file__).resolve().parent / "data"


def _signals(source, *args, **kwargs):
    """The signals of one source's rows at a multiple that may be researched."""
    found = (signal for _, signal in event_discovery.judge_market_rows(source, *args, **kwargs))
    return [c for c in found if c is not None and event_discovery.affordable(c)]


def _clear_cooldown(monkeypatch):
    monkeypatch.setattr(event_discovery, "_next_tick", 0.0)
    monkeypatch.setattr(event_discovery, "_last_periodic", "")


@pytest.fixture(autouse=True)
def _reset_cooldown(monkeypatch):
    _clear_cooldown(monkeypatch)


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATA", tmp_path)
    with closing(db.migrate_database(tmp_path / "app.db")) as connection:
        params = scoped_parameters(untradable_boards=["STAR"])
        manifest = registry.register(connection, params)
        registry.activate(connection, manifest["identity"], expected_id=0, request_id="policy", reason="fixture")
        yield connection


def _seed_batch(conn, rows, *, small_rows=None, as_of="20261130", rule=None):
    universe = {"rows": rows}
    if small_rows is not None:
        universe["small"] = {"rows": small_rows}
    conn.execute(
        "INSERT INTO batches(status, created_at, frozen_at, as_of, rule, universe, groups) "
        "VALUES ('frozen', ?, ?, ?, ?, ?, json_object('Q20',json_object('codes',json('[]'),'seats',20)))",
        (db.now(), db.now(), as_of, json.dumps(rule or {}), json.dumps(universe, ensure_ascii=False)),
    )


def _save_formal_report(conn, code, *, coverage, holdings_context=False, passed=True, status="done"):
    run_id = service.submit(conn, code, f"seed-{code}-{coverage}-{holdings_context}", holdings_context=holdings_context)
    body = deepcopy(BODY)
    body["code"] = f"{code}.SH" if code.startswith("6") else f"{code}.SZ"
    body["period"] = coverage
    for row in body["table"]:
        if row["id"].startswith("T."):
            row["values"][coverage] = "1.00"
    insert_captured_report(conn, run_id, code, code, coverage, passed, RECORD["verdict"], body)
    db.update_run(conn, run_id, status=status, finished_at=db.now())


def test_load_eligible_pool_reads_latest_batch_and_policy_boards(conn):
    _seed_batch(
        conn,
        [
            {"code": "600519.SH", "name": "贵州茅台", "status": "ok", "total_mv_yi": 18000, "growth": 0.12},
            {"code": "688256.SH", "name": "寒武纪", "status": "ok", "total_mv_yi": 2000, "growth": 0.1},
            {"code": "000001.SZ", "name": "样本缺口", "status": "gap", "total_mv_yi": 200, "growth": 0.1},
        ],
        small_rows=[
            {"code": "002648.SZ", "name": "卫星化学", "status": "ok", "total_mv_yi": 838, "growth": 0.27},
            {"code": "920001.BJ", "name": "北交样本", "status": "ok", "total_mv_yi": 40, "growth": 0.1},
        ],
    )
    as_of, pool = event_discovery.load_eligible_pool(conn)
    assert as_of == "20261130"
    assert set(pool) == {"600519", "002648", "920001"}


def test_exclusions_cover_blind_period_not_holdings_or_older_period(conn):
    _save_formal_report(conn, "600519", coverage="2026-09-30", holdings_context=False)
    _save_formal_report(conn, "002648", coverage="2026-06-30", holdings_context=False)
    _save_formal_report(conn, "605016", coverage="2026-09-30", holdings_context=True)
    service.submit(conn, "000858", "active-run-1")

    covered, active = event_discovery.excluded_companies(conn)
    assert covered["600519"] == "2026-09-30"
    assert covered["002648"] == "2026-06-30"
    assert "605016" not in covered
    assert active == {"000858"}


def test_evaluate_forecast_rows_with_real_fixture_and_signal_a_filters():
    disclosures = json.loads((DATA / "disclosure-checks.json").read_text())["tushare"]
    # Real forecast rows:
    # - 688256.SH (ann_date 20260131): real captured turnaround profit (18.5-21.5亿 vs -4.52亿) -> passes.
    # - 603960.SH (-51%..-39% pre-decrease) and 300024.SZ (continued loss) -> rejected.
    # Synthetic negative variants check: out-of-pool exclusion, deceleration, high PE, proportional scaling, fresh MV.
    pool = {
        "688256": {"code": "688256.SH", "name": "寒武纪", "status": "ok", "total_mv_yi": 300.0, "growth": 0.20, "profit_dedt": [1e8, 1e8, 1e8, -4.5e8]},
        "603960": {"code": "603960.SH", "name": "克来机电", "status": "ok", "total_mv_yi": 50.0, "growth": 0.10, "profit_dedt": [4e7, 5e7, 5e7, 5.5e7]},
        "300024": {"code": "300024.SZ", "name": "机器人", "status": "ok", "total_mv_yi": 200.0, "growth": 0.05, "profit_dedt": [1e8, 1e8, 1e8, 1e8]},
        "000002": {"code": "000002.SZ", "name": "减速样本", "status": "ok", "total_mv_yi": 100.0, "growth": 0.45, "profit_dedt": [5e8, 6e8, 7e8, 8e8]},
        "000003": {"code": "000003.SZ", "name": "高估值样本", "status": "ok", "total_mv_yi": 500.0, "growth": 0.05, "profit_dedt": [1e8, 1e8, 1e8, 1e8]},
        "002468": {"code": "002468.SZ", "name": "半年度比例缩放", "status": "ok", "total_mv_yi": 90.0, "growth": 0.10, "profit_dedt": [3e8, 3.5e8, 3.8e8, 4e8]},
    }
    rows = [
        *disclosures["forecast"]["688256.SH"],  # ann_date 20260131, +300% capped turnaround -> passes
        *disclosures["forecast"]["603960.SH"],  # ann_date 20260123, negative YoY -> rejected
        *disclosures["forecast"]["300024.SZ"],  # ann_date 20260130, loss -> rejected
        {
            "ts_code": "000099.SZ", "ann_date": "20260123", "end_date": "20251231", "type": "预增",
            "net_profit_min": 120000.0, "net_profit_max": 140000.0, "last_parent_net": 50000.0, "update_flag": "0",
        },  # negative test variant: not in pool -> rejected
        {
            "ts_code": "000002.SZ", "ann_date": "20260123", "end_date": "20251231", "type": "略增",
            "net_profit_min": 108000.0, "net_profit_max": 112000.0, "last_parent_net": 80000.0, "update_flag": "0",
        },  # negative test variant: +37.5% YoY vs 45% baseline -> deceleration -> rejected
        {
            "ts_code": "000003.SZ", "ann_date": "20260123", "end_date": "20251231", "type": "预增",
            "net_profit_min": 20000.0, "net_profit_max": 22000.0, "last_parent_net": 10000.0, "update_flag": "0",
        },  # negative test variant: 238x dynamic PE > 60 -> rejected
        {
            "ts_code": "002468.SZ", "ann_date": "20260131", "end_date": "20260630", "type": "预增",
            "net_profit_min": 29000.0, "net_profit_max": 31000.0, "last_parent_net": 20000.0, "update_flag": "0",
        },  # H1 +50% YoY on 4e8 prior FY -> proportional implied FY = 4 * 1.5 = 6.0亿
    ]
    cands = _signals(
        "forecast", rows, pool, covered={}, excluded=set(), trade_day=["20260123", "20260130", "20260131"],
        mv_overrides={"002468": 120.0},
    )
    by_code = {c["code"]: c for c in cands}
    assert set(by_code) == {"688256", "002468"}
    assert by_code["688256"]["announced"] == "2026-01-31"
    assert by_code["688256"]["yoy"] == pytest.approx(3.0)
    assert by_code["688256"]["dynamic_pe"] == pytest.approx(15.0)
    # 002468 uses fresh mv_overrides=120.0 (not stale 90.0) / proportional implied 6.0 = 20.0x PE.
    assert by_code["002468"]["dynamic_pe"] == pytest.approx(20.0)


def test_evaluate_express_rows_with_real_captured_express():
    disclosures = json.loads((DATA / "disclosure-checks.json").read_text())["tushare"]
    # Real 605016.SH express: n_income=3.658亿 vs yoy_net_profit=2.456亿 (+48.9% YoY).
    # Real 601009.SH express: +8.08% YoY -> below MIN_YOY (rejected).
    pool = {
        "605016": {"code": "605016.SH", "name": "百龙创园", "status": "ok", "total_mv_yi": 80.0, "growth": 0.15, "profit_dedt": [1.5e8, 1.8e8, 2.0e8, 2.4e8]},
        "601009": {"code": "601009.SH", "name": "样本银行", "status": "ok", "total_mv_yi": 1000.0, "growth": 0.05, "profit_dedt": [180e8, 190e8, 200e8, 201e8]},
    }
    rows = [*disclosures["express"]["605016.SH"], *disclosures["express"]["601009.SH"]]
    cands = _signals("express", rows, pool, covered={}, excluded=set(), trade_day="20260123")
    assert [c["code"] for c in cands] == ["605016"]
    assert cands[0]["yoy"] == pytest.approx(365783200.0 / 245598500.0 - 1, rel=1e-3)
    assert cands[0]["dynamic_pe"] == pytest.approx(80.0 / 3.657832, rel=1e-2)


@pytest.mark.parametrize("api,missing", [
    ("fina_indicator", "20260630"), ("fina_indicator", "20250331"),
    ("income", "20260630"), ("income", "20251231"), ("income", None),
])
@pytest.mark.parametrize("today", [17, 18])
def test_periodic_signal_recovers_after_late_data(conn, monkeypatch, api, missing, today):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 8, today, 13, tzinfo=tz)

    monkeypatch.setattr(market, "datetime", Clock)
    screen_fin = json.loads((DATA / "screen-financials.json").read_text())["companies"]["002648.SZ"]
    monkeypatch.setenv("TUSHARE_CACHE", "1")
    calls = []

    class Replay:
        def query(self, endpoint, **params):
            calls.append(endpoint)
            frame = pd.DataFrame(screen_fin["indicator" if endpoint == "fina_indicator" else "income"])
            if endpoint == api and calls.count(endpoint) == 1:
                if missing is None:
                    return frame.iloc[:0]
                # A late row is not available at the original announcement cutoff.
                frame.loc[frame.end_date == missing, ["ann_date", "f_ann_date"]] = "20260816"
            return frame
    announcements = json.loads((DATA / "periodic-announcements.json").read_text())["items"]
    raw_rows = [item["raw"] for item in announcements]

    pool = {
        "002648": {"code": "002648.SZ", "name": "卫星化学", "status": "ok", "total_mv_yi": 838.79, "growth": 0.2738},
        "603606": {"code": "603606.SH", "name": "东方电缆", "status": "ok", "total_mv_yi": 300.0, "growth": 0.10},
    }
    # Use a 2026-08-15 announcement of 002648 Q2 (where Q2 single-quarter dedt jumped +240% vs Q1 +15.5%)
    q2_ann = {
        "secCode": "002648", "secName": "卫星化学", "announcementTitle": "2026年半年度报告",
        "announcementTime": int(datetime.fromisoformat("2026-08-15T18:00:00+08:00").timestamp() * 1000),
    }
    matched = event_discovery.match_cninfo_periodic(
        [*raw_rows, q2_ann], pool, covered={"603606": "2026-09-30"}, excluded=set(), day_iso="2026-08-15"
    )
    assert set(matched) == {"002648"}

    def discover(mv=838.79):
        return event_discovery._periodic_signal(Replay(), "002648", pool["002648"], "2026-06-30", "2026-08-15", "20260817", mv)

    # A statement not published yet is no verdict on the company.
    with pytest.raises(event_discovery._Incomplete):
        discover()
    cand = discover()
    assert cand is not None
    assert cand["source"] == "periodic"
    assert cand["yoy"] > 1.5
    assert 0 < cand["dynamic_pe"] <= event_discovery.MAX_DYNAMIC_PE
    assert not event_discovery.affordable(discover(100000))
    pool["002648"]["growth"] = 20
    assert discover() is None
    assert calls.count(api) == 2 and len(calls) == 3


def test_rank_candidates_uses_report_rc_only_as_tie_breaker():
    rc_rows = json.loads((DATA / "report_rc_603606_20261031.json").read_text())
    # 603606 has 1 distinct (org_name, report_date) entry across multiple quarters in this capture.
    # Give 603606 and 000001 identical strength; 000001 has 0 report_rc coverage so it wins the tie.
    # Give 000002 clearly higher strength and higher report_rc coverage; strength must still win over coverage.
    rc_rows.extend([
        {"ts_code": "000002.SZ", "org_name": "券商A", "report_date": "2026-10-30", "quarter": "2026Q4", "np": 1000},
        {"ts_code": "000002.SZ", "org_name": "券商B", "report_date": "2026-10-30", "quarter": "2026Q4", "np": 1000},
    ])
    counts = event_discovery.report_rc_counts(rc_rows)
    assert counts["603606"] >= 1 and counts["000002"] == 2

    ranked = event_discovery.rank_candidates(
        [
            {"code": "603606", "name": "东方电缆", "source": "forecast", "strength": 1.00},
            {"code": "000001", "name": "低覆盖", "source": "forecast", "strength": 1.00},
            {"code": "000002", "name": "最强改善", "source": "express", "strength": 1.80},
        ],
        counts,
    )
    assert [c["code"] for c in ranked] == ["000002", "000001", "603606"]


def test_tick_queues_one_per_tick_stops_at_daily_cap_and_respects_cooldown(conn, monkeypatch):
    monkeypatch.setattr(event_discovery, "DAILY_CAP", 3)
    from a_share_research.batches import NEW_RULE

    _seed_batch(
        conn,
        [
            {"code": f"00000{i}.SZ", "name": f"样本{i}", "status": "ok", "total_mv_yi": 100.0, "growth": 0.05,
             "profit_dedt": [1e8, 1e8, 1e8, 1e8], "windfall": NEW_RULE["windfall_flag"] if i == 4 else None}
            for i in range(1, 5)
        ],
    )

    class StubPro:
        def query(self, api, **params):
            if api == "trade_cal":
                return pd.DataFrame({"cal_date": ["20261202"]})
            if api == "forecast":
                return pd.DataFrame([
                    {"ts_code": f"00000{i}.SZ", "ann_date": "20261202", "end_date": "20251231", "type": "预增",
                     "net_profit_min": (20000 + i * 5000), "net_profit_max": (22000 + i * 5000),
                     "last_parent_net": 10000.0, "update_flag": "0"}
                    for i in range(1, 5)
                ])
            if api == "daily_basic":
                return pd.DataFrame([{"ts_code": f"00000{i}.SZ", "total_mv": 1e6} for i in range(1, 5)])
            return pd.DataFrame()

    monkeypatch.setattr(event_discovery, "fetch_cninfo_periodic", lambda day_iso, **kw: ([], False))
    monkeypatch.setattr(market, "cached_response", lambda api, params: None)
    monkeypatch.setattr(sources, "announcements", lambda code, days=14: ([], {}))
    now = datetime.fromisoformat("2026-12-02T18:00:00+08:00")
    pro = StubPro()

    # Tick 1 queues top 1 (000004) with a structured Signal A trigger.
    assert event_discovery.tick(conn, now=now, pro=pro) is True
    runs = conn.execute("SELECT id, code, request_id, status, intent, request FROM runs ORDER BY id").fetchall()
    assert len(runs) == 1
    assert runs[0]["request_id"] == research_queries.request_key("event-discovery", "20261202:000004")
    req_payload = json.loads(runs[0]["request"])
    assert runs[0]["intent"] == "discovery_screen" and "question" not in req_payload
    trigger = req_payload["trigger"]
    assert trigger["source"] == "forecast" and trigger["announced"] == "2026-12-02"
    assert trigger["windfall"]["max_pe"] == 10

    # Immediate tick within cooldown does nothing.
    assert event_discovery.tick(conn, now=now, pro=pro) is False

    # Tick 2 & 3 queue 000003 and 000002 (even if run 1 failed, it stays excluded & counts toward daily cap).
    db.update_run(conn, runs[0]["id"], status="failed")
    _clear_cooldown(monkeypatch)
    assert event_discovery.tick(conn, now=now, pro=pro) is True
    _clear_cooldown(monkeypatch)
    assert event_discovery.tick(conn, now=now, pro=pro) is True
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 3

    # Tick 4 hits the daily cap, counted from the runs themselves, even if tushare_cache.db is wiped.
    cache_db = Path(db.DATA) / "tushare_cache.db"
    if cache_db.exists():
        cache_db.unlink()
    _clear_cooldown(monkeypatch)
    assert event_discovery.tick(conn, now=now, pro=pro) is False
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 3
    assert not cache_db.exists()


@pytest.fixture
def discovery(conn, monkeypatch):
    """Three companies, whatever each day's forecasts and quotes say, and a clock."""
    _seed_batch(conn, [{"code": f"00000{i}.SZ", "name": f"样本{i}", "status": "ok", "total_mv_yi": 100.0, "growth": 0.05,
                        "profit_dedt": [1e8, 1e8, 1e8, 1e8], "windfall": None} for i in range(1, 4)])
    feed = dict(forecast={}, express={}, mv=dict.fromkeys(("000001", "000002", "000003"), 100.0), failing=set())

    def rows(api, day):
        for code, value in feed[api].get(day, {}).items():
            base = {"ts_code": f"{code}.SZ", "ann_date": day, "end_date": "20251231", "update_flag": "0"}
            yield base | ({"net_profit_min": value, "net_profit_max": value, "last_parent_net": 10000.0} if api == "forecast"
                          else {"n_income": value * 1e4, "yoy_net_profit": 1e8})

    class Pro:
        def query(self, api, **params):
            if api in feed["failing"] or (api, params.get("ann_date")) in feed["failing"]:
                raise market.ScreenError("取数失败")
            if api == "trade_cal":
                days = pd.bdate_range("2026-11-02", params["end_date"]).strftime("%Y%m%d")
                return pd.DataFrame({"cal_date": list(days)})
            if api == "daily_basic":
                return pd.DataFrame([{"ts_code": f"{code}.SZ", "total_mv": mv * 1e4} for code, mv in feed["mv"].items()])
            return pd.DataFrame(list(rows(api, params["ann_date"])) if api in ("forecast", "express") else [])

    monkeypatch.setattr(event_discovery, "fetch_cninfo_periodic", lambda day_iso, **kw: ([], False))
    monkeypatch.setattr(market, "cached_response", lambda api, params: None)
    monkeypatch.setattr(sources, "announcements", lambda code, days=14: ([], {}))

    def tick(day):
        _clear_cooldown(monkeypatch)
        now = datetime.fromisoformat(f"{day}T18:00:00+08:00")
        monkeypatch.setattr(db, "now", lambda: now.isoformat())
        if not event_discovery.tick(conn, now=now, pro=Pro()):
            return None
        return conn.execute("SELECT id, company_key FROM runs ORDER BY id DESC LIMIT 1").fetchone()

    return feed, tick


def test_the_week_separates_what_was_found_researched_failed_waiting_and_expired(conn, discovery):
    feed, tick = discovery
    empty = event_discovery.weekly_activity(conn)
    assert empty == dict(checks=0) and "没有检查记录" in advisor_text.discovery_line(empty)
    # The third company's profit falls: looked at, no signal.
    feed["forecast"]["20261202"] = {"000001": 30000, "000002": 25000, "000003": 5000}
    first = tick("2026-12-02")
    week = event_discovery.weekly_activity(conn)
    assert first["company_key"] == "000001"
    assert [week[k] for k in ("checks", "disclosed", "eligible", "done", "running", "failed", "waiting", "missed")] == [
        1, 3, 2, 0, 1, [], 1, []]
    # A second check that fails later does not undo the report that answered the disclosure.
    db.update_run(conn, first["id"], status="done")
    check = db.create_run(conn, "000001", "ready:x", intent="blind_second_check", status="failed")
    assert event_discovery.weekly_activity(conn)["done"] == 1
    conn.execute("DELETE FROM runs WHERE id=?", (check,))
    db.update_run(conn, first["id"], status="failed")
    feed["failing"] = {"daily_basic"}  # Without a quote nobody is priced, so nobody takes a seat, and the week says so.
    assert tick("2026-12-02") is None
    week = event_discovery.weekly_activity(conn)
    assert (week["eligible"], week["running"], week["failed"], week["waiting"], week["failures"]) == (2, 0, ["000001"], 1, 1)
    assert "可能漏检" in advisor_text.discovery_line(week)
    assert event_discovery.weekly_activity(conn, at="2027-01-02T19:00:00+08:00") == dict(checks=0)
    assert tick("2027-01-02") is None  # Its thirty days are over.
    line = advisor_text.discovery_line(event_discovery.weekly_activity(conn))
    assert "本周过期未研究 1 家（000002）" in line
    tick("2027-01-10")
    assert event_discovery.weekly_activity(conn)["missed"] == []


def test_a_waiting_company_keeps_its_place_until_a_newer_disclosure_ends_it(conn, discovery):
    feed, tick = discovery
    feed["forecast"]["20261202"] = {"000002": 25000}
    feed["mv"]["000002"] = 1000.0
    assert tick("2026-12-02") is None  # Above the multiple for now.
    # Out of the window, back under the multiple, and the cache gone: still first in line at that day's price.
    feed["mv"]["000002"] = 50.0
    (Path(db.DATA) / "tushare_cache.db").unlink(missing_ok=True)
    run = tick("2026-12-14")
    assert run["company_key"] == "000002"
    trigger = json.loads(conn.execute("SELECT request FROM runs WHERE id=?", (run["id"],)).fetchone()[0])["trigger"]
    assert (trigger["announced"], trigger["dynamic_pe"]) == ("2026-12-02", 20.0)


@pytest.mark.parametrize("api", ["forecast", "express"])
def test_a_later_disclosure_without_a_signal_ends_the_wait_even_if_it_cannot_be_read_again(discovery, api):
    feed, tick = discovery
    feed["forecast"]["20261202"] = {"000002": 25000}
    feed["mv"].clear()
    assert tick("2026-12-02") is None
    feed[api]["20261203"] = {"000002": 9000}
    assert tick("2026-12-03") is None
    feed["mv"]["000002"] = 50.0
    feed["failing"] = {(api, "20261203")}
    assert tick("2026-12-03") is None and tick("2026-12-14") is None


def test_neither_an_older_revision_nor_the_calendar_revives_a_withdrawn_signal(conn, discovery):
    feed, tick = discovery
    quotes, feed["mv"] = feed["mv"], {}
    pool = event_discovery.load_eligible_pool(conn)[1]

    def record(day, *judged):
        event_discovery._record_check(conn, datetime.fromisoformat(f"{day}T18:00:00+08:00"),
                                      dict(disclosed=[], failures=0, judged=dict(judged)))

    def waiting(day):
        return [c["code"] for c in event_discovery.candidates(conn, pool, quotes, datetime.fromisoformat(day).date())]

    base = {"ts_code": "000002.SZ", "end_date": "20251231", "last_parent_net": 10000.0, "ann_date": "20260420"}
    (key, signal), = event_discovery.judge_market_rows(
        "forecast", [base | {"net_profit_min": 25000, "net_profit_max": 25000, "update_flag": "0"}], pool, {}, set(), "20260420")
    code, period, announced, _ = key
    first, revised = (code, "forecast", period, announced, "0"), (code, "forecast", period, announced, "1")
    record("2026-04-20", (first, signal))
    assert waiting("2026-04-20") == ["000002"]
    record("2026-04-20", (revised, None))
    record("2026-04-20", (first, signal))  # The provider answers with the original again.
    assert waiting("2026-04-20") == []
    # A first quarter without a signal still speaks for the company once it is older than the wait.
    record("2026-04-20", (revised, signal), (("000002", "forecast", "2026-03-31", "2026-04-06", "0"), None))
    assert waiting("2026-04-20") == waiting("2026-05-08") == []


def test_a_loss_is_a_verdict_even_without_last_year(conn, discovery):
    pool = event_discovery.load_eligible_pool(conn)[1]
    row = {"ts_code": "000002.SZ", "ann_date": "20260420", "end_date": "20251231"}
    for source, figures in (("express", {"n_income": -1e8}), ("forecast", {"net_profit_min": -100, "net_profit_max": 50})):
        (_, signal), = event_discovery.judge_market_rows(source, [row | figures], pool, {}, set(), "20260420")
        assert signal is None


def test_companies_past_the_window_still_spend_the_daily_allowance(conn, discovery, monkeypatch):
    feed, tick = discovery
    monkeypatch.setattr(event_discovery, "DAILY_CAP", 2)
    feed["forecast"]["20261202"] = dict.fromkeys(("000001", "000002", "000003"), 25000)
    feed["mv"], quotes = {}, feed["mv"]
    assert tick("2026-12-02") is None
    feed["mv"] = quotes
    for _ in range(2):
        db.update_run(conn, tick("2026-12-14")["id"], status="failed")
    assert tick("2026-12-14") is None and event_discovery.daily_used(conn, "2026-12-14") == 2
    assert tick("2026-12-15") is not None


def test_ready_tick_reuses_close_day_budget_and_period_request_outside_pool(conn, tmp_path, monkeypatch):
    records = json.loads((DATA / "valuation-warning-reports-20261105.json").read_text())["reports"]
    report = records[0]
    body = report["body"]
    code = report["code"][:6]
    # Move publication one day earlier so the frozen card and its captured 11/04 close coexist.
    at = datetime.fromisoformat(body["market_date"] + "T18:00:00+08:00")
    monkeypatch.setattr(db, "now", lambda: at.isoformat())
    principal = api_keys.authenticate(conn, api_keys.create(conn, "ready-tick-replay"))
    bind_empty_ledger(conn, principal, tmp_path)
    quote = dict(ts_code=report["code"], trade_date=at.strftime("%Y%m%d"), close=body["valuation_calc"]["close"])

    class Replay:
        def query(self, api, **params):
            if api == "trade_cal":
                return pd.DataFrame({"cal_date": [at.strftime("%Y%m%d")]})
            assert api == "daily" and params["trade_date"] == at.strftime("%Y%m%d")
            return pd.DataFrame([quote])

    def tick(when=at):
        _clear_cooldown(monkeypatch)
        return event_discovery.tick(conn, now=when, pro=Replay())

    # An otherwise near card with an adverse stance stays on cooldown through that report period.
    earlier = body | {"period": "2026-06-30", "stance_calc": {"action": "回避"}}
    earlier_run = db.create_run(conn, code, status="done")
    db.update_run(conn, earlier_run, finished_at=at.replace(hour=16).isoformat())
    insert_captured_report(conn, earlier_run, report["code"], report["name"], earlier["period"], True, report["verdict"], earlier)
    assert not tick()
    run = db.create_run(conn, code, status="done")
    db.update_run(conn, run, finished_at=at.replace(hour=17).isoformat())
    insert_captured_report(conn, run, report["code"], report["name"], report["period"], True, report["verdict"], body)
    assert not tick(at.replace(hour=14))
    # A stale or out-of-range quote cannot trigger a run, even with the right requested trade date.
    quote["trade_date"] = "20261103"
    assert not tick()
    quote.update(trade_date=at.strftime("%Y%m%d"), close=2 * body["valuation_calc"]["close"])
    assert not tick()
    quote["close"] = body["valuation_calc"]["close"]
    assert tick()
    first_id, = conn.execute("SELECT id FROM reports WHERE run_id=?", (run,)).fetchone()
    request_id = f"ready:{code}:{report['period']}:{first_id}"
    rerun = conn.execute("SELECT id,intent,request FROM runs WHERE request_id=?", (request_id,)).fetchone()
    assert rerun["intent"] == "blind_second_check" and json.loads(rerun["request"]) == {}
    db.update_run(conn, rerun["id"], status="failed")
    assert not tick()
    # Another ordinary report on the same period is a new judgment to confirm; the same one is not checked twice.
    again = db.create_run(conn, code, status="done")
    db.update_run(conn, again, finished_at=at.replace(hour=17, minute=30).isoformat())
    insert_captured_report(conn, again, report["code"], report["name"], report["period"], True, report["verdict"], body)
    assert tick()
    second, = conn.execute("SELECT id FROM runs WHERE request_id GLOB 'ready:*' ORDER BY id DESC LIMIT 1").fetchone()
    assert second != rerun["id"]
    db.update_run(conn, second, status="failed")
    assert not tick()
    # Both discovery paths consume the same daily allowance, even after a failed run or worker restart.
    day = at.strftime("%Y%m%d")
    for candidate in (records[0]["code"][:6], records[1]["code"][:6]):
        research_queries.enqueue_blind_run(conn, f"{day}:{candidate}", code=candidate, requester=event_discovery.REQUESTER,
                                           run_request=DiscoveryScreenRun())
    assert event_discovery.daily_used(conn, at.date().isoformat()) == 4


@pytest.mark.parametrize("ready_used,new,ready,expected", [
    (0, True, True, ["ready"]), (1, True, True, ["ready"]), (2, True, True, ["new"]),
    (0, True, False, ["ready", "new"]), (2, False, True, ["new", "ready"]), (2, False, False, ["new", "ready"]),
    (4, True, True, []),
])
def test_second_checks_leave_reserved_seats_to_new_companies(conn, monkeypatch, ready_used, new, ready, expected):
    _seed_batch(conn, [{"code": "000001.SZ", "name": "样本", "status": "ok", "windfall": None}])
    _save_formal_report(conn, "603606", coverage="2026-09-30")
    now = datetime.fromisoformat("2026-12-02T18:00:00+08:00")
    monkeypatch.setattr(db, "now", lambda: now.isoformat())
    monkeypatch.setattr(event_discovery, "DAILY_CAP", 4)
    monkeypatch.setattr(event_discovery, "READY_FIRST", 2)
    monkeypatch.setattr(event_discovery, "recent_trade_days", lambda pro, at: ["20261202"])
    for i in range(ready_used):
        db.create_run(conn, f"00001{i}", request_id=f"ready:00001{i}:2026-09-30", status="done")
    asked = []
    monkeypatch.setattr(event_discovery, "_queue_new", lambda *a, **k: asked.append("new") or new)
    monkeypatch.setattr(event_discovery, "_queue_ready", lambda *a, **k: asked.append("ready") or ready)
    assert event_discovery.tick(conn, now=now, pro=object()) is (bool(expected) and (new or ready))
    assert asked == expected


def test_fetch_cninfo_periodic_reports_truncation():
    transport = httpx.MockTransport(lambda req: httpx.Response(
        200, json={"announcements": [{"secCode": "002648"}], "hasMore": True}))
    with httpx.Client(transport=transport) as session:
        rows, truncated = event_discovery.fetch_cninfo_periodic(
            "2026-01-25", end_iso="2026-01-26", session=session, max_pages=2)
    assert len(rows) == 2 and truncated is True


def test_forecast_stated_growth_must_support_positive_current_deducted_profit():
    # 002849 discloses both a current deducted profit and YoY. Only the reason is varied below.
    row = json.loads((DATA / "forecast-nonrecurring.json").read_text())["rows"]["002849.SZ"]
    pool = {"002849": {"code": row["ts_code"], "name": "002849", "status": "ok", "growth": 0.0,
                       "total_mv_yi": 20 * (row["net_profit_min"] + row["net_profit_max"]) / 2 / 1e4}}

    def selected(reason):
        return _signals("forecast", [row | {"change_reason": reason}], pool, {}, set(), row["ann_date"])

    assert selected(row["change_reason"])
    yoy = "扣除非经常性损益后的净利润同比增长71.03%。"
    assert not selected(yoy)  # No same-period base or current amount; not the no-clue fallback.
    assert not selected("本期扣除非经常性损益后的净利润较上年同期增加100万元。本期非经常性损益为1亿元。")
    assert not selected("扣除非经常性损益后的净利润预计亏损：-200万元，同比增长71.03%。")
    pool["002849"].update(years=["2024"], profit_dedt=[1000 * 1e4])
    assert selected(yoy)
    # Another metric's change in the next clause is not the deducted one, whichever mark separates them.
    for mark in "，。":
        assert selected(f"扣除非经常性损益后的净利润为1500万元{mark}营业收入同比下降20%。")
    assert not selected("扣除非经常性损益后的净利润为800万元，同比下降20%。")
    assert not selected(yoy.rstrip("。") + "，但仍亏损200万元。")
    assert not selected(yoy + "扣除非经常性损益后的净利润亏损200万元。")
    assert not selected(yoy + "非经常性损益为1亿元。")


def test_forecast_deducted_yoy_reads_losses_changes_and_comparatives():
    rows = json.loads((DATA / "forecast-nonrecurring.json").read_text())["rows"]
    # Labelled variants: prior deducted profit 10,000万, 归母 12,000万 this year against 10,000万 last year.
    pool_row = {"years": ["2024"], "profit_dedt": [10000 * 1e4]}

    def deducted(text):
        return event_discovery.forecast_deducted_yoy({"change_reason": text}, "2025-12-31", 12000.0, 10000.0, pool_row)

    assert deducted("扣除非经常性损益后的净利润为亏损：2,000万元–3,000万元。") == -math.inf
    assert deducted("非经常性损益为亏损约3,000万元。") == pytest.approx(0.5)
    assert deducted("非经常性损益较上年同期减少约5,000万元。") == pytest.approx(0.7)
    assert deducted("本期扣除非经常性损益后的净利润较上年同期增加约5,000万元。") == pytest.approx(0.5)
    assert deducted("非经常性损益约8,000万元至1.2亿元。") == pytest.approx(-0.8)
    assert deducted("扣除非经常性损益后的净利润为9,100至10,100万元。") == pytest.approx(-0.04)
    assert deducted("非经常性损益对2025年度净利润影响约1.5亿元。") == -math.inf
    assert deducted("扣除非经常性损益后的净利润同比下降约40%。") == pytest.approx(-0.4)
    assert deducted("报告期内，归属于上市公司股东的净利润比上年同期增长150%，"
                    "扣除非经常性损益后的净利润比上年同期下降30%。") == pytest.approx(-0.3)
    # Missing/short profit_dedt or non-annual periods return None rather than falling back to 归母.
    assert event_discovery.forecast_deducted_yoy(
        {"change_reason": "非经常性损益为亏损约3,000万元。"}, "2025-12-31", 12000.0, 10000.0,
        {"years": ["2024"], "profit_dedt": []},
    ) is None
    cross_basis_row = {"change_reason": "非经常性损益约2,000万元。"}
    assert event_discovery.forecast_deducted_yoy(
        cross_basis_row, "2025-12-31", 15000.0, 10000.0, {"years": ["2024"], "profit_dedt": []}
    ) is None
    assert event_discovery.forecast_deducted_yoy(
        cross_basis_row, "2025-09-30", 15000.0, 10000.0, {"years": ["2024"], "profit_dedt": [15000 * 1e4]}
    ) is None
    assert event_discovery.forecast_deducted_yoy(
        cross_basis_row, "2025-12-31", 15000.0, 10000.0, {"years": ["2024"], "profit_dedt": [15000 * 1e4]}
    ) == pytest.approx((13000.0 - 15000.0) / 15000.0)
    assert _signals("forecast",
        [{"ts_code": "000001.SZ", "ann_date": "20260120", "end_date": "20251231", "type": "预增",
          "net_profit_min": 14500.0, "net_profit_max": 15500.0, "last_parent_net": 10000.0,
          "change_reason": "非经常性损益约2,000万元。"}],
        {"000001": {"code": "000001.SZ", "name": "样本", "status": "ok", "total_mv_yi": 30.0, "growth": 0.0,
                    "years": ["2024"], "profit_dedt": [15000 * 1e4]}},
        {}, set(), "20260120",
    ) == []
    # Current non-positive deducted profit still rejects as -inf even without a prior deducted figure,
    # and explicitly stated deducted YoY still works without a same-basis prior.
    for period, series in (("2025-12-31", []), ("2025-09-30", [10000 * 1e4])):
        no_prior = {"years": ["2024"], "profit_dedt": series}
        assert event_discovery.forecast_deducted_yoy(
            {"change_reason": "扣除非经常性损益后的净利润为亏损：2,000万元–3,000万元。"}, period, 12000.0, 10000.0, no_prior
        ) == -math.inf
        assert event_discovery.forecast_deducted_yoy(
            {"change_reason": "非经常性损益对净利润影响约1.5亿元。"}, period, 12000.0, 10000.0, no_prior
        ) == -math.inf
        assert event_discovery.forecast_deducted_yoy(
            {"change_reason": "扣除非经常性损益后的净利润同比下降约40%。"}, period, 12000.0, 10000.0, no_prior
        ) == pytest.approx(-0.4)
    # 688363 with its stated deducted YoY cut: only last year's deducted profit remains, which is no current figure.
    note = rows["688363.SH"]["change_reason"]
    assert event_discovery.forecast_deducted_yoy(rows["688363.SH"], "2025-12-31", 29500, 17426.74, {}) == pytest.approx(0.78985)
    cut = note.replace("，归属于母公司所有者的扣除非经常性损益的净利润同比增长55.68%到102.29%", "")
    assert cut != note and deducted(cut) is None


def test_tick_freezes_trigger_event_for_first_discovery_forecast_and_express(conn, monkeypatch):
    from a_share_research import material as mat_mod, research
    from a_share_research.core import stock_codes
    from a_share_research.sources import Document

    captures = json.loads((DATA / "disclosure-checks.json").read_text())["tushare"]
    forecast_row = json.loads((DATA / "forecast-nonrecurring.json").read_text())["rows"]["300054.SZ"]
    express_row = captures["express"]["605016.SH"][0]
    _seed_batch(conn, [
        {"code": "605016.SH", "name": "百龙创园", "status": "ok", "total_mv_yi": 80.0, "growth": 0.15,
         "years": ["2024"], "profit_dedt": [2.4e8]},
        {"code": "300054.SZ", "name": "鼎龙股份", "status": "ok", "total_mv_yi": 143.0, "growth": 0.05,
         "years": ["2024"], "profit_dedt": [forecast_row["last_parent_net"] * 1e4]},
    ])
    cninfo_docs = {
        "605016": [Document("605016.SH", "百龙创园", "2025年度业绩快报公告", "", "2026-01-23",
                            "https://static.cninfo.com.cn/finalpage/2026-01-23/express.PDF")],
        "300054": [Document("300054.SZ", "鼎龙股份", "2025年度业绩预告", "", "2026-01-20",
                            "https://static.cninfo.com.cn/finalpage/2026-01-20/forecast.PDF")],
    }
    monkeypatch.setattr(event_discovery, "fetch_cninfo_periodic", lambda day_iso, **kw: ([], False))
    monkeypatch.setattr(market, "cached_response", lambda api, params: None)
    monkeypatch.setattr(sources, "announcements", lambda code, days=14: (cninfo_docs.get(code, []), {}))

    class DiscoveryPro:
        def query(self, api, **params):
            if api == "trade_cal":
                return pd.DataFrame({"cal_date": ["20260120", "20260122", "20260123"]})
            if api == "express":
                if params.get("ann_date") == "20260123" or params.get("ts_code") == "605016.SH":
                    return pd.DataFrame([express_row])
                return pd.DataFrame()
            if api == "forecast":
                if params.get("ann_date") == "20260120" or params.get("ts_code") == "300054.SZ":
                    return pd.DataFrame([forecast_row])
                return pd.DataFrame()
            if api == "daily_basic":
                return pd.DataFrame([{"ts_code": "605016.SH", "total_mv": 8e5}, {"ts_code": "300054.SZ", "total_mv": 1.43e6}])
            if api == "income":
                return pd.DataFrame(captures["income"].get(params.get("ts_code"), []))
            return pd.DataFrame()

    pro = DiscoveryPro()
    monkeypatch.setattr(market, "client", lambda: pro)
    now = datetime.fromisoformat("2026-01-23T18:00:00+08:00")
    assert event_discovery.tick(conn, now=now, pro=pro) is True
    _clear_cooldown(monkeypatch)
    assert event_discovery.tick(conn, now=now, pro=pro) is True

    rows = conn.execute("SELECT code, request FROM runs WHERE kind='research' ORDER BY id").fetchall()
    assert [r["code"] for r in rows] == ["605016", "300054"]
    for row, expected_prefix in zip(rows, ("X.express.605016.", "X.forecast.300054.")):
        frozen = json.loads(row["request"])["events"]
        assert len(frozen) == 1 and frozen[0]["id"] == 0 and frozen[0]["kind"] == "forecast"
        ts_code = stock_codes.to_tushare_stock_code(row["code"])
        report_doc = Document(ts_code, row["code"], "2025年半年度报告", "2025-06-30", "2025-08-20", "")
        mat = mat_mod.Material(row["code"], row["code"], report_doc, {}, {}, [], "2026-01-23",
                               {"catalog": {"D0": report_doc.info()}, "gaps": []})
        listed = research.scan_events(conn, mat, frozen)
        assert len(listed) == 1 and listed[0]["disclosure_facts"]["rows"]
        assert any(r["id"].startswith(expected_prefix) for r in mat.table)

    # Deduplicates synthetic id=0 trigger event against an open scan_events row sharing the same URL.
    scan_id = conn.execute("INSERT INTO scans(status, requested_at) VALUES ('done', ?)", (db.now(),)).lastrowid
    conn.execute(
        "INSERT INTO scan_events(scan_id, code, doc_key, title, announced, url, kind, severity, detected_at, action) "
        "VALUES (?, '605016', 'k1', '2025年度业绩快报公告', '2026-01-23', ?, 'forecast', 2, ?, 'deferred')",
        (scan_id, cninfo_docs["605016"][0].url, db.now()),
    )
    frozen_express = json.loads(rows[0]["request"])["events"]
    doc = Document("605016.SH", "百龙创园", "2025年半年度报告", "2025-06-30", "2025-08-20", "")
    mat = mat_mod.Material("605016", "百龙创园", doc, {}, {}, [], "2026-01-23",
                           {"catalog": {"D0": doc.info()}, "gaps": []})
    deduped = research.scan_events(conn, mat, frozen_express)
    assert len(deduped) == 1 and deduped[0]["id"] > 0

    # Transient cninfo lookup failure must not block queuing a discovered candidate.
    assert event_discovery._trigger_events(
        {"code": "605016", "source": "express", "period": "2025-12-31", "announced": "2026-01-23"},
        announcements=lambda code, days=14: (_ for _ in ()).throw(RuntimeError("cninfo down")),
    ) == []
