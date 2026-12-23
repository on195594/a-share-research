"""Real failed telecom/Gree inputs; mutations probe the same evidence boundary."""
from copy import deepcopy
from decimal import Decimal, localcontext
import json
from pathlib import Path

import pytest

from a_share_research import checking, evidence, valuation
from a_share_research.material import Material
from a_share_research.research_tools import calculate
from a_share_research.sources import Document

DATA = json.loads((Path(__file__).parent / "data/research-calculations-20261105.json").read_text())


def material(code):
    sample = DATA[code]
    base = sample["sources"].get("D0", {})
    return Material(code, sample["document"]["name"], Document(**sample["document"]),
                    base.get("pages", {}), base.get("raw_pages", {}), deepcopy(sample["table"]),
                    sample["market_date"], {"sources": {k: v for k, v in sample["sources"].items() if k != "D0"}})


def stress():
    m = material("000651")
    request = DATA["000651"]["requests"][0]
    row = calculate(m.table, request["label"], "multiply", request["left"],
                    {"assumption": "利润下降20%，保留80%", "value": "0.8", "unit": "倍"})
    m.table.append(row)
    return m, row


@pytest.mark.parametrize("mutation", [
    {"assumption": ""}, {"assumption": " "}, {"value": True}, {"value": "NaN"}, {"value": "Infinity"},
    {"unit": ""}, {"ref": "T.net_profit"}, {"source": "D0"}, {"quote": "0.8"}, {"page": 1},
])
def test_assumption_cannot_impersonate_a_disclosure(mutation):
    m = material("000651")
    operand = {"assumption": "利润保留系数", "value": "0.8", "unit": "倍"} | mutation
    with pytest.raises(ValueError, match="假设输入"):
        calculate(m.table, "压力测试", "multiply", DATA["000651"]["requests"][0]["left"], operand)


def test_unattributed_literal_and_mismatched_units_are_still_rejected():
    m = material("000651")
    with pytest.raises(ValueError, match="计算输入须为"):
        calculate(m.table, **DATA["000651"]["requests"][0])
    with pytest.raises(ValueError, match="无量纲"):
        calculate(m.table, "不能把金额当系数", "multiply", DATA["000651"]["requests"][0]["left"],
                  {"assumption": "错误量纲", "value": "0.8", "unit": "亿元"})


@pytest.mark.parametrize("case", DATA["601728"]["requests"])
def test_real_telecom_parenthesized_lease_outflow_keeps_its_negative_sign(case):
    m = material("601728")
    case = deepcopy(case)
    right = case["right"]
    expected_quote = right.pop("quote")
    right["line"] = {"D0": 23, "D2": 29}[right["source"]]
    row = calculate(m.table, **case, material=m)
    assert expected_quote in row["calculation"]["inputs"][1]["quote"]
    assert Decimal(row["calculation"]["inputs"][1]["value"]) < 0
    assert "assumptions" not in row["calculation"]
    for mutation in ({"value": str(abs(Decimal(str(case["right"]["value"]))))},
                     {"value": "-1"}, {"unit": "张"}, {"quote": "(1,234.56)"}):
        with pytest.raises(ValueError):
            calculate(m.table, **(case | {"right": case["right"] | mutation}), material=m)


@pytest.mark.parametrize("code", DATA)
def test_scenario_tool_exposes_each_downside_and_matches_existing_pricing(code):
    sample = DATA[code]
    rows = valuation.program_rows(sample["valuation"], sample["table"], sample["market_date"])
    calc = valuation.compute(sample["valuation"] | {"rationale": [{"text": "复算捕获的工具输入", "cites": []}]},
                             sample["table"], sample["market_date"])
    assert len(rows) == 10 and len({r["id"] for r in rows}) == 10
    assert Decimal(rows[0]["exact_values"]["result"]) == Decimal(str(calc["v2"]["support_below"]))
    for name in valuation.SCENARIOS:
        annual = next(r for r in rows if r["calculation"].get("scenario") == name and r["calculation"]["metric"] == "annual_return")
        assert Decimal(annual["exact_values"]["result"]) == Decimal(str(calc["scenarios"][name]["annual_return"])) * 100
        assert annual["calculation"]["valuation"] == valuation.pricing_inputs(sample["valuation"])
        assert annual["calculation"]["horizon_years"] == calc["horizon"]


