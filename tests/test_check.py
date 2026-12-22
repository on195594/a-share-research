"""Mechanical report checks, on excerpts and figures from 贵州茅台2025年年度报告 and TuShare."""

from copy import deepcopy
import json
from pathlib import Path

import pytest

from a_share_research.workspace import evidence_files
from a_share_research.material import Material, ResearchError
from a_share_research.checking import check
from a_share_research.sources import Document
from support.reports import MATERIAL, SALES, SALES_ROW, load_material, report


def test_number_missing_from_cited_source_is_flagged():
    bad = report(risks=[{"text": "经营现金流降至600.00亿元。", "cites": [{"ref": "T.op_cash"}]}])
    assert [p["where"] for p in check(bad, MATERIAL)] == ["risks[0]"]


def test_quote_not_in_cited_page_is_flagged():
    bad = report(body=[{"text": "公司加大了渠道投入。", "cites": [{"page": 9, "quote": "本期大幅增加渠道建设投入和经销商返利"}]}])
    assert [p["where"] for p in check(bad, MATERIAL)] == ["body[0]"]


def test_immaterial_requires_read_pages_but_unable_can_cover_an_unread_source():
    from support.scans import CapturedSources
    from a_share_research.sources import announcement_document

    raw = next(item['raw'] for item in CapturedSources().items if item['code'] == '600519')
    doc = announcement_document(raw, '600519').info()
    material = deepcopy(MATERIAL)
    material.extra.update(catalog={'D1': doc}, events=[{'source': 'D1', 'url': doc['url']}])
    entry = {'id': 'D1', 'url': doc['url']}
    assert check(report(sources=[entry | {'disposition': 'immaterial'}]), material) == [
        {'where': 'sources[0]', 'problem': 'immaterial 必须先读取公告 D1 的原文页'}]
    assert check(report(sources=[entry | {'disposition': 'unable'}]), material) == []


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


def test_reference_ids_in_text_are_flagged():
    bad = report(summary="需要谨慎：营业总收入1720.54亿元（出处：T.revenue）。")
    assert [p["where"] for p in check(bad, MATERIAL)] == ["summary"]


def test_snapshot_preserves_prompt_and_checks():
    snapshot = json.loads(json.dumps(MATERIAL.snapshot(), ensure_ascii=False))
    assert set(snapshot) == {"version", "data"}
    restored = load_material(snapshot)
    assert evidence_files(restored) == evidence_files(MATERIAL)
    assert restored.raw_pages == MATERIAL.raw_pages
    # Check unit conversion and wrapped quotes on both original and restored material.
    assert check(report(), restored) == check(report(), MATERIAL) == []
    with pytest.raises(ResearchError, match="版本"):
        load_material(snapshot | {"version": 99})


@pytest.mark.parametrize("include_supplements", [False, True])
def test_material_prompt_preserves_captured_base_disclosure_identity(include_supplements):
    # Source-metadata regression on production report 37, not a replay of failed report 43.
    records = json.loads((Path(__file__).parent / "data/continuation-records.json").read_text())["records"]
    body = next(r["report"]["body"] for r in records if r["report"]["id"] == 37)
    doc = Document(**body["document"])
    supplements = {key: {"document": value["document"], "pages": {}}
                   for key, value in body["sources"].items()}
    # These captures contain source identities, not the complete page texts. Do not invent pages.
    material = Material(doc.code, doc.name, doc, {}, {}, body["table"], body["market_date"],
                        {"sources": supplements} if include_supplements else {})
    before = material.snapshot()
    prompt = evidence_files(material)["disclosures/index.md"]
    identity = material.source_registry()["D0"]
    assert identity["document"] == body["document"] and identity["read_pages"] == []
    assert all(value in prompt for value in ("D0", doc.title, doc.announced, doc.code))
    assert doc.url not in prompt and doc.sha256 not in prompt
    assert doc.url and doc.sha256 and doc.announced
    if include_supplements:
        for key, value in supplements.items():
            assert material.source_registry()[key]["document"] == value["document"]
            assert key in prompt and value["document"]["title"] in prompt
    assert material.snapshot() == before
    restored = load_material(json.loads(json.dumps(before)))
    assert evidence_files(restored)["disclosures/index.md"] == prompt and restored.snapshot() == before and "sha256" not in before


