"""Unit and real-fixture tests for slow-lane Signal A event discovery."""

from contextlib import closing
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path

import pandas as pd
import pytest

from a_share_research import db, event_discovery, market, service
from a_share_research.policy import registry
from support.policy import scoped_parameters
from support.valuation import BODY, RECORD

DATA = Path(__file__).resolve().parent / "data"


@pytest.fixture(autouse=True)
def _reset_cooldown():
    event_discovery.reset_cooldown()
    yield
    event_discovery.reset_cooldown()


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATA", tmp_path)
    with closing(db.migrate_database(tmp_path / "app.db")) as connection:
        params = scoped_parameters(untradable_boards=["STAR"])
        manifest = registry.register(connection, params)
        registry.activate(connection, manifest["identity"], expected_id=0, request_id="policy", reason="fixture")
        yield connection


def _seed_batch(conn, rows, *, small_rows=None, as_of="20261130"):
    universe = {"rows": rows}
    if small_rows is not None:
        universe["small"] = {"rows": small_rows}
    conn.execute(
        "INSERT INTO batches(status, created_at, frozen_at, as_of, rule, universe, q20, q5, s10, sq3) "
        "VALUES ('frozen', ?, ?, ?, '{}', ?, '[]', '[]', '[]', '[]')",
        (db.now(), db.now(), as_of, json.dumps(universe, ensure_ascii=False)),
    )


def _save_formal_report(conn, code, *, coverage, holdings_context=False, passed=True, status="done"):
    run_id = service.submit(conn, code, f"seed-{code}-{coverage}-{holdings_context}", holdings_context=holdings_context)
    body = deepcopy(BODY)
    body["code"] = f"{code}.SH" if code.startswith("6") else f"{code}.SZ"
    body["period"] = coverage
    for row in body["table"]:
        if row["id"].startswith("T."):
            row["values"][coverage] = "1.00"
    db.save_report(conn, run_id, code, code, coverage, passed, RECORD["verdict"], body)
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
    # Real forecast rows: 603960 (-51%.. -39% pre-decrease -> rejected), 300024 (loss -> rejected).
    # 688256 is STAR (excluded from pool), plus synthetic positive turnaround/inflection variants in U.
    pool = {
        "603960": {"code": "603960.SH", "name": "克来机电", "status": "ok", "total_mv_yi": 50.0, "growth": 0.10, "profit_dedt": [4e7, 5e7, 5e7, 5.5e7]},
        "300024": {"code": "300024.SZ", "name": "机器人", "status": "ok", "total_mv_yi": 200.0, "growth": 0.05, "profit_dedt": [1e8, 1e8, 1e8, 1e8]},
        "002468": {"code": "002468.SZ", "name": "申通快递", "status": "ok", "total_mv_yi": 180.0, "growth": 0.15, "profit_dedt": [5e8, 6e8, 7e8, 8e8]},
        "000002": {"code": "000002.SZ", "name": "减速样本", "status": "ok", "total_mv_yi": 100.0, "growth": 0.45, "profit_dedt": [5e8, 6e8, 7e8, 8e8]},
        "000003": {"code": "000003.SZ", "name": "高估值样本", "status": "ok", "total_mv_yi": 500.0, "growth": 0.05, "profit_dedt": [1e8, 1e8, 1e8, 1e8]},
    }
    rows = [
        *disclosures["forecast"]["603960.SH"],  # ann_date 20260123, negative YoY
        *disclosures["forecast"]["688256.SH"],  # STAR not in pool
        {
            "ts_code": "002468.SZ", "ann_date": "20260123", "end_date": "20251231", "type": "预增",
            "net_profit_min": 120000.0, "net_profit_max": 140000.0, "last_parent_net": 80000.0, "update_flag": "0",
        },  # +62.5% YoY, +47.5pp acc, dynamic PE ~13.8 -> passes
        {
            "ts_code": "000002.SZ", "ann_date": "20260123", "end_date": "20251231", "type": "略增",
            "net_profit_min": 108000.0, "net_profit_max": 112000.0, "last_parent_net": 80000.0, "update_flag": "0",
        },  # +37.5% YoY vs 45% baseline -> negative acceleration -> rejected
        {
            "ts_code": "000003.SZ", "ann_date": "20260123", "end_date": "20251231", "type": "预增",
            "net_profit_min": 20000.0, "net_profit_max": 22000.0, "last_parent_net": 10000.0, "update_flag": "0",
        },  # +110% YoY, but 500 / 2.1 = 238x PE > 60 -> rejected
    ]
    cands = event_discovery.evaluate_forecast_rows(rows, pool, covered={}, excluded=set(), trade_day="20260123")
    assert [c["code"] for c in cands] == ["002468"]
    assert cands[0]["yoy"] == pytest.approx(0.625)
    assert cands[0]["acceleration"] == pytest.approx(0.475)
    assert cands[0]["dynamic_pe"] == pytest.approx(13.85, abs=0.05)