@pytest.mark.parametrize("code", DATA)
@pytest.mark.parametrize("years", [3, 5])
def test_explicit_long_horizon_and_conservative_loss_are_computed_not_just_formulas(code, years):
    # Reuse actual captured scenario inputs, explicitly holding its terminal profit/PE constant.
    # Dividend assumption is an explicit extension, not a historical financial observation.
    m = material(code)
    sample = DATA[code]
    rows = []
    for name, scenario in sample["valuation"]["scenarios"].items():
        exit_cap = calculate(m.table, f"{name}正常化退出市值", "multiply",
                             {"assumption": f"{name}正常化退出利润", "value": scenario["profit"][-1], "unit": "亿元"},
                             {"assumption": f"{name}退出PE", "value": scenario["exit_pe"], "unit": "倍"})
        m.table.append(exit_cap)
        dividends = calculate(m.table, f"{name}累计现金分红", "multiply",
                              {"assumption": "补充测算假设每年分红按末年利润及既定派息率保持，非披露承诺",
                               "value": str(Decimal(str(scenario["profit"][-1])) * Decimal(str(sample["valuation"]["payout_pct"])) / 100), "unit": "亿元"},
                              {"assumption": "持有期间分红次数", "value": years, "unit": "倍"})
        m.table.append(dividends)
        total = calculate(m.table, f"{name}退出价值加累计分红", "sum", {"ref": exit_cap["id"]}, {"ref": dividends["id"]})
        m.table.append(total)
        row = calculate(m.table, f"{name}补充年化回报", "annual_return", {"ref": total["id"]},
                        {"ref": "M.total_mv", "period": m.market_date}, holding_years=years)
        m.table.append(row)
        with localcontext() as context:
            context.prec = 40
            inputs = row["calculation"]["normalized_inputs"]
            expected = ((Decimal(inputs[0]["value"]) / Decimal(inputs[1]["value"])) ** (Decimal(1) / years) - 1) * 100
        assert Decimal(row["exact_values"]["result"]) == expected
        assert row["unit"] == "%" and "假设" in row["calculation"]["precision"]
        assert row["calculation"]["assumptions"][-1]["value"] == str(years)
        candidates = checking._candidate_entries([{"ref": row["id"]}], {row["id"]: row}, m.source_registry())
        assert any(c.value == years and c.assumed for c in candidates)
        rows.append(row)
    assert len(rows) == 3
    if code == "601728" and years == 3:
        assert Decimal(rows[0]["exact_values"]["result"]) < 0  # actual captured conservative assumptions


def test_factual_support_wins_over_identical_assumption_only_where_available():
    m, _ = stress()
    # Reuse Gree's disclosed profit as a flat-profit scenario, with no factual operand.
    amount = next(r for r in m.table if r["id"] == "T.net_profit")["values"]["2025-12-31"]
    flat = calculate(m.table, "利润持平", "multiply",
                     {"assumption": "情景利润基数", "value": amount, "unit": "亿元"},
                     {"assumption": "假设持平", "value": "1", "unit": "倍"})
    m.table.append(flat)
    text = f"归母净利润为{amount}亿元。"
    cites = [{"ref": flat["id"]}]
    draft = {"summary": text, "body": [{"text": text, "cites": cites}]}
    def assumed():
        errors, rows = evidence.check_citations(cites, m.source_registry(), m.table)
        assert not errors
        candidates = checking._candidate_entries(cites, rows, m.source_registry())
        return evidence.figure_support(evidence.checked_numbers(text)[0], candidates).assumed
    assert assumed()
    cites.append({"ref": "T.net_profit", "period": "2025-12-31"})
    assert not assumed()
    assert not [p for p in checking.check(draft, m) if p["where"] in {"summary", "body[0]"}]


def test_parenthesized_amount_is_negative_but_note_numbers_keep_either_sign():
    from a_share_research.evidence import signed_numbers
    assert signed_numbers("(18,271,433,398.44)") == [Decimal("-18271433398.44")]
    assert signed_numbers("（4,517,748,687.12）") == [Decimal("-4517748687.12")]
    assert set(signed_numbers("见附注七(12)")) >= {Decimal(12), Decimal(-12)}


def captured_pages(key):
    capture = json.loads((Path(__file__).parent / "data/unit-scope-pages.json").read_text())["documents"]
    return next(d for d in capture if d["key"] == key)["pages"]


def test_calculate_all_captured_split_shapes():
    from support.split_numbers import DATA, material
    m = material()
    # The page-111 sample continues an equity statement whose 元 is declared on page 110 of the same report.
    m.extra["sources"]["D3"]["pages"] = m.extra["sources"]["D3"]["pages"] | captured_pages("zhuye_annual")
    ranges = [(21, 23), (21, 23), (24, 26), (32, 33), (16, 17), (16, 18)]
    for sample, (first, last) in zip(DATA['samples'], ranges, strict=True):
        operand = {'source': 'D3', 'page': sample['page'], 'line': first, 'end_line': last,
                   'value': (sample['head'] + sample['tail']).replace(',', ''), 'unit': '元'}
        row = calculate(m.table, '原数复算', 'difference', operand, operand, material=m)
        assert Decimal(row['exact_values']['result']) == 0


def test_calculate_keeps_the_sign_of_a_split_amount():
    from support.split_numbers import DATA
    # The negative samples sit on page 112 of one report; its equity statement declares 元 on page 110.
    pages = captured_pages("autel_half")
    assert pages["112"] == DATA["pages"]["layout"]["112"]
    m = material("000651")
    m.extra["sources"]["D3"] = {"pages": pages, "raw_pages": {"112": DATA["pages"]["raw"]["112"]}}
    for sample, first in zip(DATA['negative'], (10, 18), strict=True):
        operand = {'source': 'D3', 'page': sample['page'], 'line': first, 'end_line': first + 2, 'unit': '元'}
        row = calculate(m.table, '原数复算', 'difference', operand | {'value': sample['value']},
                        operand | {'value': sample['value']}, material=m)
        assert Decimal(row['exact_values']['result']) == 0
        with pytest.raises(ValueError):
            calculate(m.table, '错误符号', 'difference', operand | {'value': sample['value'].lstrip('-')},
                      operand | {'value': sample['value']}, material=m)
