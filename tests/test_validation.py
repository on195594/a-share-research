"""V0 judgment validation: entry day, dedup and excess return on real TuShare rows and production report metadata."""
import json
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

from support.continuation import insert_captured_report, load as load_continuation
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


def test_batch_source_uses_the_frozen_question_to_distinguish_deep_dives_from_seat_fills():
    assert offline.source("batch_screen", False, batch_question=True) == "batch"
    assert offline.source("batch_screen", False, batch_question=False) == "active"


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


def test_suspended_stock_keeps_last_close_and_missing_entry_is_unscored():
    stock = {d: DATA["daily"][d] * DATA["adj_factor"][d] for d in ("20261026", "20261027")}
    # Unconfirmed missing close must never silently carry forward the prior bar.
    assert offline.value_on(stock, "20261030") is None
    assert offline.excess(stock, DATA["benchmark"], "20261026", "20261030") is None
    # Only a confirmed full-day suspension carries forward the latest valid close on or after entry.
    carried = offline.excess(stock, DATA["benchmark"], "20261026", "20261030", code="601877", halted_on=lambda day: {"601877"})
    assert carried is not None
    assert carried["stock"] == pytest.approx(stock["20261027"] / stock["20261026"] - 1)
    # Missing entry day is never substituted even when both entry and exit are confirmed full-day halts.
    assert offline.excess(stock, DATA["benchmark"], "20261028", "20261030", code="601877", halted_on=lambda day: {"601877"}) is None
    # Pre-entry closes must never carry across entry when stock_start is supplied.
    assert offline.excess({"20261026": stock["20261026"]}, DATA["benchmark"], "20261028", "20261030",
                             stock_start=stock["20261026"], code="601877", halted_on=lambda day: {"601877"}) is None
    # An invalid (non-positive / NaN) close on the target day never falls back to a prior close.
    assert offline.value_on(stock | {"20261030": 0.0}, "20261030", suspended=True) is None
    assert offline.value_on(stock | {"20261030": float("nan")}, "20261030", suspended=True) is None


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


@pytest.mark.parametrize("bars", ["complete", "missing_entry", "empty"])
def test_score_skips_halt_lookup_without_a_usable_gap(scoring_market, bars):
    frames, calls, reports = scoring_market
    daily = pd.DataFrame(DATA["daily"].items(), columns=["trade_date", "close"])
    frames["daily"] = {"complete": daily, "missing_entry": daily[daily.trade_date != "20261026"],
                       "empty": pd.DataFrame()}[bars]
    rows = offline.score(None, reports, datetime(2026, 10, 30).date())
    assert not calls
    assert all(("latest" in row["returns"]) == (bars == "complete") for row in rows)


@pytest.mark.parametrize("api,field", [("daily", "close"), ("adj_factor", "adj_factor"), ("index_daily", "close")])
def test_invalid_scoring_prices_are_not_halts(scoring_market, api, field):
    frames, _, reports = scoring_market
    frames[api][field] = 0.0
    with pytest.raises(offline.market.ScreenError, match="无效"):
        offline.score(None, reports, datetime(2026, 10, 30).date())


def test_overflowing_adjusted_price_is_invalid(scoring_market):
    frames, _, reports = scoring_market
    frames["daily"]["close"] = 1e308
    frames["adj_factor"]["adj_factor"] = 1e10
    with pytest.raises(offline.market.ScreenError, match="收盘价或复权因子无效"):
        offline.score(None, reports, datetime(2026, 10, 30).date())


def test_score_opportunities_applies_same_full_day_halt_gate(monkeypatch, scoring_market):
    frames, _, _ = scoring_market
    sample = dict(id=9, code="601877.SH", name="正泰电器", close_day="2026-10-24",
                  completed=_completed(29), source="未建议开仓", reason="已就绪未选",
                  close=25.0, thresholds=[24.0], confirmation="已独立二检")
    monkeypatch.setattr(offline.capital_scoring, "opportunity_samples", lambda db_path: ([dict(sample)], []))
    frames["suspend_d"]["suspend_timing"] = "13:00-13:30"
    short = offline.score_opportunities(None, "unused.db", datetime(2026, 10, 30).date())
    assert short["rows"][0]["returns"] == {} and short["summary"] == []
    frames["suspend_d"]["suspend_timing"] = None
    full = offline.score_opportunities(None, "unused.db", datetime(2026, 10, 30).date())
    assert "latest" in full["rows"][0]["returns"] and full["summary"][0]["n"] == 1


