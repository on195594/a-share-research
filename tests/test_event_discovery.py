"""Unit and real-fixture tests for slow-lane Signal A event discovery."""

from contextlib import closing
from copy import deepcopy
from datetime import datetime
from decimal import Decimal
import json
import math
from pathlib import Path

import httpx
import pandas as pd
import pytest

from support.continuation import insert_captured_report
from a_share_research.report import DiscoveryScreenRun
from a_share_research import api_keys, consensus_backfill, db, event_discovery, market, research_queries, service, sources, worker
from a_share_research.policy import registry, state
from support import accounts
from support.policy import bind_empty_ledger, scoped_parameters
from support.valuation import BODY, RECORD

DATA = Path(__file__).resolve().parent / "data"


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


def test_eligible_pool_rejects_board_permissions_from_a_tampered_manifest(conn):
    _seed_batch(conn, [{"code": "688256.SH", "status": "ok"}])
    # Corruption variant of the installed test policy: change its boards while retaining the signed-off identity.
    conn.execute("DROP TRIGGER policy_versions_no_update")
    conn.execute("UPDATE policy_versions SET manifest=json_set(manifest, '$.parameters.untradable_boards', json('[]'))")
    with pytest.raises(state.PolicyError, match="政策身份内容哈希不一致") as error:
        event_discovery.load_eligible_pool(conn)
    assert error.value.status == 409


