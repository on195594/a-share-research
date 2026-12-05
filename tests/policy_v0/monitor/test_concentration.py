"""Industry and external-demand concentration: warnings only past a threshold, never from missing data."""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest

from a_share_research.policy.v0 import commands_monitor, domain, research_client
from support.policy_replay import _quotes, _seed_holding, local_snapshot

# Real Tushare stock_basic industries (industry cache fetched 2026-10-23).
INDUSTRIES = {"601012": "电气设备", "300750": "电气设备", "600900": "水力发电",
              "002050": "家用电器", "601899": "铜", "000963": "医药商业", "600519": "白酒"}
# Latest-period T.overseas_share of contract-23 reports (evaluation 20261205-contract23-exposure):
# 002050 2026-06-30, 601899 2025-12-31, 000963 2026-06-30; 600519's regions stay blank (unverified).
EXPOSURES = {
    "002050": {"report_id": 3, "period": "2026-06-30", "overseas_share": 41.73046745510299},
    "601899": {"report_id": 2, "period": "2025-12-31", "overseas_share": 30.90},
    "000963": {"report_id": 1, "period": "2026-06-30", "overseas_share": 1.99},
}


def _industry(value=INDUSTRIES):
    return SimpleNamespace(status="ok", value=value, error_code=None, freshness_days=1,
                           source="tushare.stock_basic", fetched_at="2026-10-23T12:09:36+08:00")


def _snapshot(database, positions, *, exposures=None, industry=None, unpriced=(), **options):
    """Cost 100, second stop 80 and price 100: each share is 100 of stock value and 20 of stop risk."""
    for code, shares in positions:
        _seed_holding(database, code, shares=shares)
    research = {"status": "ok", "cards": [], "missing": []} | ({"exposures": exposures} if exposures else {})
    quotes = _quotes([code for code, _ in positions]) | dict.fromkeys(unpriced)
    return commands_monitor.build_monitor_snapshot(
        local_snapshot(database), quotes, 100000,
        industry_result=industry or _industry(), research_result=research, **options)


def _brief(payload):
    return commands_monitor.format_daily_brief(payload, [], domain.cst_today())


def test_normal_state_adds_no_line(isolated_cache_database):
    payload = _snapshot(isolated_cache_database, [("601012", 100), ("600900", 100), ("000963", 100)],
                        exposures=EXPOSURES)
    assert payload["account"]["concentration"] == []
    assert "集中" not in _brief(payload)


def test_industry_weight_threshold_is_inclusive(isolated_cache_database):
    # 电气设备 9000 of 20000 stock value = 45%; stop risk 1.8% stays under half the 8% budget.
    payload = _snapshot(isolated_cache_database, [("601012", 45), ("300750", 45), ("600900", 110)])
    [warning] = payload["account"]["concentration"]
    assert warning["kind"] == "industry" and warning["industry"] == "电气设备"
    assert sorted(warning["codes"]) == ["300750", "601012"]
    assert warning["stock_value_pct"] == 45 and warning["stop_risk_pct"] == pytest.approx(1.8)
    assert "行业集中 电气设备" in _brief(payload)


def test_industry_just_under_the_weight_line_is_silent(isolated_cache_database):
    payload = _snapshot(isolated_cache_database, [("601012", 44), ("300750", 45), ("600900", 111)])
    assert payload["account"]["concentration"] == []


def test_industry_stop_risk_above_half_the_portfolio_budget_warns_below_the_weight_line(isolated_cache_database):
    # 电气设备 30000 of 70000 = 42.9%, but stop risk 6000 = 6% > 4% (half of the 8% portfolio budget).
    payload = _snapshot(isolated_cache_database, [("601012", 200), ("300750", 100), ("600900", 400)])
    [warning] = payload["account"]["concentration"]
    assert warning["stock_value_pct"] < 45 and warning["stop_risk_pct"] == pytest.approx(6) and warning["stop_risk_limit_pct"] == 4


def test_industry_stop_risk_exactly_at_half_budget_is_silent(isolated_cache_database):
    payload = _snapshot(isolated_cache_database, [("601012", 100), ("300750", 100), ("600900", 400)])
    assert payload["account"]["concentration"] == []


def test_one_holding_industry_is_left_to_the_single_stock_check(isolated_cache_database):
    payload = _snapshot(isolated_cache_database, [("601012", 900), ("600900", 100)])
    assert payload["account"]["concentration"] == []


