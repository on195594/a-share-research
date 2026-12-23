"""Mechanical report checks, on excerpts and figures from 贵州茅台2025年年度报告 and TuShare."""

from copy import deepcopy
import json
from pathlib import Path

import pytest

from a_share_research.material import Material
from a_share_research.checking import check
from a_share_research.report import ContinuationRun, UserQuestionRun
from support.reports import MATERIAL, SALES, SALES_ROW, report


def test_number_missing_from_cited_source_is_flagged():
    bad = report(risks=[{"text": "经营现金流降至600.00亿元。", "cites": [{"ref": "T.op_cash"}]}])
    assert [p["where"] for p in check(bad, MATERIAL)] == ["risks[0]"]


def test_quote_not_in_cited_page_is_flagged():
    bad = report(body=[{"text": "公司加大了渠道投入。", "cites": [{"page": 9, "quote": "本期大幅增加渠道建设投入和经销商返利"}]}])
    assert [p["where"] for p in check(bad, MATERIAL)] == ["body[0]"]


def test_years_and_months_are_not_checked_as_figures():
    ok = report(body=[{"text": "截至2025-12-31，600519在2025年12月销售费用增加主要因为广告宣传。", "cites": [SALES]}])
    assert check(ok, MATERIAL) == []
    # A code is skipped as an identifier, never accepted as a figure at some scale (600519 × 1e-4 ≈ 60.05).
    bad = report(body=[{"text": "600519销售费用率约60.05%。", "cites": [SALES]}])
    assert [p["where"] for p in check(bad, MATERIAL)] == ["body[0]"]


def test_cited_calculation_supports_its_verified_inputs_and_input_periods():
    from a_share_research.research_tools import calculate
    material = deepcopy(MATERIAL)
    calc = calculate(material.table, "现金流差额", "difference",
                     {"ref": "T.op_cash", "period": "2025-12-31"},
                     {"ref": "T.op_cash", "period": "2024-12-31"})
    material.table.append(calc)
    ok = report(body=[{"text": f"经营现金流由924.64亿元变为615.22亿元，差额为{calc['values']['result']}亿元。",
                            "cites": [{"ref": "C.1", "period": "2025-12-31"}]}])
    assert check(ok, material) == []


def test_checkpoint_thresholds_must_come_from_cited_figures():
    bad = report()
    bad["checkpoints"][0]["text"] = "下一期经营现金流若低于700.00亿元，说明现金转化未恢复。"
    assert [p["where"] for p in check(bad, MATERIAL)] == ["checkpoints[0]"]
    # Reports written before checkpoints existed fail the current contract on replay.
    legacy = report()
    del legacy["checkpoints"]
    assert [p["where"] for p in check(legacy, MATERIAL)] == ["checkpoints"]


@pytest.mark.parametrize("question", ["高于600亿元？", "能否达到600亿元？", "经营现金流600亿元是否属实？"])
def test_question_wording_never_exempts_a_number_from_source_checks(question):
    material = deepcopy(MATERIAL)
    material.request = UserQuestionRun(question=question)

    def problems(text):
        return check(report(answer=[{"text": text, "cites": [{"ref": "T.op_cash"}]}]), material)

    assert not problems("相对报告37，经营现金流615.22亿元，超过题设门槛。")
    for claim in ("经营现金流高于600亿元。", "经营现金流为600亿元。", "经营现金流保持在600亿元以上。", "现金流占比37%。"):
        assert [p["where"] for p in problems(claim)] == ["answer[0]"], claim


