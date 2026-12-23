"""V0 judgment validation: entry day, dedup and excess return on real TuShare rows and production report metadata."""
import json
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from support.continuation import insert_captured_report
from support import offline_scoring

offline = offline_scoring.load()

DATA = json.loads(Path(__file__).with_name("data").joinpath("validation_v0.json").read_text(encoding="utf-8"))
REPORTS = {r["id"]: r for r in DATA["reports"]}
CAL = DATA["trade_cal"]


def _completed(report_id: int) -> datetime:
    return datetime.fromisoformat(REPORTS[report_id]["created_at"])


@pytest.mark.parametrize(("intent", "blind_source"), [
    ("user_question", "active"), ("continuation", "active"), ("event_review", "active"),
    ("discovery_screen", "active"), ("blind_second_check", "active"), ("capital_followup", "active"),
    ("batch_screen", "active"), ("feedback", None), ("price", None), ("diagnostic", None),
])
def test_source_separates_intents_and_holdings_context(intent, blind_source):
    assert offline.source(intent, False) == blind_source
    assert offline.source(intent, True) == ("holdings_context" if blind_source else None)


def test_entry_is_first_full_session_after_completion():
    assert offline.entry_day(_completed(29), CAL) == "20261026"  # Saturday evening → Monday
    assert offline.entry_day(_completed(38), CAL) == "20261028"  # finished mid-session: that day is not full
    assert offline.entry_day(_completed(36), CAL) == "20261027"  # after the close → next session
    assert offline.entry_day(_completed(47), CAL[:9]) is None  # calendar ends before the next session


def test_first_report_per_source_code_and_month_is_kept():
    reports = [{"id": i, "code": REPORTS[i]["code"], "source": "active",
                "completed": _completed(i)} for i in (38, 34, 35, 36)]
    assert [r["id"] for r in offline.first_per_month(reports)] == [34, 36]


def test_excess_matches_tushare_back_adjusted_bars():
    stock = {d: DATA["daily"][d] * DATA["adj_factor"][d] for d in DATA["daily"]}
    result = offline.excess(stock, DATA["benchmark"], "20261026", "20261030")
    assert result is not None
    hfq = DATA["pro_bar_hfq"]
    independent = hfq["20261030"] / hfq["20261026"] - 1 - (DATA["benchmark"]["20261030"] / DATA["benchmark"]["20261026"] - 1)
    assert result["excess"] == pytest.approx(independent, abs=1e-3)  # pro_bar rounds hfq closes to 2 decimals
    assert result["excess"] < offline.LEFT_TAIL / 2


@pytest.fixture
def scoring_market(monkeypatch):
    """Captured first two closes, with a gap on the benchmark's last day."""
    frames = {
        "index_daily": pd.DataFrame(DATA["benchmark"].items(), columns=["trade_date", "close"]),
        "daily": pd.DataFrame([(d, DATA["daily"][d]) for d in ("20261026", "20261027")], columns=["trade_date", "close"]),
        "adj_factor": pd.DataFrame(DATA["adj_factor"].items(), columns=["trade_date", "adj_factor"]),
        "daily_basic": pd.DataFrame({"total_mv": [5000000.0]}),
        "suspend_d": pd.DataFrame([dict(ts_code="601877.SH", trade_date="20261030", suspend_type="S", suspend_timing=None)]),
    }
    calls = []

    def query(pro, api, **params):
        if api == "suspend_d":
            calls.append(params)
        return frames[api]

    monkeypatch.setattr(offline.market, "trade_days", lambda *args: [d for d in CAL if d <= "20261030"])
    monkeypatch.setattr(offline.market, "retrying_query", query)
    reports = [dict(code=code, completed=_completed(29), source="active") for code in ("601877.SH", "600900.SH")]
    return frames, calls, reports


@pytest.mark.parametrize(("day", "kind", "timing", "expected"), [
    ("20261030", "S", None, True),
    ("20261030", "S", "", True),
    ("20261030", "S", "13:00-13:30", False),
    ("20261030", "R", None, False),
    ("20261029", "S", None, False),
    (None, "S", None, False),
    (None, None, None, False),
])
def test_score_only_carries_confirmed_full_day_halts(scoring_market, day, kind, timing, expected):
    frames, calls, reports = scoring_market
    frames["suspend_d"] = pd.DataFrame([dict(ts_code="601877.SH", trade_date=day, suspend_type=kind,
                                             suspend_timing=timing)] if kind else [])
    first, other = offline.score(None, reports, datetime(2026, 10, 30).date())
    assert calls == [{"trade_date": "20261030", "suspend_type": "S"}]
    assert other["returns"] == {}
    if expected:
        adjusted = {d: DATA["daily"][d] * DATA["adj_factor"][d] for d in ("20261026", "20261027")}
        assert first["returns"]["latest"]["date"] == "20261030"
        assert first["returns"]["latest"]["stock"] == pytest.approx(adjusted["20261027"] / adjusted["20261026"] - 1)
    else:
        assert first["returns"] == {}


