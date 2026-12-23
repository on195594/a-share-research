"""Chart geometry and report folds on captured financial series, price bars and report records.

Charts must only redraw saved values: labels and readouts reuse saved display strings, and a
missing or unreconciled value draws no mark rather than a zero.
"""
import copy
import json
from pathlib import Path

import pytest

from support.templates import ENV
from support.batches import groups as tracked_groups
from support.financials import CAPTURES, build, frames

from a_share_research import charts, screening
from a_share_research.material import financial_table

ROOT = Path(__file__).resolve().parents[1]
RECORDS = json.loads((ROOT / "tests/data/continuation-records.json").read_text())["records"]


@pytest.mark.parametrize("invalid", ["NaN", "1e308"])
def test_invalid_saved_numbers_do_not_reach_svg_geometry(invalid):
    # Corrupt a captured display cell; malformed geometry must not crash the reading page.
    series = build("000858")
    series["annual"]["rows"][0]["values"]["2021-12-31"]["display"] = invalid
    assert charts.number(invalid) is None
    json.dumps(charts.financial_charts({"series": series}, []), allow_nan=False)


@pytest.mark.parametrize("code", CAPTURES)
def test_captured_financial_charts_have_finite_geometry(code):
    series = build(code)
    figures = charts.financial_charts({"series": series}, financial_table(frames(CAPTURES[code]), {}))
    for figure in figures:
        chart = figure["chart"]
        # A strict JSON encoding catches nonfinite geometry before it reaches SVG attributes.
        json.dumps(chart, allow_nan=False)
    json.dumps(charts.vitals(series), allow_nan=False)


def figure(figures, title):
    return next(f for f in figures if f["title"].startswith(title))


def vital(panel, label):
    return next(r for r in panel["flows"] + panel["stocks"] if r["label"] == label)


def test_missing_and_unreconciled_cells_draw_nothing_and_say_why():
    series = build("000858")
    quarterly = series["quarterly"]
    target = quarterly["periods"][-2]
    row = next(r for r in quarterly["rows"] if r["id"] == "net_profit")
    reconciled = copy.deepcopy(series)
    cell = next(r for r in reconciled["quarterly"]["rows"] if r["id"] == "net_profit")["values"][target]
    cell.update(display=None, value=None, unreconciled={target: "2026-01-01"})
    before = vital(charts.vitals(series), "归母净利润")
    after = vital(charts.vitals(reconciled), "归母净利润")
    index = quarterly["periods"][-8:].index(target)
    assert not before["spark"]["bars"][index]["missing"] and "h" in before["spark"]["bars"][index]
    assert before["spark"]["bars"][index]["tip"].startswith(f"{charts._period_label(target, 'quarterly')} 归母净利润："
                                                            f"{row['values'][target]['display']} 亿元")
    assert after["spark"]["bars"][index]["missing"] and "h" not in after["spark"]["bars"][index]
    assert after["spark"]["bars"][index]["tip"].endswith("更正版本待核对")
    html = str(ENV.get_template("_charts.html").module.vitals(charts.vitals(reconciled)))
    assert "更正版本待核对" in html


def test_batch_return_summary_keeps_each_selected_group_with_its_benchmarks():
    prices = json.loads((ROOT / "tests/data/screen-prices.json").read_text())
    codes = list(prices["entry"]["prices"])
    benchmarks = {"H00906.CSI": "中证800全收益", "H00300.CSI": "沪深300全收益"}
    batch = {"id": 2, "status": "tracking", "created_at": "2026-11-01", "entry": prices["entry"],
             "marks": {"latest": prices["mark"]}, "rule": {"version": "screen-v1.1", "cost": 0.002, "picks": 5, "benchmarks": benchmarks},
             "groups": tracked_groups([{"code": c,"name":c} for c in codes], l5=codes, q5=codes)}
    results = screening.returns(batch)
    performance = charts.batch_returns(batch, results, {})
    # The selected group stays beside its control and its size benchmark, so it can't read better than it is.
    assert [r["label"] for r in performance["summary"]] == ["大市值选定 L5", "大市值机械 Q5", "中证800全收益"]
    assert performance["summary"][0]["text"] == performance["groups"]["rows"][0]["text"]

    dual = batch | {"rule": batch["rule"] | {"version": "screen-v1.3",
                                             "benchmarks": benchmarks | {"H00852.CSI": "中证1000全收益"}}}
    dual['groups'] = batch['groups'] | tracked_groups(None, sq3=codes[:2], sl3=codes[:2])
    results = screening.returns(dual)
    assert [r["label"] for r in charts.batch_returns(dual, results, {})["summary"]] == [
        "大市值选定 L5", "大市值机械 Q5", "小市值选定 SL3", "小市值机械 SQ3", "中证800全收益", "中证1000全收益"]


def test_waterfall_cash_bridge_and_paired_balance_structure_on_real_series_and_table():
    series = build("000858")
    fin = financial_table(frames(CAPTURES["000858"]), {})
    figures = charts.financial_charts({"series": series}, fin)
    assert not any("近12月滚动" in f["title"] for f in figures)
    bridge = figure(figures, "盈利与现金流转化")
    assert bridge["kind"] == "waterfall"
    assert [row["flow_mode"] for row in bridge["chart"]["rows"]] == [None, None, "operating", "capex", "free_cash_flow"]
    html = str(ENV.get_template("_charts.html").module.figure(bridge))
    assert "利润" in html and "现金流" in html
    # Mutation check: a missing step or missing FCF in waterfall draws no capex bridge bar and suppresses connectors.
    latest_ann = series["annual"]["periods"][-1]
    for key in ("capex", "fcf"):
        gapped = copy.deepcopy(series)
        next(r for r in gapped["annual"]["rows"] if r["id"] == key)["values"][latest_ann].update(display=None, value=None)
        missing = figure(charts.financial_charts({"series": gapped}, fin), "盈利与现金流转化")["chart"]
        assert missing["rows"][3]["missing"] and not missing["connectors"]
    # Paired balance structure requires a year-earlier period.
    struct = figure(figures, "资金与营运结构")
    assert struct["kind"] == "paired" and len(struct["chart"]["rows"]) >= 3
    no_prior = copy.deepcopy(series)
    latest_bal = no_prior["balance"]["periods"][-1]
    prior_bal = f"{int(latest_bal[:4]) - 1}{latest_bal[4:]}"
    no_prior["balance"]["periods"] = [p for p in no_prior["balance"]["periods"] if p != prior_bal]
    assert not any(f["title"].startswith("资金与营运结构") for f in charts.financial_charts({"series": no_prior}, []))