def test_horizons_only_when_matured():
    days = offline.horizon_dates(CAL, "20261026", "20261030")
    assert days == {"latest": "20261030"}
    assert offline.horizon_dates(CAL, "20261030", "20261030") == {}


def test_summary_counts_beat_and_left_tail_per_group():
    rows = [{"source": "batch", "verdict": "需要谨慎", "returns": {"latest": {"excess": e}}} for e in (-0.35, 0.02, 0.10)]
    (group,) = offline.summarize(rows, "verdict")
    assert group["n"] == 3 and group["beat"] == pytest.approx(2 / 3) and group["left_tail"] == pytest.approx(1 / 3)
    assert group["median"] == pytest.approx(0.02)


# ---------- V1: checkpoint forecasts ----------

from a_share_research import forecasts  # noqa: E402
from a_share_research.checking import check  # noqa: E402
from tests.support.reports import MATERIAL, report  # noqa: E402

TABLE = DATA["forecast_table"]  # T.* rows of production report 49 (东方电缆, through 2026-09-30)


def _forecast(**changes):
    return {"metric": "T.revenue", "period": "2026-12-31", "low": 130, "high": 150, "confidence": 75} | changes


def test_next_period_rolls_quarters_and_years():
    assert forecasts.next_period("2026-09-30") == "2026-12-31"
    assert forecasts.next_period("2026-12-31") == "2027-03-31"
    assert forecasts.base_period(TABLE) == "2026-09-30"


def test_forecast_structure_problems():
    assert forecasts.problems(_forecast(), TABLE) == []
    assert len(forecasts.problems(_forecast(period="2026-09-30"), TABLE)) == 1  # must be the next period
    assert len(forecasts.problems(_forecast(metric="M.close"), TABLE)) == 1  # market rows cannot be scored
    assert len(forecasts.problems(_forecast(low=160), TABLE)) == 1
    assert len(forecasts.problems(_forecast(high=True), TABLE)) == 1
    assert len(forecasts.problems(_forecast(confidence=70), TABLE)) == 1
    assert forecasts.problems("130-150", TABLE) == ["forecast 必须是对象"]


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


def test_report_item_shows_forecast_with_row_label_and_unit():
    from support.templates import ENV
    rows = {r["id"]: r for r in TABLE}
    entry = {"text": "观察第四季度收入。", "cites": [], "forecast": _forecast()}
    html = str(ENV.get_template("_macros.html").module.item(entry, 0, rows, {}, "checkpoints", ""))
    assert "预测 · 营业总收入" in html and "130–150</span>亿元，把握 75%" in html
    del entry["forecast"]
    assert "预测" not in str(ENV.get_template("_macros.html").module.item(entry, 0, rows, {}, "checkpoints", ""))


# ---------- V2: single-stock relative call removed from write path; historical display kept ----------

def test_output_schema_does_not_contain_relative():
    from a_share_research.research_mcp import author_prompt
    assert '"relative"' not in author_prompt(MATERIAL)["prompt"]


def test_draft_submission_tools_reject_relative_call():
    from a_share_research.research_mcp import Decision
    from pydantic import ValidationError
    from support import memos

    draft = memos.decision(MATERIAL) | {"relative": {"call": "跑赢", "confidence": 55}}
    with pytest.raises(ValidationError, match="relative") as rejected:
        Decision.model_validate(draft)
    assert [e["loc"] for e in rejected.value.errors()] == [("relative",)]