def test_page_references_and_product_codes_are_identifiers_not_figures():
    # Captured 10-30 drafts: "半年报第51页" (run 62) and "HDM1002" (run 63) triggered full repairs.
    draft = report(answer=[{"text": "销售费用同比增长28.62%（年报第51页、第11—12页）；HDM1002、GLP-1 研发另述。",
                            "cites": [SALES_ROW]}])
    assert check(draft, MATERIAL) == []
    # Mutation: the same digits as amounts, or behind a currency prefix, still need sources.
    for text in ("销售费用约51亿元。", "研发投入1002万元。", "销售费用约RMB100亿元。", "HDM 1002万元。",
                 "销售费用约rmb100亿元。", "ROE15.2%。", "PE30倍。", "EPS2.35元。", "ABC1002万元。", "XY15%。"):
        bad = report(answer=[{"text": text, "cites": [SALES_ROW]}])
        assert [p["where"] for p in check(bad, MATERIAL)] == ["answer[0]"], text


SPLIT = json.loads((Path(__file__).parent / "data" / "split-table-amounts.json").read_text())


def split_material() -> Material:
    material = deepcopy(MATERIAL)
    material.pages[SPLIT["page"]] = SPLIT["layout"]
    material.raw_pages[SPLIT["page"]] = SPLIT["raw"]
    return material


def test_table_amounts_split_across_lines_are_rejoined_from_the_quoted_page():
    # Captured run 60: "24,213,317." and "52" sit on different lines in both extractions.
    cite = {"page": SPLIT["page"], "quote": SPLIT["quote"]}
    draft = report(body=[{"text": "存货跌价准备合计24,213,317.52元，年初28,798,226.34元。", "cites": [cite]}])
    assert check(draft, split_material()) == []
    # Mutation: a near-miss amount, or a quote without the decimal half, is not supported.
    bad = report(body=[{"text": "存货跌价准备合计24,213,317.53元。", "cites": [cite]}])
    assert [p["where"] for p in check(bad, split_material())] == ["body[0]"]
    first_line = {"page": SPLIT["page"], "quote": SPLIT["quote"].split("\n")[0]}
    bad = report(body=[{"text": "存货跌价准备合计24,213,317.52元。", "cites": [first_line]}])
    assert [p["where"] for p in check(bad, split_material())] == ["body[0]"]


def test_run154_split_amounts_and_yuan_scaling():
    from support.split_numbers import RUN, CITE, material
    for text in (RUN['text'], '账面价值2,682,208,991.65元，可收回金额2,740,768,580.00元。',
                 '账面价值26.8221亿元，可收回金额27.4077亿元。'):
        problems = check(report(risks=[{'text': text, 'cites': [CITE]}]), material())
        # The exact captured paragraph also cites other pages not needed by this fixture.
        assert not [p for p in problems if '数字 2.68221e+09' in p['problem']
                    or '数字 2.74077e+09' in p['problem']]
        if text != RUN['text']:
            assert problems == []


def test_all_captured_split_shapes():
    from support.split_numbers import DATA, material
    for sample in DATA['samples']:
        cite = {'source': 'D3', 'page': sample['page'], 'quote': sample['head'] + '\n' + sample['tail']}
        text = '金额' + sample['head'] + sample['tail'] + '元。'
        assert check(report(body=[{'text': text, 'cites': [cite]}]), material()) == []


def test_split_amount_mutations_are_rejected():
    from decimal import Decimal
    from a_share_research.evidence import rejoined_numbers
    from support.split_numbers import mutations, material
    for cite, value in mutations():
        problems = check(report(body=[{'text': f'金额{value}元。', 'cites': [cite]}]), material())
        assert problems, (cite, value)
        assert Decimal(value) not in rejoined_numbers(cite, material().source_registry())


def test_negative_split_amounts_are_supported():
    from support.split_numbers import DATA, material
    for sample in DATA['negative']:
        cite = {'source': 'D3', 'page': sample['page'], 'quote': sample['head'] + '\n' + sample['tail']}
        assert check(report(body=[{'text': f"金额{sample['head']}{sample['tail']}元。", 'cites': [cite]}]), material()) == []