def test_material_prompt_keeps_unknown_url_and_actual_read_pages():
    # Normal Moutai excerpt fixture has no captured URL; exposing metadata must not invent one.
    prompt = evidence_files(MATERIAL)
    identity = MATERIAL.source_registry()["D0"]
    assert identity["document"] == MATERIAL.doc.info()
    assert identity["document"]["url"] == ""
    assert identity["read_pages"] == sorted(MATERIAL.pages)
    for page, text in MATERIAL.pages.items():
        assert prompt[f"disclosures/D0/p{page:03}.txt"].splitlines() == [f"L{i}: {line}" for i, line in enumerate(text.splitlines(), 1)]
    assert check(report(), MATERIAL) == []


def test_checkpoint_thresholds_must_come_from_cited_figures():
    bad = report()
    bad["checkpoints"][0]["text"] = "下一期经营现金流若低于700.00亿元，说明现金转化未恢复。"
    assert [p["where"] for p in check(bad, MATERIAL)] == ["checkpoints[0]"]
    # Reports written before checkpoints existed fail the current contract on replay.
    legacy = report()
    del legacy["checkpoints"]
    assert [p["where"] for p in check(legacy, MATERIAL)] == ["checkpoints"]


def test_question_thresholds_and_report_ids_are_terms_not_claims():
    material = deepcopy(MATERIAL)
    material.extra.update(question="相对报告37，经营现金流是否仍高于600亿元？", question_source="request")
    ok = report(answer=[{"text": "相对报告37，经营现金流615.22亿元，仍高于600亿元。", "cites": [{"ref": "T.op_cash"}]}])
    assert check(ok, material) == []
    # Rendering the same threshold in a host template cannot relax source verification.
    generated = deepcopy(material)
    generated.extra["question_source"] = "prior"
    assert [p["where"] for p in check(ok, generated)] == ["answer[0]"]
    # Mutation: a figure the question does not set as a threshold still needs a source.
    bad = report(answer=[{"text": "相对报告37，经营现金流580.00亿元，低于600亿元。", "cites": [{"ref": "T.op_cash"}]}])
    assert [p["where"] for p in check(bad, material)] == ["answer[0]"]
    # Mutation: a report id is dropped only as an identifier; the same digits as a figure are still checked.
    bad = report(answer=[{"text": "经营现金流占营收约37%。", "cites": [{"ref": "T.op_cash"}]}])
    assert [p["where"] for p in check(bad, material)] == ["answer[0]"]


def test_discovery_thresholds_survive_wording_changes_and_snapshot_restore(monkeypatch):
    from a_share_research import research
    from a_share_research.report import DiscoveryScreenRun, DiscoveryTrigger, WindfallThresholds

    # Use a PE boundary above 12: smaller unitless integers are already exempt as calendar terms.
    trigger = DiscoveryTrigger(source="forecast", announced="2026-01-23", period="2025-12-31", yoy=1.0,
                               acceleration=1.0, dynamic_pe=8.3, windfall=WindfallThresholds(min_growth=.5, max_pe=15))
    request = DiscoveryScreenRun(trigger=trigger)
    mat = deepcopy(MATERIAL)
    mat.extra.update(research._request_question(request, None, False))
    assert "50%" in mat.extra["question"] and "15" in mat.extra["question"]
    monkeypatch.setattr(research, "render_prompt", lambda *a, **kw: "是否高于600亿元？")
    mat.extra.update(research._request_question(request, None, False))
    restored = load_material(json.loads(json.dumps(mat.snapshot(), ensure_ascii=False)))

    def problems(text):
        return check(report(answer=[{"text": text, "cites": [{"ref": "T.op_cash"}]}]), restored)

    assert not problems("扣非增速≥50% 且 PE <15。")
    for claim in ("高于600亿元。", "扣非增速≥51%。", "PE <16。", "扣非增速为50%。"):
        assert [p["where"] for p in problems(claim)] == ["answer[0]"], claim


def test_facts_supplied_in_the_question_still_need_sources():
    material = deepcopy(MATERIAL)
    material.extra.update(question="经营现金流由924.64亿元降至600.50亿元的原因是什么？", question_source="request")
    bad = report(answer=[{"text": "经营现金流降至600.50亿元。", "cites": [{"ref": "T.op_cash"}]}])
    assert [p["where"] for p in check(bad, material)] == ["answer[0]"]