def test_report_header_shows_relative_call():
    from support.templates import ENV
    template = (Path(__file__).resolve().parents[1] / "a_share_research/templates/report.html").read_text()
    line = next(line_text for line_text in template.splitlines() if 'class="relative-call"' in line_text)
    html = ENV.from_string(line).render(body={"relative": {"call": "跑输", "confidence": 65}})
    assert "6 个月相对判断：跑输中证800全收益，把握 65%" in html
    assert "记分" not in html  # single relative calls are no longer scored
    assert ENV.from_string(line).render(body={}).strip() == ""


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



@pytest.mark.parametrize("today,ended", [("2026-12-31", False), ("2027-01-01", True)])
def test_forecast_period_must_end_before_fetch(today, ended):
    # Every production forecast targets 2026-12-31 (reports 70-78); none can be disclosed before 2027.
    assert offline.period_ended("2026-12-31", datetime.fromisoformat(today).date()) is ended


def test_forecast_missing_disclosed_period_is_not_pending():
    # Real corrected row from the saved evaluation, not a new forecast outcome.
    from support.valuation import STORED
    row = next(r for r in STORED[1]['table'] if r['id'] == 'T.net_profit')
    f = _forecast(metric='T.net_profit', period='2025-03-31')
    result = offline.score_forecast(f, '2024-12-31', row, row)
    assert result['status'] == 'unavailable' and '更正' in result['reason']
    # Remove only explanatory metadata: later saved periods still prove this is not pending.
    without_reason = {k: v for k, v in row.items() if k != 'unavailable'}
    assert offline.score_forecast(f, '2024-12-31', without_reason, row)['status'] == 'unavailable'
    summary = offline.summarize_forecasts([{'first': True, 'code': '000858', 'forecast': f, 'result': result}])
    assert summary['pending'] == 0 and summary['unavailable'] == 1 and summary['compared'] == 0
    # Unknown future values remain pending; a missing baseline must not hide a known actual.
    assert offline.score_forecast(_forecast(), '2026-09-30', row, row)['status'] == 'pending'
    known = offline.score_forecast(_forecast(metric='T.net_profit', period='2026-09-30'), '2026-06-30', row, {})
    assert known['status'] == 'scored' and known['baseline'] is None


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


@pytest.mark.parametrize(("source", "contract"), [("holdings_context", 12), ("active", 11)])
def test_price_wait_cutoff_is_independent_per_mode_and_contract(monkeypatch, source, contract):
    import pandas as pd

    def daily(pro, api, *, ts_code, start_date, end_date, fields):
        assert (api, ts_code, fields) == ("daily", "600900.SH", "trade_date,low")
        return pd.DataFrame([(day, low) for day, low in LOWS.items() if start_date <= day <= end_date],
                            columns=["trade_date", "low"])

    monkeypatch.setattr(offline.market, "retrying_query", daily)
    # Replay the same price wait with observations ending either side of its first touch.
    today = datetime(2026, 8, 7).date()
    blind = {"code": "600900.SH", "source": "active", "contract": 12, "stance": "等价格",
             "stance_calc": {"price": 27.55, "valid_until": "2027-01-20"}, "entry": "20260720",
             "returns": {"latest": {"date": "20260806"}}}
    other = blind | {"source": source, "contract": contract, "returns": {"latest": {"date": "20260807"}}}
    baseline, = offline.score_stances(None, [dict(blind)], today)
    pending, hit = offline.score_stances(None, [blind, other], today)
    assert pending["stance_outcome"] == baseline["stance_outcome"] == {"status": "pending"}
    assert hit["stance_outcome"] == {"status": "hit", "date": "20260807"}


@pytest.mark.parametrize("lows", [[], [0], [float("nan")]])
def test_expired_wait_requires_valid_lows(monkeypatch, lows):
    import pandas as pd

    bars = pd.DataFrame({"trade_date": ["20260807"] * len(lows), "low": lows})
    monkeypatch.setattr(offline.market, "retrying_query", lambda *a, **kw: bars)
    row = dict(code="600900.SH", source="active", stance="等价格", entry="20260807",
               stance_calc=dict(price=27.55, valid_until="2026-08-07"), returns={"latest": {"date": "20260807"}})
    with pytest.raises(offline.market.ScreenError, match="最低价"):
        offline.score_stances(None, [row], datetime(2026, 8, 7).date())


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