def test_summary_counts_beat_and_left_tail_per_group():
    rows = [{"source": "batch", "verdict": "需要谨慎", "returns": {"latest": {"excess": e}}} for e in (-0.35, 0.02, 0.10)]
    (group,) = offline.summarize(rows, "verdict")
    assert group["n"] == 3 and group["beat"] == pytest.approx(2 / 3) and group["left_tail"] == pytest.approx(1 / 3)
    assert group["median"] == pytest.approx(0.02)


# ---------- V1: checkpoint forecasts ----------

from a_share_research import forecasts
from a_share_research.checking import check
from tests.support.reports import MATERIAL, report

TABLE = DATA["forecast_table"]  # T.* rows of production report 49 (东方电缆, through 2026-09-30)


def _forecast(**changes):
    return {"metric": "T.revenue", "period": "2026-12-31", "low": 130, "high": 150, "confidence": 75} | changes


def test_next_period_rolls_quarters_and_years():
    assert forecasts.next_period("2026-09-30") == "2026-12-31"
    assert forecasts.next_period("2026-12-31") == "2027-03-31"
    assert forecasts.base_period(TABLE) == "2026-09-30"


def test_check_requires_forecasts_and_validates_them():
    assert check(report(), MATERIAL) == []
    plain = report()
    del plain["checkpoints"][0]["forecast"]
    assert [p["where"] for p in check(plain, MATERIAL)] == ["checkpoints"]
    wrong = report()
    wrong["checkpoints"][0]["forecast"]["period"] = "2025-12-31"
    assert [p["where"] for p in check(wrong, MATERIAL)] == ["checkpoints[0]"]
    two = report()
    two["checkpoints"].append({"text": "下一期营业总收入是否继续低于1720.54亿元。", "cites": [{"ref": "T.revenue", "period": "2025-12-31"}]})
    assert [p["problem"] for p in check(two, MATERIAL)] == ["至少 2 条检查点须带 forecast（当前 1 条）"]


def test_score_on_real_disclosed_quarter():
    rows = {r["id"]: r for r in TABLE}
    # As if written on the half-year report: forecast the Q3 cumulative figures that were later disclosed.
    revenue = offline.score_forecast(_forecast(period="2026-09-30", low=95, high=105), "2026-06-30", rows["T.revenue"],
                                     rows["T.revenue"])
    assert revenue["status"] == "scored" and revenue["hit"] is True
    # Naive: 2025-09-30 × (2026-06-30 / 2025-06-30)
    v = {p: float(x) for p, x in rows["T.revenue"]["exact_values"].items()}
    assert revenue["baseline"] == pytest.approx(v["2025-09-30"] * v["2026-06-30"] / v["2025-06-30"])
    assert revenue["beat_baseline"] == (abs(100 - v["2026-09-30"]) < abs(revenue["baseline"] - v["2026-09-30"]))
    margin = offline.score_forecast(_forecast(metric="T.gross_margin", period="2026-09-30", low=0, high=1), "2026-06-30",
                                    rows["T.gross_margin"], rows["T.gross_margin"])
    assert margin["hit"] is False and margin["baseline"] == pytest.approx(float(rows["T.gross_margin"]["exact_values"]["2026-06-30"]))
    assert offline.score_forecast(_forecast(), "2026-09-30", rows["T.revenue"], rows["T.revenue"]) == {"status": "pending"}


def test_naive_baseline_stays_on_the_table_the_report_was_written_on():
    rows = {r["id"]: r for r in TABLE}
    later = rows["T.revenue"]
    # The report was written before the half-year figure was restated: its frozen copy carries the old value.
    written = later | {"exact_values": later["exact_values"] | {"2026-06-30": str(float(later["exact_values"]["2026-06-30"]) * 0.9)}}
    v = {p: float(x) for p, x in written["exact_values"].items()}
    result = offline.score_forecast(_forecast(period="2026-09-30", low=95, high=105), "2026-06-30", later, written)
    assert result["baseline"] == pytest.approx(v["2025-09-30"] * v["2026-06-30"] / v["2025-06-30"])
    assert result["restated"] is True
    assert offline.score_forecast(_forecast(period="2026-09-30", low=95, high=105), "2026-06-30", later, later)["restated"] is False