@pytest.mark.parametrize("section", ["answer", "summary"])
@pytest.mark.parametrize("text", ["经营现金流600亿元。", "经营现金流600亿元，未高于600亿元。"])
def test_repeating_a_question_threshold_does_not_exempt_the_same_factual_amount(section, text):
    # Boundary mutation of the real Moutai amounts: 600 is not the recorded 615.22.
    material = deepcopy(MATERIAL)
    material.extra.update(question="相对报告37，经营现金流是否仍高于600亿元？", question_source="request")
    draft = report(answer=[{"text": "经营现金流615.22亿元。", "cites": [{"ref": "T.op_cash"}]}])
    draft[section] = (draft["verdict"] + "：" + text if section == "summary"
                      else [{"text": text, "cites": [{"ref": "T.op_cash"}]}])
    problems = check(draft, material)
    assert len(problems) == 1 and "数字 600 " in problems[0]["problem"]
    assert problems[0]["where"] == ("summary" if section == "summary" else "answer[0]")


@pytest.mark.parametrize("threshold", ["600万元", "600%", "-600亿元", "600.1亿元"])
def test_threshold_exemption_keeps_unit_sign_and_exact_value(threshold):
    material = deepcopy(MATERIAL)
    material.extra.update(question="经营现金流是否高于600亿元？", question_source="request")
    draft = report(answer=[{"text": f"经营现金流低于{threshold}。", "cites": [{"ref": "T.op_cash"}]}])
    assert [p["where"] for p in check(draft, material)] == ["answer[0]"]


@pytest.mark.parametrize("prefix", ["大于", "小于", "不大于", "不小于", "高于", "低于", "不高于", "不低于"])
def test_chinese_comparative_threshold_prefixes_are_exempt(prefix):
    material = deepcopy(MATERIAL)
    material.extra.update(question=f"相对报告37，经营现金流是否{prefix}150亿元？", question_source="request")
    draft = report(answer=[{"text": f"相对报告37，经营现金流615.22亿元，{prefix}150.00亿元。",
                            "cites": [{"ref": "T.op_cash"}]}])
    assert check(draft, material) == []


def test_unrecognized_threshold_units_are_not_silently_treated_as_unitless():
    material = deepcopy(MATERIAL)
    material.extra.update(question="经营现金流是否高于600美元？", question_source="request")
    draft = report(answer=[{"text": "经营现金流低于600港元。", "cites": [{"ref": "T.op_cash"}]}])
    assert [p["where"] for p in check(draft, material)] == ["answer[0]"]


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


def test_trailing_comparative_repeats_a_question_threshold():
    # Captured run 62: the question set "高于150亿元"; the checkpoint wrote "保持在150亿元以上".
    material = deepcopy(MATERIAL)
    material.extra.update(question="在手订单是否仍高于150亿元？", question_source="request")
    draft = report(answer=[{"text": "经营现金流615.22亿元，订单能否保持在150亿元以上仍待核查。",
                            "cites": [{"ref": "T.op_cash"}]}])
    assert check(draft, material) == []
    # Mutation: another value or unit with the same trailing word is still a claim.
    for text in ("订单保持在160亿元以上。", "订单保持在150万元以上。"):
        bad = report(answer=[{"text": text, "cites": [{"ref": "T.op_cash"}]}])
        assert [p["where"] for p in check(bad, material)] == ["answer[0]"], text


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


def _anchored_case(*, same_period_no_events=True, intent="continuation", prior_urls=()):
    from copy import deepcopy
    from a_share_research import forecasts, valuation
    from support.valuation import assumptions, material as val_material

    mat = val_material()
    mat.intent = intent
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
        "summary": f"需要谨慎：归母净利润{profit_val}亿元。",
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
    custom_mat.intent = "user_question"
    custom_probs = check(bad_hurdle, custom_mat)
    assert "基线报告未读过的原始出处" in custom_probs[0]["problem"] and "重新调用" not in custom_probs[0]["problem"]