def test_future_checkpoint_is_pending_without_fetching_financials():
    captured = json.loads(Path(__file__).with_name('data').joinpath('legacy-stance-20261104.json').read_text())
    for action, field in [('等证据', 'trigger'), ('现在分批', 'add_trigger')]:
        row = {'stance': action, 'stance_calc': {field: captured['body']['stance']['trigger']},
               'trigger': captured['body']['stance']['trigger'], 'returns': {}, 'code': captured['code']}
        assert offline.score_stances(None, [row], datetime(2026, 11, 4).date())[0]['stance_outcome'] == {'status': 'pending'}


def test_stance_dedup_ignores_earlier_same_month_unrecorded_report(tmp_path, monkeypatch):
    import sys
    from a_share_research import db
    captured = json.loads(Path(__file__).with_name('data').joinpath('legacy-stance-20261104.json').read_text())
    recorded_body = captured['body']
    unrecorded_body = {k: v for k, v in recorded_body.items() if k not in ('stance', 'stance_calc')}
    request = json.dumps({'question': '现金流变化', 'feedback': None})
    path = tmp_path / 'stance-dedup.db'
    with db.migrate_database(path) as conn:
        for report_id, created, body in (
            (1, '2026-11-01T10:00:00+08:00', unrecorded_body),
            (2, '2026-11-05T10:00:00+08:00', recorded_body),
        ):
            run_id = db.create_run(conn, captured['code'], status='done')
            conn.execute('UPDATE runs SET created_at=?, request=? WHERE id=?', (created, request, run_id))
            insert_captured_report(conn, run_id, captured['code'], captured['name'],
                           recorded_body['document']['period'], True, captured['verdict'], body)
            conn.execute('UPDATE reports SET id=?, created_at=? WHERE run_id=?', (report_id, created, run_id))
        conn.commit()
    assert [r['id'] for r in offline.load_reports(str(path))] == [1]

    monkeypatch.setattr(offline.market, 'client', lambda: None)
    monkeypatch.setattr(offline, 'score', lambda pro, rows, today: [
        row | {'entry': '20261106', 'mv': 500.0, 'size': '中', 'returns': {'latest': {'excess': 0.02}}}
        for row in rows
    ])
    v0_out = tmp_path / 'v0.json'
    monkeypatch.setattr(sys, 'argv', ['validation', '--database', str(path), '--json', str(v0_out)])
    with patch.object(offline, '_load_eligible_reports', wraps=offline._load_eligible_reports) as load:
        offline.main()
    load.assert_called_once_with(str(path), None)
    v0_data = json.loads(v0_out.read_text())
    assert [r['id'] for r in v0_data['rows']] == [1]
    assert [r['id'] for r in v0_data['stance_rows']] == [2]
    assert v0_data['summary']['stance'][0]['stance'] == '等证据'

    stance_out = tmp_path / 'stances.json'
    monkeypatch.setattr(offline, 'score_stances', lambda pro, rows, today: [
        row | {'stance_outcome': {'status': 'pending'}} for row in rows
    ])
    monkeypatch.setattr(sys, 'argv', ['validation', '--database', str(path), '--stances', '--json', str(stance_out)])
    offline.main()
    stance_data = json.loads(stance_out.read_text())
    assert [r['id'] for r in stance_data['rows']] == [2]
    assert '等证据·pending' in stance_data['summary']


@pytest.mark.parametrize("api", ["daily", "adj_factor", "index_daily", "daily_basic"])
def test_scoring_market_joins_reject_duplicates(scoring_market, api):
    frames, _, reports = scoring_market
    frames[api] = pd.concat([frames[api], frames[api].head(1)])
    with pytest.raises(offline.market.ScreenError, match="重复"):
        offline.score(None, reports, datetime(2026, 10, 30).date())


@pytest.mark.parametrize("days", [[], ["20261026", "20990101"]])
def test_missing_factor_cannot_be_replaced_by_another_date(scoring_market, days):
    frames, _, reports = scoring_market
    frames["adj_factor"] = pd.DataFrame({"trade_date": days, "adj_factor": [1.0] * len(days)})
    with pytest.raises(offline.market.ScreenError, match="收盘价或复权因子无效"):
        offline.score(None, reports, datetime(2026, 10, 30).date())