def test_evaluate_express_rows_with_real_captured_express():
    disclosures = json.loads((DATA / "disclosure-checks.json").read_text())["tushare"]
    # Real 605016.SH express: n_income=3.658亿 vs yoy_net_profit=2.456亿 (+48.9% YoY).
    # Real 601009.SH express: +8.08% YoY -> below MIN_YOY (rejected).
    pool = {
        "605016": {"code": "605016.SH", "name": "百龙创园", "status": "ok", "total_mv_yi": 80.0, "growth": 0.15, "profit_dedt": [1.5e8, 1.8e8, 2.0e8, 2.4e8]},
        "601009": {"code": "601009.SH", "name": "样本银行", "status": "ok", "total_mv_yi": 1000.0, "growth": 0.05, "profit_dedt": [180e8, 190e8, 200e8, 201e8]},
    }
    rows = [*disclosures["express"]["605016.SH"], *disclosures["express"]["601009.SH"]]
    cands = event_discovery.evaluate_express_rows(rows, pool, covered={}, excluded=set(), trade_day="20260123")
    assert [c["code"] for c in cands] == ["605016"]
    assert cands[0]["yoy"] == pytest.approx(365783200.0 / 245598500.0 - 1, rel=1e-3)
    assert cands[0]["dynamic_pe"] == pytest.approx(80.0 / 3.657832, rel=1e-2)


def test_periodic_cninfo_intersection_and_single_quarter_inflection():
    screen_fin = json.loads((DATA / "screen-financials.json").read_text())["companies"]["002648.SZ"]
    ind_df = pd.DataFrame(screen_fin["indicator"])
    inc_df = pd.DataFrame(screen_fin["income"])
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
    assert event_discovery.periodic_indicator_precheck(ind_df, "2026-06-30", as_of="20260815")

    cand = event_discovery.evaluate_periodic_signal("002648", pool["002648"], "2026-06-30", "2026-08-15", ind_df, inc_df)
    assert cand is not None
    assert cand["source"] == "periodic"
    assert cand["yoy"] > 1.5
    assert 0 < cand["dynamic_pe"] <= event_discovery.MAX_DYNAMIC_PE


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


def test_tick_queues_one_per_tick_caps_daily_at_3_and_respects_cooldown(conn, monkeypatch):
    _seed_batch(
        conn,
        [
            {"code": f"00000{i}.SZ", "name": f"样本{i}", "status": "ok", "total_mv_yi": 100.0, "growth": 0.05,
             "profit_dedt": [1e8, 1e8, 1e8, 1e8]}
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
            return pd.DataFrame()

    monkeypatch.setattr(event_discovery, "fetch_cninfo_periodic", lambda day_iso, **kw: [])
    monkeypatch.setattr(market, "cached_response", lambda api, params: None)
    now = datetime.fromisoformat("2026-12-02T18:00:00+08:00")
    pro = StubPro()

    # Tick 1 queues top 1 (000004).
    assert event_discovery.tick(conn, now=now, pro=pro) is True
    runs = conn.execute("SELECT id, code, request_id, status FROM runs ORDER BY id").fetchall()
    assert len(runs) == 1
    assert runs[0]["request_id"] == service._request_key("event-discovery", "20261202:000004")

    # Immediate tick within cooldown does nothing.
    assert event_discovery.tick(conn, now=now, pro=pro) is False

    # Tick 2 & 3 queue 000003 and 000002 (even if run 1 failed, it stays excluded & counts toward daily cap).
    db.update_run(conn, runs[0]["id"], status="failed")
    event_discovery.reset_cooldown()
    assert event_discovery.tick(conn, now=now, pro=pro) is True
    event_discovery.reset_cooldown()
    assert event_discovery.tick(conn, now=now, pro=pro) is True
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 3

    # Tick 4 hits daily cap of 3 even if tushare_cache.db is wiped (computed directly from runs).
    cache_db = Path(db.DATA) / "tushare_cache.db"
    if cache_db.exists():
        cache_db.unlink()
    event_discovery.reset_cooldown()
    assert event_discovery.tick(conn, now=now, pro=pro) is False
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 3
    assert not cache_db.exists()


def test_tick_handles_upstream_failure_without_raising(conn, monkeypatch):
    _seed_batch(conn, [{"code": "000001.SZ", "name": "样本", "status": "ok", "total_mv_yi": 100.0, "growth": 0.05}])
    monkeypatch.setattr(event_discovery, "latest_trade_day", lambda pro, at: (_ for _ in ()).throw(RuntimeError("boom")))
    assert event_discovery.tick(conn, now=datetime.fromisoformat("2026-12-02T18:00:00+08:00"), pro=object()) is False