def test_note_number_above_an_amount_is_not_part_of_it():
    # Captured: "5" and "0" both sit above "2,376,681.61"; they are table indexes, not leading digits.
    from support.split_numbers import DATA, material
    sample = DATA['no_comma_head']
    cite = {'source': 'D3', 'page': sample['page'], 'quote': sample['head'] + '\n' + sample['tail']}
    bad = report(body=[{'text': f"金额{float(sample['value']):,.2f}元。", 'cites': [cite]}])
    assert [p['where'] for p in check(bad, material())] == ['body[0]']


def _anchored_case(*, same_period_no_events=True, request=ContinuationRun(), prior_urls=()):
    from copy import deepcopy
    from a_share_research import forecasts, valuation
    from support.valuation import assumptions, material as val_material

    mat = val_material()
    mat.request = request
    base_val = assumptions()
    calc = valuation.compute(base_val, mat.table, mat.market_date)
    prior_period = max([mat.doc.period] + [p for r in mat.table if r["id"].startswith("T.") for p in r["values"]])
    anchor = {
        "basis": base_val["basis"],
        "years": base_val["years"],
        "payout_pct": base_val["payout_pct"],
        "scenarios": deepcopy(base_val["scenarios"]),
        "hurdle_price": round(float(calc["v2"]["support_below"]), 4),
        "researched": "2026-11-28",
        "same_period_no_events": same_period_no_events,
    }
    mat.extra = {
        "prior": {
            "report_id": 37,
            "researched": "2026-11-28",
            "period": prior_period,
            "announcement_searches": [],
            "market_date": mat.market_date,
            "risks": [],
            "checkpoints": [],
            "valuation_anchor": anchor,
        },
        "prior_source_urls": list(prior_urls),
    }
    base = forecasts.base_period(mat.table)
    next_p = forecasts.next_period(base)
    profit_val = next(iter(next(r for r in mat.table if r["id"] == "T.net_profit")["values"].values()))
    draft = {
        "verdict": "需要谨慎",
        "summary": f"归母净利润{profit_val}亿元。",
        "risks": [{"text": "盈利承压。", "cites": [{"ref": "T.net_profit"}]}],
        "body": [{"text": "业务保持稳定。", "cites": [{"ref": "T.revenue"}]},
                 {"text": f"归母净利润{profit_val}亿元。", "cites": [{"ref": "T.net_profit"}]}],
        "checkpoints": [{
            "text": f"下期归母净利润若低于{profit_val}亿元需关注。",
            "cites": [{"ref": "T.net_profit"}],
            "forecast": {"metric": "T.net_profit", "period": next_p, "low": 1, "high": 50, "confidence": 60},
        }],
        "prior_status": [],
        "valuation": deepcopy(base_val),
        "stance": {"action": "回避", "text": "维持观察。", "cites": [{"ref": "T.net_profit"}]},
    }
    return mat, draft