def test_repeated_calendar_date_cannot_shift_horizons(monkeypatch):
    frame = pd.DataFrame({"cal_date": ["20261026", "20261026", "20261027"]})
    monkeypatch.setattr(offline.market, "retrying_query", lambda *a, **kw: frame)
    with pytest.raises(offline.market.ScreenError, match="重复交易日"):
        offline.market.trade_days(None, "20261026", "20261027")


def test_trigger_met_against_disclosed_text_values():
    up = {'metric': 'T.op_cash', 'period': '2026-09-30', 'op': '>=', 'value': 0}
    assert offline.trigger_met(up, '0.00') is True and offline.trigger_met(up, '-1.57') is False
    assert offline.trigger_met(up | {'op': '<='}, '-1.57') is True
    assert offline.trigger_met(up, None) is None and offline.trigger_met(up, 'n/a') is None and offline.trigger_met(up, True) is None


def test_boundary_stances_are_summarized_apart():
    rows = [{"stance": "现在分批", "boundary": True, "returns": {"latest": {"excess": 0.10}}},
            {"stance": "现在分批", "boundary": False, "returns": {"latest": {"excess": -0.02}}},
            {"stance": "现在分批", "boundary": None, "returns": {"latest": {"excess": 0.04}}}]
    summary = offline.summarize_stances(rows)
    assert summary["现在分批·边界"] == {"n": 1, "scored": 1, "mean_excess": pytest.approx(0.10)}
    assert summary["现在分批"] == {"n": 2, "scored": 2, "mean_excess": pytest.approx(0.01)}


# ---------- V5: agenda status scoring ----------

def _agenda_row(report_id, code, period, items, completed="2027-04-01T10:00:00+08:00", prior_period="2026-09-30"):
    return {"id": report_id, "code": code, "name": code, "source": "active", "period": period,
            "prior_period": prior_period, "prior_status": items, "completed": datetime.fromisoformat(completed)}


def test_groups_never_read_an_unknown_as_nothing_having_happened():
    decided = {"ref": "risks[0]", "status": "仍存在"}
    assert offline.agenda_group([decided, {"ref": "checkpoints[0]", "status": "已触发"}]) == "存在已发生或已触发"
    assert offline.agenda_group([decided, {"ref": "checkpoints[0]", "status": "未触发"}]) == "全部判定且无此类事项"
    assert offline.agenda_group([decided, {"ref": "risks[1]", "status": "无法判断"}]) == "未判明"
    assert offline.agenda_group([{"ref": "checkpoints[0]", "status": "未到期"}]) == "未判明"
    assert offline.agenda_group([]) == "未判明"


def test_sample_filters_before_deduplicating():
    item = [{"ref": "risks[0]", "status": "已发生"}]
    split = offline.agenda_sample([
        _agenda_row(1, "A", "2026-12-31", None, "2027-04-01T10:00:00+08:00"),  # earliest, but unrecorded
        _agenda_row(2, "A", "2026-09-30", item, "2027-04-02T10:00:00+08:00"),  # same period as its prior
        _agenda_row(3, "A", "2026-12-31", item, "2027-04-03T10:00:00+08:00"),
        _agenda_row(4, "A", "2026-12-31", item, "2027-04-04T10:00:00+08:00"),  # a rerun of 3
    ])
    assert [r["id"] for r in split["picked"]] == [3]
    assert [r["id"] for r in split["unrecorded"]] == [1] and [r["id"] for r in split["reruns"]] == [2]


def test_tally_keeps_undecided_out_of_the_shares_and_names_each_reports_unknowns():
    result = offline.agenda_tally([_agenda_row(1, "A", "2026-12-31", [
        {"ref": "risks[0]", "status": "已发生"}, {"ref": "risks[1]", "status": "仍存在"},
        {"ref": "risks[2]", "status": "无法判断"}, {"ref": "checkpoints[0]", "status": "未到期"},
        {"ref": "checkpoints[1]", "status": "已触发"}, {"ref": "checkpoints[2]", "status": "未触发"}])])
    assert result["occurred"] == 0.5 and result["triggered"] == 0.5
    assert result["per_report"][0]["unknown"] == pytest.approx(1 / 6)
    assert offline.agenda_tally([])["occurred"] is None


