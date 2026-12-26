"""The historical reference for third-year profits: read off the company's own last year, never guessed."""
import json
from pathlib import Path

import pandas as pd
import pytest

from a_share_research import base_rates, material, valuation

SAMPLE = json.loads(Path(__file__).with_name("data").joinpath("research-calculations-20261105.json").read_text())["601728"]
DAY = "2026-12-25"


def history(*rows):
    return pd.DataFrame([dict(ts_code="002463.SZ", trade_date=d, total_mv=cap, pe_ttm=pe) for d, cap, pe in rows])


def test_growth_compares_trailing_profit_with_a_year_earlier():
    # 1200/20 = 60 against 900/30 = 30; the later December 2025 row must not stand in for the year-ago one.
    rows = [("2026-12-25", 1200, 20), ("2025-12-26", 900, 10), ("2025-12-25", 900, 30), ("2025-12-24", 900, 45)]
    assert base_rates.growth(history(*rows), DAY) == pytest.approx(1.0)


@pytest.mark.parametrize("rows", [
    [("2026-12-25", 1200, 20)],                                                    # listed this year
    [("2026-12-25", 1200, 20), ("2025-12-25", 900, None)],                         # a loss a year ago
    [("2026-12-25", 1200, None), ("2025-12-25", 900, 30)],                         # a loss now
    [("2026-12-25", 1200, 20), ("2025-11-03", 900, 30)],                           # halted across the date
])
def test_unknown_growth_yields_no_rows(rows):
    assert base_rates.growth(history(*rows), DAY) is None
    assert material.profit_base_rows(history(*rows), DAY) == []


def test_rows_carry_the_bucket_of_this_growth():
    rows = material.profit_base_rows(history(("2026-12-25", 1200, 20), ("2025-12-25", 900, 30)), DAY)
    expected = next(b for b in json.loads(base_rates.TABLE.read_text())["buckets"] if b["above"] == 0.6)
    assert [float(r["exact_values"][DAY]) for r in rows] == [expected[f"p{p}"] for p in (25, 50, 75)]
    assert "+100.0%" in rows[0]["note"] and "60% 至 150%" in rows[0]["note"]


@pytest.mark.parametrize(("change", "band"), [(-40, "低于 P25"), (-10, "P25–P50"), (20, "P50–P75"), (70, "高于 P75")])
def test_band(change, band):
    assert base_rates.band(change, {"p25": -30, "p50": 5, "p75": 60}) == band


@pytest.mark.parametrize(("basis", "multiple", "band"), [("net_profit", "M.pe_ttm", "P50–P75"), ("core_profit", "M.core_pe_ttm", "高于 P75")])
def test_bands_use_trailing_profit_on_the_report_basis(basis, multiple, band):
    day = SAMPLE["market_date"]
    cap = float(next(r for r in SAMPLE["table"] if r["id"] == "M.total_mv")["exact_values"][day])
    value = valuation.pricing_inputs(SAMPLE["valuation"]) | {"basis": basis, "rationale": [{"text": "复算", "cites": []}]}
    target = value["scenarios"]["中性"]["profit"][2]
    table = [r for r in SAMPLE["table"] if r["id"] not in ("M.pe_ttm", "M.core_pe_ttm")]
    # The neutral case is +25% on attributable and +100% on deducted profit.
    for ref, trailing in (("M.pe_ttm", target / 1.25), ("M.core_pe_ttm", target / 2)):
        table.append(material._table_row(ref, ref, "倍", {day: cap / trailing}))
    table += [material._table_row(f"M.profit_base_p{p}", "同类", "%", {day: v}) | {"note": "样本"} for p, v in ((25, -30), (50, 5), (75, 60))]
    assert valuation.program_summary(value, table, day)["third_year_profit_vs_similar_companies"]["中性"] == band
    row = next(r for r in valuation.program_rows(valuation.pricing_inputs(value), table, day) if r["calculation"].get("metric") == "profit_change"
               and r["calculation"]["scenario"] == "中性")
    assert band in row["label"] and float(row["exact_values"]["result"]) == pytest.approx({"net_profit": 25, "core_profit": 100}[basis])
    without = [r for r in table if not r["id"].startswith("M.profit_base")]
    assert valuation.program_summary(value, without, day)["third_year_profit_vs_similar_companies"] is None