def test_historical_nonseat_trap_is_read_from_frozen_factors(conn):
    from support.batches import LARGE_RULE as RULE

    # Batch 3 U recorded these factors for 株冶集团. Nonseat rows lacked a persisted windfall field.
    row = {"code": "600961.SH", "status": "ok", "growth": 1.5721894490314785, "pe": 6.5594}
    _seed_batch(conn, [row], rule=RULE)
    _, pool = event_discovery.load_eligible_pool(conn)
    assert pool["600961"]["windfall"] == RULE["windfall_flag"]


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
    cands = event_discovery.evaluate_forecast_rows(
        rows, pool, covered={}, excluded=set(), trade_day=["20260123", "20260130", "20260131"],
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
    cands = event_discovery.evaluate_express_rows(rows, pool, covered={}, excluded=set(), trade_day="20260123")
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

    assert discover() is None
    cand = discover()
    assert cand is not None
    assert cand["source"] == "periodic"
    assert cand["yoy"] > 1.5
    assert 0 < cand["dynamic_pe"] <= event_discovery.MAX_DYNAMIC_PE
    assert discover(100000) is None
    pool["002648"]["growth"] = 20
    assert discover() is None
    assert calls.count(api) == 2 and len(calls) == 3


def test_periodic_budget_advances_past_unavailable_companies(conn, monkeypatch):
    now = datetime.fromisoformat("2026-08-17T16:00:00+08:00")
    codes = [f"{i:06}" for i in range(1, 62)]
    matched = {c: {"period": "2026-06-30", "announced": "2026-08-15"} for c in codes}
    pool = {c: {"total_mv_yi": 100} for c in codes}
    calls = []

    class Missing:
        def query(self, api, **params):
            calls.append(params["ts_code"][:6])
            return pd.DataFrame()

    def batch():
        calls.clear()
        assert not list(event_discovery._periodic_batch(Missing(), matched, pool, {}, "20260817", now))
        return calls.copy()

    assert batch() == codes[:60]
    assert batch()[0] == codes[60]
    _clear_cooldown(monkeypatch)
    clock = iter([0, 44, 45])
    monkeypatch.setattr(event_discovery.time, "monotonic", lambda: next(clock))
    assert batch() == codes[:1]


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

    # Tick 4 hits daily cap of 3 even if tushare_cache.db is wiped (computed directly from runs).
    cache_db = Path(db.DATA) / "tushare_cache.db"
    if cache_db.exists():
        cache_db.unlink()
    _clear_cooldown(monkeypatch)
    assert event_discovery.tick(conn, now=now, pro=pro) is False
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 3
    assert not cache_db.exists()


def test_tick_propagates_unexpected_error_to_worker_slow_lane(conn, monkeypatch):
    _seed_batch(conn, [{"code": "000001.SZ", "name": "样本", "status": "ok", "total_mv_yi": 100.0, "growth": 0.05}])
    monkeypatch.setattr(consensus_backfill, "tick", lambda: False)
    monkeypatch.setattr(worker.screening, "tick", lambda connection: False)
    monkeypatch.setattr(event_discovery, "DISCLOSURE_PRIORITY_HOUR", -1)
    monkeypatch.setattr(event_discovery, "recent_trade_days", lambda pro, at: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):
        event_discovery.tick(conn, now=datetime.fromisoformat("2026-12-02T18:00:00+08:00"), pro=object())
    _clear_cooldown(monkeypatch)
    called = []

    def fail(connection):
        called.append(True)
        raise RuntimeError("boom")

    monkeypatch.setattr(event_discovery, "tick", fail)
    assert worker.run_once(conn, "slow") is False
    assert called == [True]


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
    request_id = f"ready:{code}:{report['period']}"
    rerun = conn.execute("SELECT id,intent,request FROM runs WHERE request_id=?", (request_id,)).fetchone()
    assert rerun["intent"] == "blind_second_check" and json.loads(rerun["request"]) == {}
    db.update_run(conn, rerun["id"], status="failed")
    assert not tick()
    # Both discovery paths consume the same daily allowance, even after a failed run or worker restart.
    day = at.strftime("%Y%m%d")
    codes = [records[0]["code"][:6], records[1]["code"][:6]]
    for candidate in codes:
        research_queries.enqueue_blind_run(conn, f"{day}:{candidate}", code=candidate, requester=event_discovery.REQUESTER,
                                           run_request=DiscoveryScreenRun())
    submitted, used = event_discovery.submitted_state(conn, [day], codes, today_iso=at.date().isoformat())
    assert submitted == {(day, candidate) for candidate in codes}
    assert used == event_discovery.DAILY_CAP


@pytest.mark.parametrize("excluded_by", ["held", "confirmed_pair"])
def test_ready_rerun_skips_holdings_and_confirmed_pairs(conn, tmp_path, excluded_by):
    reports = json.loads((DATA / "valuation-warning-reports-20261105.json").read_text())["reports"]
    first = reports[0]
    code = first["code"][:6]
    principal = api_keys.authenticate(conn, api_keys.create(conn, "ready-eligibility-replay"))
    bind_empty_ledger(conn, principal, tmp_path)
    # Use a structural holding at the captured stock price for the held variant.
    price = first["body"]["valuation_calc"]["close"]
    if excluded_by == "held":
        sha = conn.execute("SELECT opening_evidence FROM account_books").fetchone()[0]
        book = conn, principal, tmp_path / "account-evidence", sha
        batch = accounts.batch(book, events=[accounts.buy(code=code, price=price)], positions={code: 100},
                               cash=str(10000 - 100 * price))
        assert accounts.submit(book, batch)["status"] == "posted"
    for i, report in enumerate([first, reports[2]] if excluded_by == "confirmed_pair" else [first]):
        intent = "blind_second_check" if i == 1 else "continuation"
        run = db.create_run(conn, code, status="done", intent=intent, created_at=report["created_at"])
        db.update_run(conn, run, finished_at=report["created_at"], identity='{"contract":26}')
        insert_captured_report(conn, run, report["code"], report["name"], report["period"], True, report["verdict"], report["body"])

    class Replay:
        def query(self, api, **params):
            assert api == "daily"
            return pd.DataFrame([dict(ts_code=first["code"], trade_date=params["trade_date"], close=price)])

    day = datetime.fromisoformat(first["body"]["market_date"]).date()
    assert not event_discovery._queue_ready(conn, [code], day, Replay())
    assert not conn.execute("SELECT id FROM runs WHERE request_id GLOB 'ready:*'").fetchone()


@pytest.mark.parametrize("prior", ["ordinary", "legacy", "independent", "same_second", "single_independent"])
def test_near_pair_can_use_one_independent_slot_without_date_cutoff(conn, tmp_path, monkeypatch, prior):
    # Replay the 12/09 BYD close and waiting prices without the retired AUTO_PAIR_FROM gate.
    principal = api_keys.authenticate(conn, api_keys.create(conn, "ready-multi"))
    bind_empty_ledger(conn, principal, tmp_path)
    at = datetime.fromisoformat("2026-12-15T18:00:00+08:00")
    monkeypatch.setattr(db, "now", at.isoformat)
    prices = [70.33506513782018] if prior == "single_independent" else [70.33506513782018, 70.4085178139415]
    for i, price in enumerate(prices):
        start = at.replace(day=14 if i == 0 and prior == "legacy" else 15, hour=12 + i)
        intent = "blind_second_check" if i == 0 and prior in ("independent", "single_independent") else "continuation"
        run = db.create_run(conn, "002594", status="done", intent=intent, created_at=start.isoformat())
        finished = at if i == 1 and prior == "same_second" else start.replace(minute=1)
        db.update_run(conn, run, finished_at=finished.isoformat())
        body = {"stance_calc": {"action": "等价格", "price": price, "valid_until": "2027-06-08"}}
        insert_captured_report(conn, run, "002594.SZ", "比亚迪", "2026-09-30", True, "需要谨慎", body)

    class Replay:
        def query(self, api, **params):
            return pd.DataFrame([dict(ts_code="002594.SZ", trade_date=params["trade_date"], close=71.56)])

    def queue():
        return event_discovery._queue_ready(conn, ["002594"], at.date(), Replay())

    expected = prior != "same_second"
    assert queue() is expected
    if expected:
        row, = conn.execute("SELECT * FROM runs WHERE request_id='ready:002594:2026-09-30'")
        assert row["intent"] == "blind_second_check" and json.loads(row["request"]) == {}
        db.update_run(conn, row["id"], status="failed")
        assert not queue()


def test_tick_prioritizes_ready_check_over_discovery_and_respects_daily_cap(conn, tmp_path, monkeypatch):
    principal = api_keys.authenticate(conn, api_keys.create(conn, "ready-beats-discovery"))
    bind_empty_ledger(conn, principal, tmp_path)
    at = datetime.fromisoformat("2026-12-02T18:00:00+08:00")
    monkeypatch.setattr(db, "now", at.isoformat)
    _seed_batch(conn, [
        {"code": "000001.SZ", "name": "事件一", "status": "ok", "total_mv_yi": 100.0, "growth": 0.05,
         "profit_dedt": [1e8, 1e8, 1e8, 1e8]},
        {"code": "000002.SZ", "name": "事件二", "status": "ok", "total_mv_yi": 100.0, "growth": 0.05,
         "profit_dedt": [1e8, 1e8, 1e8, 1e8]},
    ])
    for code, name in (("600036", "招商银行"), ("002594", "比亚迪")):
        run = db.create_run(conn, code, status="done", created_at="2026-12-01T12:00:00+08:00")
        db.update_run(conn, run, finished_at="2026-12-01T12:01:00+08:00")
        ticker = f"{code}.SH" if code.startswith("6") else f"{code}.SZ"
        body = {"stance_calc": {"action": "等价格", "price": 50.0, "valid_until": "2027-06-08"}}
        insert_captured_report(conn, run, ticker, name, "2026-09-30", True, "需要谨慎", body)

    class StubPro:
        def query(self, api, **params):
            if api == "trade_cal":
                return pd.DataFrame({"cal_date": ["20261202"]})
            if api == "daily":
                return pd.DataFrame([
                    {"ts_code": "600036.SH", "trade_date": "20261202", "close": 48.0},
                    {"ts_code": "002594.SZ", "trade_date": "20261202", "close": 49.0},
                ])
            if api == "forecast":
                return pd.DataFrame([
                    {"ts_code": f"00000{i}.SZ", "ann_date": "20261202", "end_date": "20251231", "type": "预增",
                     "net_profit_min": 20000 + i * 5000, "net_profit_max": 22000 + i * 5000,
                     "last_parent_net": 10000.0, "update_flag": "0"}
                    for i in (1, 2)
                ])
            return pd.DataFrame()

    monkeypatch.setattr(event_discovery, "fetch_cninfo_periodic", lambda day_iso, **kw: ([], False))
    monkeypatch.setattr(market, "cached_response", lambda api, params: None)
    monkeypatch.setattr(sources, "announcements", lambda code, days=14: ([], {}))
    pro = StubPro()

    # Tick 1 queues the closest ready check (600036) before any discovery candidate.
    _clear_cooldown(monkeypatch)
    assert event_discovery.tick(conn, now=at, pro=pro) is True
    first = conn.execute("SELECT code, intent, request_id FROM runs WHERE status='queued' ORDER BY id").fetchall()
    assert [(r["code"], r["intent"], r["request_id"]) for r in first] == [
        ("600036", "blind_second_check", "ready:600036:2026-09-30")
    ]
    # Tick 2 queues the remaining ready check (002594), still ahead of discovery.
    _clear_cooldown(monkeypatch)
    assert event_discovery.tick(conn, now=at, pro=pro) is True
    # Tick 3 fills the shared daily cap with discovery (000002).
    _clear_cooldown(monkeypatch)
    assert event_discovery.tick(conn, now=at, pro=pro) is True
    queued = conn.execute("SELECT code, intent FROM runs WHERE status='queued' ORDER BY id").fetchall()
    assert [(r["code"], r["intent"]) for r in queued] == [
        ("600036", "blind_second_check"),
        ("002594", "blind_second_check"),
        ("000002", "discovery_screen"),
    ]
    # Add another near single-card candidate; daily cap of 3 must block it.
    extra = db.create_run(conn, "600519", status="done", created_at="2026-12-01T12:00:00+08:00")
    db.update_run(conn, extra, finished_at="2026-12-01T12:01:00+08:00")
    insert_captured_report(conn, extra, "600519.SH", "贵州茅台", "2026-09-30", True, "需要谨慎",
                           {"stance_calc": {"action": "等价格", "price": 50.0, "valid_until": "2027-06-08"}})
    _clear_cooldown(monkeypatch)
    assert event_discovery.tick(conn, now=at, pro=pro) is False


def test_tick_uses_previous_close_before_afternoon_close(conn, tmp_path, monkeypatch):
    principal = api_keys.authenticate(conn, api_keys.create(conn, "ready-morning"))
    bind_empty_ledger(conn, principal, tmp_path)
    at = datetime.fromisoformat("2026-11-04T10:00:00+08:00")
    run = db.create_run(conn, "600036", status="done", created_at="2026-11-03T19:00:00+08:00")
    db.update_run(conn, run, finished_at="2026-11-03T20:00:00+08:00")
    insert_captured_report(conn, run, "600036.SH", "招商银行", "2026-09-30", True, "需要谨慎",
                           {"stance_calc": {"action": "等价格", "price": 45.0, "valid_until": "2027-06-08"}})
    queried_days = []

    class MorningPro:
        def query(self, api, **params):
            if api == "trade_cal":
                return pd.DataFrame({"cal_date": ["20261103", "20261104"]})
            assert api == "daily"
            queried_days.append(params["trade_date"])
            return pd.DataFrame([{"ts_code": "600036.SH", "trade_date": params["trade_date"], "close": 44.0}])

    _clear_cooldown(monkeypatch)
    assert event_discovery.tick(conn, now=at, pro=MorningPro()) is True
    assert queried_days == ["20261103"]
    row = conn.execute("SELECT intent, request_id FROM runs WHERE request_id='ready:600036:2026-09-30'").fetchone()
    assert row["intent"] == "blind_second_check"


def test_automatic_check_prioritizes_an_at_price_candidate_over_an_earlier_near_one(conn, tmp_path):
    principal = api_keys.authenticate(conn, api_keys.create(conn, "ready-priority"))
    bind_empty_ledger(conn, principal, tmp_path)
    # Dec 14 closes; synthetic at-price threshold for 招商银行. The second page holds the better match.
    quotes = [('002594.SZ', '比亚迪', 77.15, 70.51884068156066), ('600036.SH', '招商银行', 42.85, 42.85)]
    for ticker, name, _, threshold in quotes:
        run = db.create_run(conn, ticker[:6], status="done", created_at="2026-12-14T12:00:00+08:00")
        db.update_run(conn, run, finished_at="2026-12-14T12:01:00+08:00")
        body = {"stance_calc": {"action": "等价格", "price": threshold, "valid_until": "2027-06-08"}}
        insert_captured_report(conn, run, ticker, name, "2026-09-30", True, "需要谨慎", body)

    class Replay:
        def query(self, api, **params):
            page = params['offset'] // params['limit']
            ticker, _, close, _ = quotes[page]
            rows = [dict(ts_code=ticker, trade_date='20261214', close=close)]
            if not page:
                rows.extend(dict(ts_code=f'{i:06}.SH', trade_date='20261214', close=1) for i in range(4999))
            return pd.DataFrame(rows)

    day = datetime.fromisoformat('2026-12-14').date()
    assert event_discovery._queue_ready(conn, ['002594', '600036'], day, Replay())
    assert conn.execute("SELECT request_id FROM runs WHERE status='queued'").fetchone()[0] == 'ready:600036:2026-09-30'


def test_ready_rerun_checks_board_permissions_and_account_evidence(conn, tmp_path):
    fixture = DATA.parent / "policy/fixtures/monitor/research-card-stance.json"
    card = json.loads(fixture.read_text())["card"]
    code = card["code"]
    assert code == "688578"
    principal = api_keys.authenticate(conn, api_keys.create(conn, "ready-board-replay"))
    bind_empty_ledger(conn, principal, tmp_path)
    # This capture includes the v2 hurdle in the valuation at the report close.
    current = card["current"]
    body = {"stance_calc": card["stance_calc"], "valuation_calc": current["valuation"]}
    run = db.create_run(conn, code, status="done")
    db.update_run(conn, run, finished_at=card["created_at"])
    insert_captured_report(conn, run, code, card["name"], card["period"], True, card["verdict"], body)
    day = datetime.fromisoformat(current["last_close_date"]).date()

    class Replay:
        def query(self, api, **params):
            assert api == "daily" and params["trade_date"] == day.strftime("%Y%m%d")
            return pd.DataFrame([dict(ts_code=f"{code}.SH", trade_date=params["trade_date"], close=current["last_close"])])

    assert not event_discovery._queue_ready(conn, [code], day, Replay())
    assert not conn.execute("SELECT id FROM runs WHERE request_id GLOB 'ready:*'").fetchone()
    activation, _ = registry.active_policy(conn)
    registry.adjust(conn, {"untradable_boards": ["BSE"]}, expected_id=activation["id"], request_id="star-permitted")
    assert event_discovery._queue_ready(conn, [code], day, Replay())


def test_lookback_dedup_financial_cache_and_conditional_report_rc(conn, monkeypatch):
    disclosures = json.loads((DATA / "disclosure-checks.json").read_text())["tushare"]
    screen_fin = json.loads((DATA / "screen-financials.json").read_text())["companies"]["002648.SZ"]
    _seed_batch(
        conn,
        [
            {"code": "605016.SH", "name": "百龙创园", "status": "ok", "total_mv_yi": 80.0, "growth": 0.15},
            {"code": "002648.SZ", "name": "卫星化学", "status": "ok", "total_mv_yi": 838.79, "growth": 0.2738},
        ],
    )
    # Blind run created AFTER 605016 announcement must skip 605016 via recent_blind_run_days even without formal report.
    service.submit(conn, "605016", "manual-blind-after-ann")
    recent_days = event_discovery.recent_blind_run_days(conn)
    _, pool_only = event_discovery.load_eligible_pool(conn)
    assert event_discovery.evaluate_express_rows(
        disclosures["express"]["605016.SH"], pool_only, covered={}, excluded=set(),
        trade_day="20260123", recent_blind_days=recent_days,
    ) == []

    fin_calls = []
    rc_calls = []

    class LookbackPro:
        def query(self, api, **params):
            if api == "trade_cal":
                return pd.DataFrame({"cal_date": ["20260813", "20260814", "20260817"]})
            if api == "daily_basic":
                return pd.DataFrame([{"ts_code": "002648.SZ", "total_mv": 8387900.0}])
            if api == "fina_indicator":
                fin_calls.append(params["ts_code"])
                return pd.DataFrame(screen_fin["indicator"])
            if api == "income":
                return pd.DataFrame(screen_fin["income"])
            return pd.DataFrame()

    # Weekend announcement on Saturday 2026-08-15 caught by Monday 2026-08-17 lookback window.
    q2_ann = {
        "secCode": "002648", "secName": "卫星化学", "announcementTitle": "2026年半年度报告",
        "announcementTime": int(datetime.fromisoformat("2026-08-15T18:00:00+08:00").timestamp() * 1000),
    }
    monkeypatch.setenv("TUSHARE_CACHE", "1")
    monkeypatch.setattr(event_discovery, "fetch_cninfo_periodic", lambda day_iso, **kw: ([q2_ann], False))
    monkeypatch.setattr(sources, "report_rc_window", lambda day_iso, **kw: rc_calls.append(day_iso) or {"rows": []})

    assert event_discovery.DISCLOSURE_PRIORITY_HOUR == 20
    now_mon = datetime.fromisoformat("2026-08-17T18:00:00+08:00")
    # Hour 20 skips periodic fetches for the evening disclosure scan priority window; hour 16 proceeds.
    ranked_20, _ = event_discovery.discover(
        conn, "20260817", lookback_days=["20260813", "20260814", "20260815", "20260816", "20260817"],
        today_iso="2026-08-17", now=now_mon.replace(hour=20), pro=LookbackPro(),
    )
    assert ranked_20 == [] and fin_calls == []

    # A live tick can cross into the disclosure window while collecting announcements.
    class Clock(datetime):
        at = now_mon.replace(hour=19, minute=59, second=59)

        @classmethod
        def now(cls, tz):
            return cls.at

    def at_twenty(*args, **kwargs):
        Clock.at = now_mon.replace(hour=20)
        return [q2_ann], False

    with monkeypatch.context() as patch:
        patch.setattr(event_discovery, "datetime", Clock)
        patch.setattr(event_discovery, "fetch_cninfo_periodic", at_twenty)
        assert not event_discovery.tick(conn, pro=LookbackPro())
        assert fin_calls == []
    _clear_cooldown(monkeypatch)
    ranked, used = event_discovery.discover(
        conn, "20260817", lookback_days=["20260813", "20260814", "20260815", "20260816", "20260817"],
        today_iso="2026-08-17", now=now_mon.replace(hour=16), pro=LookbackPro(),
    )
    assert used == 0
    # 002648 weekend periodic filing captured; single candidate (no tie) -> report_rc not called.
    assert [c["code"] for c in ranked] == ["002648"]
    assert ranked[0]["announced"] == "2026-08-15"
    assert rc_calls == []
    assert fin_calls == ["002648.SZ"]

    # Second discover without submitting uses complete historical tables (zero additional fina_indicator fetches).
    ranked2, _ = event_discovery.discover(
        conn, "20260817", lookback_days=["20260815", "20260816", "20260817"],
        today_iso="2026-08-17", now=now_mon, pro=LookbackPro(),
    )
    assert [c["code"] for c in ranked2] == ["002648"]
    assert fin_calls == ["002648.SZ"]

    # A malformed timestamp cannot suppress a valid filing. Exhausted fetches cannot hide a warm candidate.
    broken = q2_ann | {"announcementTime": q2_ann["announcementTime"] * 1000}
    with monkeypatch.context() as patch:
        patch.setattr(event_discovery, "fetch_cninfo_periodic", lambda *a, **kw: ([broken, q2_ann], False))
        patch.setattr(event_discovery, "MAX_PERIODIC_FETCHES", 0)
        warm, _ = event_discovery.discover(conn, "20260817", now=now_mon, pro=LookbackPro())
        assert [c["code"] for c in warm] == ["002648"]
        assert fin_calls == ["002648.SZ"]

    # Queue via tick: uses announcement day request_id (20260815:002648), so next day lookback won't resubmit.
    assert event_discovery.tick(conn, now=now_mon, pro=LookbackPro()) is True
    submitted_row = conn.execute("SELECT request_id FROM runs WHERE code='002648'").fetchone()
    assert submitted_row["request_id"] == research_queries.request_key("event-discovery", "20260815:002648")
    _clear_cooldown(monkeypatch)
    ranked_tue, _ = event_discovery.discover(
        conn, "20260817", lookback_days=["20260815", "20260816", "20260817"],
        today_iso="2026-08-18", now=datetime.fromisoformat("2026-08-18T18:00:00+08:00"), pro=LookbackPro(),
    )
    assert ranked_tue == []


def test_fetch_cninfo_periodic_reports_truncation():
    transport = httpx.MockTransport(lambda req: httpx.Response(
        200, json={"announcements": [{"secCode": "002648"}], "hasMore": True}))
    with httpx.Client(transport=transport) as session:
        rows, truncated = event_discovery.fetch_cninfo_periodic(
            "2026-01-25", end_iso="2026-01-26", session=session, max_pages=2)
    assert len(rows) == 2 and truncated is True


@pytest.mark.parametrize("change", ["held", "board", "second_card"])
def test_queue_ready_rechecks_eligibility_committed_after_the_scan(conn, tmp_path, monkeypatch, change):
    from a_share_research import stance

    fixture = DATA.parent / "policy/fixtures/monitor/research-card-stance.json"
    card = json.loads(fixture.read_text())["card"]
    code = card["code"]
    principal = api_keys.authenticate(conn, api_keys.create(conn, "ready-recheck"))
    bind_empty_ledger(conn, principal, tmp_path)
    activation, _ = registry.active_policy(conn)
    registry.adjust(conn, {"untradable_boards": ["BSE"]}, expected_id=activation["id"], request_id="star-ok")
    current = card["current"]
    body = {"stance_calc": card["stance_calc"], "valuation_calc": current["valuation"]}
    run = db.create_run(conn, code, status="done")
    db.update_run(conn, run, finished_at=card["created_at"])
    insert_captured_report(conn, run, code, card["name"], card["period"], True, card["verdict"], body)
    day = datetime.fromisoformat(current["last_close_date"]).date()
    price = current["last_close"]

    class Replay:
        def query(self, api, **params):
            return pd.DataFrame([dict(ts_code=f"{code}.SH", trade_date=params["trade_date"], close=price)])

    within = stance.within_distance
    committed = []

    def concurrent_commit(*args):
        # Another writer commits while _queue_ready still reads its earlier snapshot.
        if not committed:
            with closing(db.open(tmp_path / "app.db")) as other:
                if change == "held":
                    sha = other.execute("SELECT opening_evidence FROM account_books").fetchone()[0]
                    book = other, principal, tmp_path / "account-evidence", sha
                    batch = accounts.batch(book, events=[accounts.buy(code=code, price=str(price))],
                                           positions={code: 100}, cash=str(10000 - 100 * Decimal(str(price))))
                    assert accounts.submit(book, batch)["status"] == "posted"
                elif change == "second_card":
                    second = db.create_run(other, code, status="done")
                    insert_captured_report(other, second, code, card["name"], card["period"], True, card["verdict"], body)
                else:
                    latest, _ = registry.active_policy(other)
                    registry.adjust(other, {"untradable_boards": ["STAR"]}, expected_id=latest["id"],
                                    request_id="star-blocked")
            committed.append(change)
        return within(*args)

    monkeypatch.setattr(stance, "within_distance", concurrent_commit)
    assert event_discovery._queue_ready(conn, [code], day, Replay()) is False
    assert committed == [change]
    assert conn.execute("SELECT count(*) FROM runs WHERE request_id GLOB 'ready:*'").fetchone()[0] == 0


def test_forecast_one_off_profit_is_filtered_or_demoted_from_real_change_reasons():
    rows = json.loads((DATA / "forecast-nonrecurring.json").read_text())["rows"]
    # Pool and market values are labelled fixtures: flat history, a 20x PE, and matching prior deducted profit
    # keep every real forecast above the 归母 gate, so only the deducted-profit screen decides.
    pool = {
        code[:6]: {
            "code": code, "name": code, "status": "ok", "total_mv_yi": 1.0, "growth": 0.0,
            "years": ["2024"], "profit_dedt": [row["last_parent_net"] * 1e4],
        }
        for code, row in rows.items()
    }
    mv = {code[:6]: 20 * (row["net_profit_min"] + row["net_profit_max"]) / 2 / 1e4 for code, row in rows.items()}
    days = sorted({row["ann_date"] for row in rows.values()})

    def evaluate(pool):
        cands = event_discovery.evaluate_forecast_rows(list(rows.values()), pool, {}, set(), days, mv_overrides=mv)
        return {c["code"]: c for c in cands}

    def screen(pool):
        return {code: c["one_off"] for code, c in evaluate(pool).items()}

    assert screen(pool) == {
        # 300054 states 3,900万 of 7.15亿 is one-off; 002849 states deducted growth 71%-156%; 688363 only
        # states last year's deducted profit, which must not be read as this year's.
        "300054": False, "002849": False, "688363": False,
        # A named main one-off driver without an amount demotes but stays eligible; 002975 only lists what
        # its non-recurring items consist of, which is no driver.
        "000037": True, "002975": False,
    }
    # Rejected: 300809's one-off 亿元 range and 300444's stated 1.1亿 rise in 公允价值 one-off leave deducted
    # growth under the floor,
    # 002370 and 000531 state falling deducted profit, 300442 states +5.7%-11.3%, 301616 states a deducted
    # profit range of 9,100-10,100万 against 9,294万 last year, and 300771's 4,000万 one-off leaves +1%
    # over last year's 归母.
    # 300771's note says last year's 3,948万 归母 held 4,160万 one-off; the frozen prior deducted profit
    # turns the same one-off into a turnaround from a loss.
    with_prior = pool | {"300771": pool["300771"] | {"years": ["2023", "2024"], "profit_dedt": [None, (3947.9 - 4159.81) * 1e4]}}
    assert screen(with_prior)["300771"] is False
    # 300054 keeps its 归母 +37% for display but ranks on deducted (7.15亿 − 0.39亿) / 5.21亿 − 1 = +29.8%.
    kept = evaluate(pool)["300054"]
    assert kept["yoy"] == pytest.approx(71500 / 52069.65 - 1, rel=1e-3)
    assert kept["deducted_yoy"] == pytest.approx(67600 / 52069.65 - 1, rel=1e-3)
    assert kept["strength"] == pytest.approx(event_discovery._strength(kept["deducted_yoy"], kept["deducted_yoy"], 20.0), abs=1e-3)
    # 002849 states deducted growth above its 归母 growth, so its strength stays on 归母.
    assert "deducted_yoy" not in evaluate(pool)["002849"]


def test_forecast_stated_growth_must_support_positive_current_deducted_profit():
    # 002849 discloses both a current deducted profit and YoY. Only the reason is varied below.
    row = json.loads((DATA / "forecast-nonrecurring.json").read_text())["rows"]["002849.SZ"]
    pool = {"002849": {"code": row["ts_code"], "name": "002849", "status": "ok", "growth": 0.0,
                       "total_mv_yi": 20 * (row["net_profit_min"] + row["net_profit_max"]) / 2 / 1e4}}

    def selected(reason):
        return event_discovery.evaluate_forecast_rows([row | {"change_reason": reason}], pool, {}, set(), row["ann_date"])

    assert selected(row["change_reason"])
    yoy = "扣除非经常性损益后的净利润同比增长71.03%。"
    assert not selected(yoy)  # No same-period base or current amount; not the no-clue fallback.
    assert not selected("本期扣除非经常性损益后的净利润较上年同期增加100万元。本期非经常性损益为1亿元。")
    assert not selected("扣除非经常性损益后的净利润预计亏损：-200万元，同比增长71.03%。")
    pool["002849"].update(years=["2024"], profit_dedt=[1000 * 1e4])
    assert selected(yoy)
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
    assert event_discovery.evaluate_forecast_rows(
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


def test_forecast_handles_null_trailing_profit_dedt_without_crashing():
    pool = {
        "000001": {"code": "000001.SZ", "name": "空扣非尾值", "status": "ok",
                   "total_mv_yi": 40.0, "growth": 0.05, "years": ["2023", "2024"], "profit_dedt": [None]},
    }
    rows = [
        {"ts_code": "000001.SZ", "ann_date": "20260120", "end_date": "20251231", "type": "预增",
         "net_profit_min": 20000.0, "net_profit_max": 20000.0, "last_parent_net": 10000.0, "update_flag": "0"},
        {"ts_code": "000001.SZ", "ann_date": "20260715", "end_date": "20260630", "type": "预增",
         "net_profit_min": 12000.0, "net_profit_max": 12000.0, "last_parent_net": 5000.0, "update_flag": "0"},
    ]
    cands = event_discovery.evaluate_forecast_rows(rows, pool, {}, set(), ["20260120", "20260715"])
    assert {(c["code"], c["period"]) for c in cands} == {("000001", "2025-12-31"), ("000001", "2026-06-30")}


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


def test_one_off_forecast_ranks_after_clean_candidates_and_flags_question():
    from a_share_research.prompts import render_prompt

    clean = {"code": "000001", "source": "forecast", "strength": 0.5, "rc_count": 0, "one_off": False}
    one_off = {"code": "000002", "source": "forecast", "strength": 2.0, "rc_count": 0, "one_off": True}
    periodic = {"code": "000003", "source": "periodic", "strength": 0.4, "rc_count": 0}
    assert [c["code"] for c in event_discovery.rank_candidates([one_off, clean, periodic])] == ["000001", "000003", "000002"]
    event = one_off | {"announced": "2026-01-23", "period": "2025-12-31", "yoy": 1.0, "acceleration": 1.0, "dynamic_pe": 20.0}
    assert "一次性" in render_prompt("research/discovery_question.j2", event=event, trap=False, one_off=True)
    assert "一次性" not in render_prompt("research/discovery_question.j2", event=event, trap=False, one_off=False)