def test_prior_valuation_drift_accepts_post_prior_or_custom_unread_evidence_and_legacy_snapshots():
    from copy import deepcopy
    from a_share_research.research_tools import calculate

    mat, draft = _anchored_case()
    # Drifted valuation (neutral exit_pe -20%) fails without post-prior evidence.
    draft["valuation"]["scenarios"]["中性"]["exit_pe"] = round(
        draft["valuation"]["scenarios"]["中性"]["exit_pe"] * 0.80, 4
    )
    assert [p["where"] for p in check(draft, mat)] == ["valuation.rationale"]

    # Post-prior disclosure quote (announced > researched) qualifies.
    with_new_doc = deepcopy(mat)
    with_new_doc.extra["sources"] = {
        "D1": {
            "document": {
                "code": mat.code, "name": mat.name, "title": "业绩预告",
                "period": "2026-12-31", "announced": "2026-12-01",
                "url": "https://example.com/post-prior.pdf",
            },
            "pages": {1: "预计2026年全年归母净利润同比增长20%以上。"},
        }
    }
    cited_doc = deepcopy(draft)
    cited_doc["valuation"]["rationale"].append({
        "text": "最新公告显示盈利增速下移，相应下调退出倍数。",
        "cites": [{"source": "D1", "page": 1, "quote": "预计2026年全年归母净利润同比增长20%以上。"}],
    })
    assert check(cited_doc, with_new_doc) == []

    # Same-day disclosures do not qualify for a continuation.
    same_day = deepcopy(with_new_doc)
    same_day.extra["sources"]["D1"]["document"]["announced"] = "2026-11-28"
    assert [p["where"] for p in check(cited_doc, same_day)] == ["valuation.rationale"]

    # X.forecast.* row (both direct and via C.n calculation BFS) qualifies.
    with_forecast = deepcopy(mat)
    with_forecast.table.append({
        "id": "X.forecast.603606.2026-12-31.2026-12-01.net_profit_min",
        "label": "业绩预告·归母净利润下限",
        "unit": "亿元",
        "values": {"2026-12-31": "15.0000"},
        "exact_values": {"2026-12-31": "15.0"},
    })
    calc = calculate(with_forecast.table, "预告增量", "difference",
                     {"ref": "X.forecast.603606.2026-12-31.2026-12-01.net_profit_min", "period": "2026-12-31"},
                     {"ref": "T.net_profit", "period": "2025-12-31"})
    with_forecast.table.append(calc)
    cited_calc = deepcopy(draft)
    cited_calc["valuation"]["rationale"].append({
        "text": "业绩预告测算显示盈利变化。",
        "cites": [{"ref": calc["id"], "period": "2026-12-31"}],
    })
    assert check(cited_calc, with_forecast) == []

    # X.forecast.* with announced <= researched does NOT qualify (both same-day and earlier).
    stale_forecast = deepcopy(mat)
    stale_forecast.table.append({
        "id": "X.forecast.603606.2026-12-31.2026-11-28.net_profit_min",
        "label": "业绩预告·归母净利润下限",
        "unit": "亿元",
        "values": {"2026-12-31": "15.0000"},
        "exact_values": {"2026-12-31": "15.0"},
        "source": {"announced": "2026-11-28"},
    })
    stale_calc = calculate(stale_forecast.table, "同日预告", "difference",
                           {"ref": "X.forecast.603606.2026-12-31.2026-11-28.net_profit_min", "period": "2026-12-31"},
                           {"ref": "T.net_profit", "period": "2025-12-31"})
    stale_forecast.table.append(stale_calc)
    cited_stale_calc = deepcopy(draft)
    cited_stale_calc["valuation"]["rationale"].append({
        "text": "同日已披露预告不应算作新证据。",
        "cites": [{"ref": stale_calc["id"], "period": "2026-12-31"}],
    })
    assert [p["where"] for p in check(cited_stale_calc, stale_forecast)] == ["valuation.rationale"]

    # A custom question can use an unread source to justify revaluation.
    custom_mat, _ = _anchored_case(intent="user_question", prior_urls=[
        "https://example.com/old.pdf",
        mat.doc.url,
    ])
    custom_mat.extra["sources"] = deepcopy(same_day.extra["sources"])
    assert check(cited_doc, custom_mat) == []
    custom_mat.extra["prior_source_urls"] = ["https://example.com/post-prior.pdf", mat.doc.url]
    assert [p["where"] for p in check(cited_doc, custom_mat)] == ["valuation.rationale"]
    # Citing only the prior main document D0 is insufficient even for a custom question.
    custom_mat.pages = {1: "主报告原始经营描述保持不变。"}
    cited_d0 = deepcopy(draft)
    cited_d0["valuation"]["rationale"].append({
        "text": "沿用主报告已有表述调整倍数。",
        "cites": [{"source": "D0", "page": 1, "quote": "主报告原始经营描述保持不变。"}],
    })
    assert [p["where"] for p in check(cited_d0, custom_mat)] == ["valuation.rationale"]

    # Switching from priced valuation_anchor to not_priced without new evidence is rejected; post-prior cite passes.
    not_priced = deepcopy(draft)
    not_priced["valuation"] = {"not_priced": {"text": "盈利波动过大，暂不定价。", "cites": [{"ref": "T.net_profit"}]},
                               "next_evidence": "待年报确认"}
    assert [p["where"] for p in check(not_priced, mat)] == ["valuation.not_priced"]

    not_priced_post = deepcopy(not_priced)
    not_priced_post["valuation"]["not_priced"]["cites"] = [
        {"source": "D1", "page": 1, "quote": "预计2026年全年归母净利润同比增长20%以上。"}
    ]
    assert check(not_priced_post, with_new_doc) == []

    # When same_period_no_events is False, years differ, or anchor is absent (legacy): no gate.
    non_gate = deepcopy(mat)
    non_gate.extra["prior"]["valuation_anchor"]["same_period_no_events"] = False
    assert check(draft, non_gate) == []

    diff_years = deepcopy(mat)
    diff_years.extra["prior"]["valuation_anchor"]["years"] = [2025, 2026, 2027]
    assert check(draft, diff_years) == []

    legacy = deepcopy(mat)
    del legacy.extra["prior"]["valuation_anchor"]
    assert check(draft, legacy) == []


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