def test_prior_valuation_anchor_allows_within_tolerance_and_blocks_each_drift():
    from copy import deepcopy
    from decimal import Decimal

    mat, draft = _anchored_case()
    assert check(draft, mat) == []

    # Exact +8% neutral Y3 profit and -8% exit_pe (within +/-8%), with hurdle within +/-5%: allowed.
    tol = deepcopy(draft)
    tol["valuation"]["scenarios"]["中性"]["profit"][2] = float(
        Decimal(str(tol["valuation"]["scenarios"]["中性"]["profit"][2])) * Decimal("1.08")
    )
    tol["valuation"]["scenarios"]["中性"]["exit_pe"] = float(
        Decimal(str(tol["valuation"]["scenarios"]["中性"]["exit_pe"])) * Decimal("0.92")
    )
    assert check(tol, mat) == []

    # 1) basis switched
    bad_basis = deepcopy(draft)
    bad_basis["valuation"]["basis"] = "core_profit"
    probs = check(bad_basis, mat)
    assert [p["where"] for p in probs] == ["valuation.rationale"] and "basis" in probs[0]["problem"]

    # 2) neutral Y3 profit drift > 8% (keep 保守 <= 中性 <= 乐观)
    bad_profit = deepcopy(draft)
    new_y3 = round(bad_profit["valuation"]["scenarios"]["中性"]["profit"][2] * 0.90, 4)
    bad_profit["valuation"]["scenarios"]["中性"]["profit"][2] = new_y3
    bad_profit["valuation"]["scenarios"]["保守"]["profit"][2] = round(new_y3 * 0.90, 4)
    probs = check(bad_profit, mat)
    assert [p["where"] for p in probs] == ["valuation.rationale"] and "中性情景 Y3 利润" in probs[0]["problem"]

    # 3) neutral exit_pe drift > 8%
    bad_pe = deepcopy(draft)
    bad_pe["valuation"]["scenarios"]["中性"]["exit_pe"] = round(
        bad_pe["valuation"]["scenarios"]["中性"]["exit_pe"] * 0.90, 4
    )
    probs = check(bad_pe, mat)
    assert [p["where"] for p in probs] == ["valuation.rationale"] and "exit_pe" in probs[0]["problem"]

    # 4) hurdle_price drift > 5% while neutral Y3 profit and exit_pe are unchanged
    bad_hurdle = deepcopy(draft)
    bad_hurdle["valuation"]["scenarios"]["保守"]["profit"][2] = 10.0
    bad_hurdle["valuation"]["scenarios"]["保守"]["exit_pe"] = 8.0
    bad_hurdle["valuation"]["scenarios"]["保守"]["probability"] = 80
    bad_hurdle["valuation"]["scenarios"]["中性"]["probability"] = 15
    bad_hurdle["valuation"]["scenarios"]["乐观"]["probability"] = 5
    probs = check(bad_hurdle, mat)
    assert [p["where"] for p in probs] == ["valuation.rationale"] and "期望回报门槛价" in probs[0]["problem"]

    from a_share_research import checking, research_mcp
    rendered = research_mcp.author_prompt(mat, model_calls=40, run_seconds=1800)["prompt"]
    assert f"±{checking.ANCHOR_INPUT_DRIFT_PCT}%" in rendered and f"±{checking.ANCHOR_HURDLE_DRIFT_PCT}%" in rendered
    assert f"±{checking.ANCHOR_HURDLE_DRIFT_PCT}%" in probs[0]["problem"]
    assert "重新调用" not in probs[0]["problem"] and "基线报告未读过的原始出处" not in probs[0]["problem"]
    custom_mat = deepcopy(mat)
    custom_mat.request = UserQuestionRun()
    custom_probs = check(bad_hurdle, custom_mat)
    assert "基线报告未读过的原始出处" in custom_probs[0]["problem"] and "重新调用" not in custom_probs[0]["problem"]