def test_forecast_summary_reports_calibration_and_baseline_share():
    scored = [{"code": c, "first": True, "forecast": {"confidence": 75, "period": "2026-12-31"},
               "result": {"status": "scored", "hit": h, "beat_baseline": b, "restated": False}}
              for c, h, b in (("A", True, True), ("A", False, None), ("B", True, False))] + [
             {"code": "C", "first": True, "forecast": {"confidence": 90, "period": "2026-12-31"}, "result": {"status": "pending"}},
             {"code": "B", "first": False, "forecast": {"confidence": 90, "period": "2026-12-31"},
              "result": {"status": "scored", "hit": False, "beat_baseline": False}}]
    s = offline.summarize_forecasts(scored)
    assert s["scored"] == 3 and s["pending"] == 1 and s["updates"] == 1
    assert s["companies"] == 3 and s["periods"] == 1
    assert s["by_confidence"] == {75: {"n": 3, "hit": pytest.approx(2 / 3)}}
    assert s["beat_baseline"] == 0.5 and s["compared"] == 2


def test_first_forecast_per_company_metric_and_period():
    def item(report, created, metric="T.revenue", period="2026-12-31", code="300750.SZ"):
        return {"report": report, "created": created, "index": 0, "code": code,
                "forecast": {"metric": metric, "period": period}}
    items = offline.mark_first([item(9, "2026-11-20"), item(3, "2026-11-01"), item(5, "2026-11-05", metric="T.op_cash"),
                                   item(7, "2026-11-10", period="2027-03-31"), item(8, "2026-11-12", code="600900.SH")])
    assert {i["report"]: i["first"] for i in items} == {3: True, 9: False, 5: True, 7: True, 8: True}


# ---------- V2: single-stock relative call removed from write path; historical display kept ----------


def test_passed_report_saves_checkpoints_and_strips_extra_relative():
    from a_share_research.drafts import published
    from a_share_research import memo
    from support import memos
    from support.continuation import read_body
    draft = memo.parse(memos.TEXT, memos.decision(MATERIAL), MATERIAL).draft
    draft["relative"] = {"call": "跑输", "confidence": 60}
    assert check(draft, MATERIAL) == []
    saved = published(draft)
    assert "relative" not in saved and saved["checkpoints"][0]["forecast"]
    legacy = report()
    del legacy["checkpoints"]
    assert "checkpoints" not in read_body(legacy)["stored"]
    with pytest.raises(KeyError):
        published(legacy)


# ---------- V4 stance scoring ----------

LOWS = {bar["trade_date"]: bar["low"] for bar in
        json.loads(Path(__file__).with_name("data").joinpath("600900-61d.json").read_text())["stock"]}


def test_price_wait_hits_on_first_touching_low_and_misses_only_after_expiry():
    # 600900 captured unadjusted lows: the window minimum is 27.51 on 2026-08-07.
    assert offline.price_wait(LOWS, 27.55, "20260720", "2027-01-20", "20261020") == {"status": "hit", "date": "20260807"}
    assert offline.price_wait(LOWS, 27.51, "20260720", "2027-01-20", "20261020")["date"] == "20260807"
    # Touching after the validity window does not count; an open window is pending, a closed one missed.
    assert offline.price_wait(LOWS, 27.55, "20260720", "2026-08-06", "20261020") == {"status": "missed"}
    assert offline.price_wait(LOWS, 27.50, "20260720", "2027-01-20", "20261020") == {"status": "pending"}
    assert offline.price_wait(LOWS, 27.50, "20260720", "2026-10-20", "20261020") == {"status": "missed"}
    # Entry-day low counts; lows before entry never do.
    assert offline.price_wait(LOWS, 27.55, "20260808", "2027-01-20", "20261020")["status"] == "pending"


@pytest.mark.parametrize("full_halt", [True, False])
def test_price_wait_miss_needs_coverage_through_expiry(monkeypatch, full_halt):
    import pandas as pd

    def query(pro, api, **params):
        if api == "daily":
            return pd.DataFrame([{"trade_date": "20260806", "low": 28}])
        assert api == "suspend_d"
        return pd.DataFrame([dict(ts_code="600900.SH", trade_date="20260807", suspend_type="S",
                                  suspend_timing=None if full_halt else "13:00-13:30")])

    monkeypatch.setattr(offline.market, "trade_days", lambda *args: ["20260806", "20260807"])
    monkeypatch.setattr(offline.market, "retrying_query", query)
    row = dict(code="600900.SH", source="active", stance="等价格", entry="20260806",
               stance_calc=dict(price=27.55, valid_until="2026-08-07"), returns={"latest": {"date": "20260807"}})
    if full_halt:
        scored, = offline.score_stances(None, [row], datetime(2026, 8, 7).date())
        assert scored["stance_outcome"] == {"status": "missed"}
    else:
        with pytest.raises(offline.market.ScreenError, match="最低价"):
            offline.score_stances(None, [row], datetime(2026, 8, 7).date())