def test_unknown_industry_never_groups(isolated_cache_database):
    payload = _snapshot(isolated_cache_database, [("601012", 300), ("300750", 300)],
                        industry=_industry({}))
    assert payload["account"]["concentration"] == []


def test_external_demand_at_half_of_stock_value_warns_and_names_unverified(isolated_cache_database):
    # 002050 + 601899 hold 50000 of 100000 stock value; 600519 has no overseas share on record.
    payload = _snapshot(isolated_cache_database,
                        [("002050", 300), ("601899", 200), ("000963", 400), ("600519", 100)],
                        exposures=EXPOSURES)
    [warning] = payload["account"]["concentration"]
    assert warning["kind"] == "external_demand" and warning["stock_value_pct"] == 50
    assert sorted(warning["codes"]) == ["002050", "601899"] and warning["unverified"] == ["600519"]


def test_external_demand_leads_an_industry_warning(isolated_cache_database):
    # 002050 + 601899 hold 50000 of 100000; 电气设备 holds the other 50000 across two holdings.
    payload = _snapshot(isolated_cache_database,
                        [("002050", 300), ("601899", 200), ("601012", 250), ("300750", 250)],
                        exposures=EXPOSURES)
    assert [item["kind"] for item in payload["account"]["concentration"]] == ["external_demand", "industry"]


def test_an_unpriced_holding_suspends_the_weight_checks(isolated_cache_database):
    # Priced, 电气设备 would be 40000 of 40000; 600900 has no quote, so the true weight is unknown.
    # Stop risk 8000 = 8% of the account still exceeds half the 8% budget.
    payload = _snapshot(isolated_cache_database, [("601012", 200), ("300750", 200), ("600900", 600)],
                        unpriced=["600900"])
    [warning] = payload["account"]["concentration"]
    assert warning["stock_value_pct"] is None and warning["stop_risk_pct"] == pytest.approx(8)
    assert "行业集中 电气设备" in _brief(payload) and "占股票市值" not in _brief(payload)


def test_an_unpriced_member_leaves_its_industry_silent(isolated_cache_database):
    payload = _snapshot(isolated_cache_database, [("601012", 200), ("300750", 200), ("600900", 100)],
                        unpriced=["300750"])
    assert payload["account"]["concentration"] == []


def test_unapplied_policy_keeps_the_weight_check_without_a_risk_line(isolated_cache_database):
    marker = "not_applied_account_scope_required"
    limits = {"policy_id": "structural", "source": marker, "status": marker,
              "max_position_risk_pct": None, "max_portfolio_risk_pct": None,
              "field_sources": {"max_position_risk_pct": marker, "max_portfolio_risk_pct": marker}}
    payload = _snapshot(isolated_cache_database, [("601012", 50), ("300750", 50), ("600900", 100)],
                        risk_policy=limits, account_scope_required=True,
                        denominator_evidence={"account_scope": None, "denominator_requires_review": True})
    [warning] = payload["account"]["concentration"]
    assert warning["stock_value_pct"] == 50 and warning["stop_risk_pct"] is None
    assert warning["stop_risk_limit_pct"] is None


def test_external_demand_below_half_is_silent(isolated_cache_database):
    payload = _snapshot(isolated_cache_database,
                        [("002050", 300), ("601899", 200), ("000963", 500), ("600519", 100)],
                        exposures=EXPOSURES)
    assert payload["account"]["concentration"] == []


def test_unverified_holdings_never_count_as_external(isolated_cache_database):
    # Without contract-23 material every holding is unverified: no warning, whatever the companies sell abroad.
    payload = _snapshot(isolated_cache_database, [("002050", 300), ("601899", 300)])
    assert payload["account"]["concentration"] == []


def test_reads_the_latest_period_of_each_card_report(tmp_path):
    database = tmp_path / "app.db"
    row = {"id": "T.overseas_share", "values": {"2025-12-31": "42.96", "2026-06-30": "41.73"},
           "exact_values": {"2025-12-31": "42.96271990435020082737762261",
                            "2026-06-30": "41.73046745510299417613914122"}}
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TABLE reports (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
        conn.execute("INSERT INTO reports VALUES (7, ?)", (json.dumps({"table": [row]}),))
        conn.execute("INSERT INTO reports VALUES (8, ?)", (json.dumps({"table": []}),))
    assert research_client.read_overseas_shares(database, {"002050": 7, "600519": 8}) == {
        "002050": {"report_id": 7, "period": "2026-06-30", "overseas_share": float("41.73046745510299417613914122")},
    }