def test_agenda_cli_reads_real_history_without_market_data(tmp_path):
    from a_share_research import db
    conn = db.migrate_database(tmp_path / "app.db")
    load_continuation(conn)
    conn.close()
    loaded = offline.load_agenda(str(tmp_path / "app.db"))
    assert 39 in {r["id"] for r in loaded} and 37 not in {r["id"] for r in loaded}
    result = offline.score_agenda(loaded)  # no recorded status yet, so no provider is touched
    assert result["rows"] == [] and result["unrecorded"] == len(loaded)
    assert "入样 0 份" in offline.agenda_lines(result)[0]


def test_agenda_lines_formats_pooled_returns_without_profile_sha256():
    result = {
        "rows": [{"id": 1, "code": "600519", "source": "active", "contract": 24,
                  "profile_sha256": "abc", "input_mode": "blind"}],
        "unrecorded": 0, "reruns": 0,
        "tally": {"counts": {"risks": {"已缓解": 1}, "checkpoints": {"未触发": 1}},
                  "occurred": 0.0, "triggered": 0.0,
                  "per_report": [{"id": 1, "code": "600519", "items": 2, "unknown": 0.0}]},
        "profile_groups": [{"contract": 24, "profile_sha256": "abc", "input_mode": "blind",
                            "tally": {"occurred": 0.0, "triggered": 0.0}}],
        "groups": {"全部判定且无此类事项": {"reports": 1, "scored": 1, "pending_entry": 0, "no_market_data": 0}},
        "returns": offline.summarize(
            [{"source": "active", "group": "全部判定且无此类事项", "input_mode": "blind",
              "returns": {"20d": {"excess": 0.025}}}], "group"),
    }
    lines = offline.agenda_lines(result)
    assert any("active·全部判定且无此类事项 20d：n=1" in line for line in lines)


def test_contract_filter_and_report_counts_use_captured_records(tmp_path, monkeypatch, caplog):
    """Only contract metadata is added to a captured report; financial facts stay intact."""
    import logging
    import sqlite3
    import sys

    captured = json.loads(Path(__file__).with_name('data').joinpath('hypotheses_v3.json').read_text())
    database = tmp_path / 'contracts.db'
    with sqlite3.connect(database) as conn:
        for table in ('runs', 'reports'):
            records = captured[table]
            columns = list(records[0])
            conn.execute(f"CREATE TABLE {table} ({','.join(columns)})")
            conn.executemany(f"INSERT INTO {table} VALUES ({','.join('?' for _ in columns)})",
                             [[row[k] for k in columns] for row in records])
        # Give the archived rows their v32 intents without rewriting their requests.
        conn.execute("ALTER TABLE runs ADD COLUMN intent")
        conn.execute("UPDATE runs SET intent=CASE WHEN id=16 THEN 'feedback' WHEN id=88 THEN 'event_review' "
                     "WHEN id>=89 THEN 'continuation' ELSE 'user_question' END")
        conn.execute("ALTER TABLE reports ADD COLUMN coverage")
        conn.execute("UPDATE reports SET coverage=json_extract(body, '$.coverage')")
        conn.commit()
        eligible = offline.load_reports(str(database))
        chosen = eligible[0]['id']
        conn.execute("UPDATE reports SET body=json_set(body, '$.judgment', json(?)) WHERE id=?",
                     (json.dumps({'contract': 1}), chosen))
    all_rows = offline.load_reports(str(database))
    assert all(r['contract'] is None for r in eligible)
    selected = offline.load_reports(str(database), 1)
    assert [r['id'] for r in selected] == [chosen]
    assert all(r['contract'] is None for r in offline.load_reports(str(database), 0))
    assert offline.load_reports(str(database), 999) == []
    assert offline.filter_contract(all_rows, None) == all_rows
    assert offline.contract_counts(selected + selected) == [{'contract': 1, 'label': '1', 'count': 1}]
    assert '未记录' in offline.contract_line(eligible)
    assert offline.load_zone_reports(str(database), 999) == []
    assert offline.load_forecasts(str(database), 999) == []
    assert offline.score_agenda(offline.load_agenda(str(database), 999))["rows"] == []

    output = tmp_path / 'forecast-contracts.json'
    monkeypatch.setattr(sys, 'argv', ['judgment_scoring_offline', '--database', str(database), '--forecasts',
                                    '--contract', '999', '--json', str(output)])
    with caplog.at_level(logging.INFO):
        offline.main()
    assert '按判断契约的入样数：无' in caplog.text
    assert json.loads(output.read_text())['contracts'] == []