def test_sign_follows_candidate_across_currency_units_and_written_directions():
    from copy import deepcopy

    mat = deepcopy(MATERIAL)
    # Values mirror real samples: 600309-style Q1 loss -0.24亿元 (tests/data/since-prior-600309.json),
    # 603606 H1 operating cash outflow -1.57亿元 (tests/data/continuation-records.json).
    mat.table.append({"id": "T.np_q1", "label": "归母净利润", "unit": "亿元",
                      "values": {"2026-03-31": "-0.24"}, "exact_values": {"2026-03-31": "-0.24"}})
    mat.table.append({"id": "T.ocf_h1", "label": "经营现金流净额", "unit": "亿元",
                      "values": {"2026-06-30": "-1.57"}, "exact_values": {"2026-06-30": "-1.57"}})
    mat.pages[12] = "前三季度医美板块营业收入同比下降42.20%。"
    mat.raw_pages[12] = mat.pages[12]
    decline_quote = {"source": "D0", "page": 12, "quote": mat.pages[12]}
    np_q1 = [{"ref": "T.np_q1", "period": "2026-03-31"}]
    ocf_h1 = [{"ref": "T.ocf_h1", "period": "2026-06-30"}]

    for text, cites in (
        ("前三季度医美板块营业收入同比增长率为-42.20%。", [decline_quote]),
        ("前三季度医美板块营业收入同比下降42.20%。", [decline_quote]),
        ("上半年录得1.57亿元的经营现金净流出。", ocf_h1),
        ("上半年经营现金净流出1.57亿元。", ocf_h1),
        ("一季度归母净利润为-24,000,000元。", np_q1),
    ):
        assert check(report(body=[{"text": text, "cites": cites}]), deepcopy(mat)) == [], text

    for bad_text, cites in (
        # Synthetic forged variant: -0.24亿元 loss restated in 元 as a profit (explicit and implicit sign).
        ("一季度归母净利润为+24,000,000元。", np_q1),
        ("一季度归母净利润为24,000,000元。", np_q1),
        # Synthetic forged variant: the outflow restated as an inflow.
        ("上半年经营现金净流入1.57亿元。", ocf_h1),
    ):
        problems = check(report(body=[{"text": bad_text, "cites": cites}]), deepcopy(mat))
        assert [p["where"] for p in problems] == ["body[0]"], (bad_text, problems)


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