def test_evidence_wait_reads_disclosed_table_text():
    row = next(r for r in DATA["forecast_table"] if r["id"] == "T.revenue")  # 2026-09-30 = '101.00'
    trigger = {"metric": "T.revenue", "period": "2026-09-30", "op": ">=", "value": 100}
    today = datetime(2026, 11, 4).date()
    assert offline.evidence_wait(trigger, row, today) == {"status": "met", "actual": "101.00"}
    assert offline.evidence_wait(trigger | {"value": 101.01}, row, today)["status"] == "not_met"
    assert offline.evidence_wait(trigger | {"op": "<="}, row, today)["status"] == "not_met"
    assert offline.evidence_wait(trigger | {"period": "2026-12-31"}, row, today) == {"status": "pending"}
    assert offline.evidence_wait(trigger, {"values": {}}, today)["status"] == "pending"


def test_stance_summary_groups_outcomes_with_latest_excess():
    rows = [{"stance": "等价格", "stance_outcome": {"status": "missed"}, "returns": {"latest": {"excess": 0.08}}},
            {"stance": "等价格", "stance_outcome": {"status": "missed"}, "returns": {"latest": {"excess": -0.02}}},
            {"stance": "等价格", "stance_outcome": {"status": "hit", "date": "20261101"}, "returns": {}},
            {"stance": "现在分批", "returns": {"latest": {"excess": 0.01}}}]
    summary = offline.summarize_stances(rows)
    assert summary["等价格·missed"] == {"n": 2, "scored": 2, "mean_excess": pytest.approx(0.03)}
    assert summary["等价格·hit"] == {"n": 1, "scored": 0, "mean_excess": None}
    assert summary["现在分批"]["mean_excess"] == pytest.approx(0.01)


def test_frozen_add_checkpoint_and_legacy_wait_share_disclosure_scoring():
    table = {r['id']: r for r in DATA['forecast_table']}
    trigger = {'metric': 'T.revenue', 'period': '2026-09-30', 'op': '>=', 'value': 100}
    today = datetime(2026, 11, 4).date()
    for action, field in [('现在分批', 'add_trigger'), ('等证据', 'trigger')]:
        row = {'stance': action, 'stance_calc': {field: trigger}, 'trigger': trigger | {'value': 101.01}}
        assert offline.checkpoint_outcome(row, table, today) == {'status': 'met', 'actual': '101.00'}
        row['stance_calc'][field] = trigger | {'value': 101.01}
        assert offline.checkpoint_outcome(row, table, today)['status'] == 'not_met'
        row['stance_calc'][field] = trigger | {'period': '2026-12-31'}
        assert offline.checkpoint_outcome(row, table, today)['status'] == 'pending'
    assert offline.checkpoint_outcome({'stance': '现在分批'}, table, today) == {}


def test_load_legacy_wait_and_new_frozen_add_without_migration():
    from a_share_research import db
    captured = json.loads(Path(__file__).with_name('data').joinpath('legacy-stance-20261104.json').read_text())
    with db.migrate_database() as conn:
        run = db.create_run(conn, captured['code'], status='done')
        insert_captured_report(conn, run, captured['code'], captured['name'], captured['body']['document']['period'],
                       True, captured['verdict'], captured['body'])
        loaded = offline.load_reports(str(db.DATA / 'app.db'))
        assert loaded[0]['stance'] == '等证据'
        assert loaded[0]['trigger'] == captured['body']['stance_calc']['trigger']
        assert loaded[0]['add_trigger'] is None
        body = captured['body']
        # Contract migration of the same captured threshold, not a new financial observation.
        body['stance'] = {k: v for k, v in body['stance'].items() if k != 'trigger'} | {
            'action': '现在分批', 'add_trigger': loaded[0]['trigger']}
        body['stance_calc'] = {'action': '现在分批', 'add_trigger': loaded[0]['trigger']}
        conn.execute('UPDATE reports SET body=? WHERE run_id=?', (json.dumps(body), run))
        loaded = offline.load_reports(str(db.DATA / 'app.db'))
        assert loaded[0]['stance'] == '现在分批' and loaded[0]['add_trigger'] == body['stance_calc']['add_trigger']


def test_trigger_met_against_disclosed_text_values():
    up = {'metric': 'T.op_cash', 'period': '2026-09-30', 'op': '>=', 'value': 0}
    assert offline.trigger_met(up, '0.00') is True and offline.trigger_met(up, '-1.57') is False
    assert offline.trigger_met(up | {'op': '<='}, '-1.57') is True
    assert offline.trigger_met(up, None) is None and offline.trigger_met(up, 'n/a') is None and offline.trigger_met(up, True) is None


# ---------- V5: agenda status scoring ----------