def test_batch_contract_is_taken_from_scored_ranking():
    from copy import deepcopy

    from a_share_research import model_profile
    from support.batches import ranked_groups

    capture = json.loads(Path(__file__).with_name('data').joinpath('hypotheses_v3.json').read_text())
    batch = deepcopy(capture['batch'])
    batch['h1_meta'] = batch.pop('selection')['ranking'] | {
        'judgment': model_profile.judgment_identity() | {'contract': 1},
    }
    batch['groups'] = ranked_groups(batch['h1_meta']['order'])
    result = offline.score_h1_batch(batch, [], {}, {})
    assert result['contract'] == 1 and result['profile_sha256'] == model_profile.PROFILE_SHA256
    assert offline.contract_counts([result]) == [{'contract': 1, 'label': '1', 'count': 1}]


def test_contract_filter_runs_before_first_report_dedup(tmp_path):
    """A contract-1 rerun in the same month is that contract's first report; unfiltered dedup is unchanged."""
    from a_share_research import db

    data = Path(__file__).with_name('data')
    row = json.loads(data.joinpath('valuation-warning-reports-20261105.json').read_text())['reports'][0]
    forecast = json.loads(data.joinpath('k7a-forecast-report.json').read_text())['report']
    # Same real report as the diagnostic-isolation test, so all four scored readers accept it.
    body = row['body'] | {'prior': {'report_id': 1, 'period': '2026-06-30'}, 'prior_status': [],
                          'table': forecast['body']['table'], 'checkpoints': forecast['body']['checkpoints']}
    request = json.dumps({'question': '现金流', 'feedback': None})
    conn = db.migrate_database(tmp_path / 'app.db')
    # Marked variant: report 701 is a later same-month rerun of 700 that carries contract 1.
    later = row['created_at'][:11] + '23:59:00+08:00'  # same day, so same month and same agenda period
    for report_id, created, judgment in ((700, row['created_at'], None), (701, later, {'contract': 1})):
        conn.execute('INSERT INTO runs(id,kind,code,status,created_at,intent,request) VALUES (?,?,?,?,?,?,?)',
                     (report_id, 'research', row['code'], 'done', created, 'user_question', request))
        conn.execute('INSERT INTO reports(id,run_id,code,period,passed,body,created_at) VALUES (?,?,?,?,?,?,?)',
                     (report_id, report_id, row['code'], row['period'], 1,
                      json.dumps(body | ({'judgment': judgment} if judgment else {})), created))
    conn.commit()
    conn.close()
    path = str(tmp_path / 'app.db')

    assert [r['id'] for r in offline.load_reports(path)] == [700]  # original unfiltered dedup kept
    assert [r['id'] for r in offline.load_reports(path, 1)] == [701]
    assert [r['id'] for r in offline.load_reports(path, 0)] == [700]
    assert {(f['report'], f['first']) for f in offline.load_forecasts(path)} >= {(700, True), (701, False)}
    assert {f['report'] for f in offline.load_forecasts(path, 1) if f['first']} == {701}
    assert [r['id'] for r in offline.agenda_sample(offline.load_agenda(path))['picked']] == [700]
    assert [r['id'] for r in offline.agenda_sample(offline.load_agenda(path, 1))['picked']] == [701]
    assert [r['id'] for r in offline.load_zone_reports(path, 1)] == [701]