def test_sign_and_non_compound_currency_unit_consistency():
    from copy import deepcopy
    from a_share_research.research_tools import calculate

    mat = deepcopy(MATERIAL)
    calc = calculate(mat.table, "现金流差额", "difference",
                     {"ref": "T.op_cash", "period": "2025-12-31"},
                     {"ref": "T.op_cash", "period": "2024-12-31"})
    mat.table.append(calc)
    mat.pages[12] = "冶炼产锌 22,932 20,612 -4.81 -0.97；每股收益 68.5 元/股；预计资本开支区间 10-20 亿元。"
    mat.raw_pages[12] = mat.pages[12]
    mat.table.append({
        "id": "C.99", "label": "全角负值与每股收益", "unit": "元/股",
        "values": {"result": "68.50"}, "exact_values": {"result": "68.5"},
    })
    table_quote = {"source": "D0", "page": 12, "quote": mat.pages[12]}

    # Positive cases: negative phrasing, explicit minus, fullwidth minus, range hyphen, compound unit, scaling.
    for text, cites in (
        ("经营现金流同比减少309.42亿元。", [{"ref": calc["id"], "period": "result"}]),
        ("经营现金流差额为-309.42亿元。", [{"ref": calc["id"], "period": "result"}]),
        ("冶炼产锌为－4.81%（原文-4.81）。", [table_quote]),
        ("预计资本开支在10-20亿元区间。", [table_quote]),
        ("营业总收入172,054百万元。", [{"ref": "T.revenue", "period": "2025-12-31"}]),
        ("每股收益68.5元/股。", [{"ref": "C.99"}]),
        ("营业总收入1,720.54亿元（即172,054,000,000元）。", [{"ref": "T.revenue", "period": "2025-12-31"}]),
    ):
        assert check(report(body=[{"text": text, "cites": cites}]), mat) == [], text

    # Explicit forged variants: sign flips and currency unit mismatches must be rejected.
    for bad_text, cites in (
        # Synthetic forged variant: negative calculation -309.42 presented as positive profit/inflow.
        ("经营现金流盈利309.42亿元。", [{"ref": calc["id"], "period": "result"}]),
        # Synthetic forged variant: explicit + on negative calculation -309.42.
        ("经营现金流变动+309.42亿元。", [{"ref": calc["id"], "period": "result"}]),
        # Synthetic forged variant: explicit minus on strictly positive table figure 615.22.
        ("经营现金流为-615.22亿元。", [{"ref": "T.op_cash", "period": "2025-12-31"}]),
        # Synthetic forged variant: 亿元 table figure downgraded to 万元 or wrong 亿元 scale.
        ("营业总收入1720.54万元。", [{"ref": "T.revenue", "period": "2025-12-31"}]),
        ("营业总收入17.21亿元。", [{"ref": "T.revenue", "period": "2025-12-31"}]),
    ):
        problems = check(report(body=[{"text": bad_text, "cites": cites}]), deepcopy(mat))
        assert [p["where"] for p in problems] == ["body[0]"], (bad_text, problems)

    # The cited assumption still supports the exact amount without a marker in the second sentence.
    assumed = calculate(mat.table, "假设现金流减半", "multiply",
                        {"ref": calc["id"], "period": "result"},
                        {"assumption": "情景折半测算", "value": "0.5", "unit": "倍"})
    mat.table.append(assumed)
    unmarked_anaphora = "假设明年经营环境显著恶化导致利润大幅下滑。其变动规模达154.71亿元。"
    problems = check(report(body=[{"text": unmarked_anaphora, "cites": [{"ref": assumed["id"], "period": "result"}]}]),
                     deepcopy(mat))
    assert problems == []
    altered = unmarked_anaphora.replace("154.71", "154.72")
    assert [p["where"] for p in check(report(body=[{"text": altered, "cites": [{"ref": assumed["id"]}]}]), mat)] == ["body[0]"]


@pytest.mark.parametrize("mutation", ["row", "period", "unread", "quote"])
def test_check_rejects_fabricated_rebuttal_citations_using_body_citation_rules(mutation, conn):
    from a_share_research import db, research_mcp
    from support import memos

    session = research_mcp.ResearchSession(conn, db.create_run(conn, MATERIAL.code), deepcopy(MATERIAL))
    memos.write(session)
    bad = {"row": "[T.missing]", "period": "[T.op_cash 1900-01-01]",
           "unread": "[D9 p9 L2]", "quote": "[D0 p9 L99]"}[mutation]
    response = {"issue": "R1.1", "reply": f"已核实。{bad}"}
    receipt = session._submit({"responses": [response]})
    assert receipt["status"] == "rejected" and [p["where"] for p in receipt["problems"]] == ["responses[0]"]
    memos.write(session, memos.TEXT.replace("[T.revenue]", bad))
    body = session._submit({})
    assert body["status"] == "rejected" and receipt["problems"][0]["problem"] in [p["problem"] for p in body["problems"]]
    memos.write(session)
    response["reply"] = "已核实。[D0 p9 L2; T.op_cash 2025-12-31]"
    assert session._submit({"responses": [response]})["status"] == "classify"
