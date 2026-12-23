"""A3 deterministic checks using captured TuShare prices, factors, index and PE.

Only report metadata/valuation thresholds are test parameters. No invented market
history is used to make the 250-session PE requirement pass.
"""

import json
import sqlite3
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import pytest

from support import offline_scoring

offline = offline_scoring.load()

DATA = Path(__file__).with_name("data")
V0 = json.loads((DATA / "validation_v0.json").read_text())
LONG = json.loads((DATA / "600900-61d.json").read_text())
PE_CAPTURE = json.loads((DATA / "since-prior-600900.json").read_text())
PE = {day.replace("-", ""): float(value)
      for table in PE_CAPTURE["tables"].values() for row in table if row["id"] == "M.pe_ttm"
      for day, value in row["values"].items()}
METADATA = {r["id"]: r for r in V0["reports"]}
INTENTS = {10: "feedback", 29: "batch_screen", 34: "user_question", 35: "user_question", 38: "user_question"}
CAL = V0["trade_cal"]
RAW = V0["daily"]
ADJUSTED = {day: price * V0["adj_factor"][day] for day, price in RAW.items()}
BOUNDS = {"support_below": 30.0, "stretched_above": 40.0, "inverted": False}


def report(report_id=29, **changes):
    meta = METADATA[report_id]
    return {"id": report_id, "code": meta["code"], "name": meta["code"],
            "completed": datetime.fromisoformat(meta["created_at"]),
            "source": "batch" if report_id == 29 else "active", "period": None,
            "valuation_calc": {"rule": "valuation-v1", "zones": BOUNDS}} | changes


def scored():
    rows = offline.zone_observations([report()], CAL, RAW, {})
    return offline.score_zone_observations(rows, CAL, ADJUSTED, V0["benchmark"])


def test_load_market_shares_daily_bars_and_requires_matching_factors(monkeypatch):
    code = report()["code"]
    candidates = json.loads((DATA / "batch-candidate-matrix.json").read_text())["rows"]
    pe = next(row["pe"] for row in candidates if row["code"] == code)
    frames = {
        "daily": pd.DataFrame(RAW.items(), columns=["trade_date", "close"]),
        "adj_factor": pd.DataFrame(V0["adj_factor"].items(), columns=["trade_date", "adj_factor"]),
        "daily_basic": pd.DataFrame([("20261023", pe)], columns=["trade_date", "pe_ttm"]),
        "index_daily": pd.DataFrame(V0["benchmark"].items(), columns=["trade_date", "close"]),
    }
    calls = []

    def query(pro, api, **params):
        calls.append(api)
        return frames[api]

    monkeypatch.setattr(offline.market, "trade_days", lambda *args: [d for d in CAL if d <= "20261030"])
    monkeypatch.setattr(offline.market, "retrying_query", query)
    _, by_code, _ = offline.load_zone_market(None, [report()], date(2026, 10, 30))
    assert calls.count("daily") == calls.count("adj_factor") == 1
    assert by_code[code]["close"] == RAW and by_code[code]["adjusted"] == ADJUSTED

    frames["adj_factor"] = frames["adj_factor"].iloc[1:]  # Drop the captured 20261030 factor.
    with pytest.raises(offline.market.ScreenError, match=rf"{code} 20261030 收盘价或复权因子无效"):
        offline.load_zone_market(None, [report()], date(2026, 10, 30))


def test_unadjusted_boundaries_and_segment_starts():
    bounds = {"support_below": RAW["20261027"], "stretched_above": RAW["20261026"]}
    labels = {day: offline.zone_of(close, bounds) for day, close in RAW.items()}
    assert labels["20261026"] == "测算透支区"  # inclusive upper bound
    assert labels["20261027"] == "测算支持区"  # inclusive lower bound
    assert labels["20261028"] == "中性区"
    assert offline.first_days(labels) == ["20261026", "20261027", "20261028", "20261029"]
    assert offline.zone_of(None, bounds) is None
    # Missing observations are never classified as neutral.
    assert offline.first_days({d: labels.get(d) for d in CAL}) == offline.first_days(labels)


def test_suspension_does_not_restart_the_same_zone():
    days = sorted(RAW)[:4]
    labels = {days[0]: "测算支持区", days[1]: None, days[2]: "测算支持区", days[3]: "中性区"}
    assert offline.first_days(labels) == [days[0], days[3]]


def test_latest_report_wins_when_two_reports_enter_on_same_day():
    first = report(34)
    later = report(35, valuation_calc={"rule": "valuation-v1", "zones": BOUNDS | {"support_below": 24.0}})
    rows = offline.zone_observations([later, first], CAL, RAW, {})
    assert rows[0]["observation"] == "20261027"
    assert rows[0]["report"] == 35 and rows[0]["zone"] == "中性区"
    assert all(r["report"] == 35 for r in rows)


def test_return_starts_at_next_session_close_not_observation_close():
    (row,) = scored()
    assert row["observation"] == "20261026" and row["entry"] == "20261027"
    expected = (RAW["20261030"] * V0["adj_factor"]["20261030"]
                / (RAW["20261027"] * V0["adj_factor"]["20261027"]) - 1
                - (V0["benchmark"]["20261030"] / V0["benchmark"]["20261027"] - 1))
    assert row["returns"]["latest"]["excess"] == pytest.approx(expected)
    same_close = offline.excess(ADJUSTED, V0["benchmark"], "20261026", "20261030")
    assert row["returns"]["latest"]["excess"] != pytest.approx(same_close["excess"])
    assert set(row["returns"]) == {"latest"}  # no invented matured horizons


def test_horizon_clock_uses_sessions_after_the_delayed_entry():
    days = [r["trade_date"] for r in LONG["stock"]]
    raw = {r["trade_date"]: r["close"] for r in LONG["stock"]}
    # Real 61-session capture: one session of signal delay leaves only 59 elapsed sessions.
    first = report(completed=datetime.fromisoformat("2026-07-20T09:00:00+08:00"), code="600900.SH")
    (row,) = offline.zone_observations([first], days, raw, {})
    assert row["entry"] == days[1]
    assert offline.horizon_dates(days, row["entry"], days[-1]) == {"20d": days[21], "latest": days[-1]}
    assert "60d" in offline.horizon_dates(days, days[0], days[-1])  # wrong same-close clock would mature early


def test_summary_counts_distinct_companies_and_reports_pending_horizons():
    (row,) = scored()
    # Repeated observations of one company do not become additional companies.
    rows = [row, row | {"report": 35}, row | {"code": METADATA[34]["code"]}]
    summary = {g["horizon"]: g for g in offline.summarize_zones(rows)}
    latest = summary["latest"]
    assert latest["n"] == 3 and latest["companies"] == 2
    assert latest["mean"] == pytest.approx(row["returns"]["latest"]["excess"])
    assert latest["median"] == latest["mean"]
    assert latest["beat"] == 0 and latest["left_tail"] == 0
    assert summary["120d"]["n"] == 0 and summary["120d"]["pending"] == 3
    assert summary["120d"]["mean"] is None and summary["120d"]["companies"] == 0
    overlap = next(g for g in offline.zone_diagnostics(rows)["return_overlap"] if g["horizon"] == "latest")
    assert overlap["overlapping"] == 1 and overlap["pairs"] == 1


def test_load_reports_read_only_eligibility_and_no_monthly_dedup(tmp_path, monkeypatch):
    database = tmp_path / "app.db"
    calc = {"rule": "valuation-v1", "zones": BOUNDS}
    with sqlite3.connect(database) as conn:
        conn.executescript("CREATE TABLE runs (id INTEGER, kind TEXT, replay_of INTEGER, intent TEXT, request TEXT);"
                           "CREATE TABLE reports (id INTEGER, run_id INTEGER, code TEXT, name TEXT, "
                           "created_at TEXT, passed INTEGER, body TEXT);")
        cases = [(34, "research", None, 1, calc), (35, "research", None, 1, calc),
                 (38, "research", None, 1, calc), (10, "research", None, 1, calc),  # feedback
                 (29, "research", 1, 1, calc), (29, "screening", None, 1, calc),
                 (29, "research", None, 0, calc), (29, "research", None, 1, {"rule": "valuation-v1"}),
                 (29, "research", None, 1, calc | {"not_priced": True}),
                 (29, "research", None, 1, calc | {"error": "failed"}),
                 (29, "research", None, 1, calc | {"zones": BOUNDS | {"inverted": True}}),
                 (29, "research", None, 1, calc)]
        for run_id, (report_id, kind, replay, passed, valuation) in enumerate(cases):
            meta = METADATA[report_id]
            conn.execute("INSERT INTO runs VALUES (?, ?, ?, ?, ?)",
                         (run_id, kind, replay, INTENTS[report_id], json.dumps(meta["request"])))
            conn.execute("INSERT INTO reports VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (report_id, run_id, meta["code"], meta["code"], meta["created_at"], passed,
                          json.dumps({"valuation_calc": valuation})))
    before = database.read_bytes()
    connect = sqlite3.connect

    def readonly_connection(database_uri, **kwargs):
        assert database_uri.endswith("?mode=ro") and kwargs == {"uri": True}
        connection = connect(database_uri, **kwargs)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("CREATE TABLE forbidden (id INTEGER)")
        return connection

    monkeypatch.setattr(sqlite3, "connect", readonly_connection)
    loaded = offline.load_zone_reports(str(database))
    assert [r["id"] for r in loaded] == [29, 34, 35, 38]
    assert [r["source"] for r in loaded] == ["batch", "active", "active", "active"]
    assert database.read_bytes() == before


def test_v2_shadow_rule_scores_beside_v1_without_touching_v1_and_pe_diagnostics():
    # Captured closes 20.01–25.65 are all v1 support (<=30); a 22/30 v2 band makes most of them neutral.
    v2 = {"support_below": 22.0, "stretched_above": 30.0}
    labels = {"20261026": "分位低位"}
    base = offline.zone_observations([report()], CAL, RAW, labels)
    rows = offline.zone_observations([report(valuation_calc={"rule": "valuation-v1", "zones": BOUNDS, "v2": v2})], CAL, RAW, labels)
    assert [r for r in rows if r["rule"] != "valuation-v2"] == base
    shadow = [r for r in rows if r["rule"] == "valuation-v2"]
    assert shadow and all(r["v2_zone"] == r["zone"] == offline.zone_of(RAW[r["observation"]], v2) for r in shadow)
    scored_rows = offline.score_zone_observations(rows, CAL, ADJUSTED, V0["benchmark"])
    with_v2, without = offline.zone_diagnostics(scored_rows), offline.zone_diagnostics(offline.score_zone_observations(base, CAL, ADJUSTED, V0["benchmark"]))
    for key in ("observation_days", "comparable_days", "disagreements", "both_first_days", "matured_120d"):
        assert with_v2[key] == without[key]
    assert with_v2["v2_observations"] == len(shadow)
    assert with_v2["v2_differs_from_v1"] == sum(r["zone"] != r["valuation_zone"] for r in shadow) > 0
    assert any(g["rule"] == "valuation-v2" for g in offline.summarize_zones(scored_rows))
