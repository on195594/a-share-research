"""New calculations and task boundaries using captured Moutai data and disclosed excerpts."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

import pandas as pd
import pytest
from jinja2 import Environment, FileSystemLoader

from support.continuation import insert_captured_report
from a_share_research import db, industry, service
from a_share_research.material import Material, financial_table
from a_share_research.checking import check
from a_share_research.research import _research_context, _verified_facts
from a_share_research.research_tools import calculate
from a_share_research.sources import Document
from support.reports import MATERIAL, load_material, report
from support.financials import FINANCIAL_DATA as DATA


def test_malformed_industry_inputs_stay_actionable_errors():
    captured = json.loads((Path(__file__).parent / "data/industry-20261104.json").read_text())
    rows = industry.industry_rows(captured)
    industry.validate_rows(rows, rows)
    # Minimal malformed variants of the real rows.
    anchor = next(r for r in rows if "dataset" in r["source"])
    source = anchor["source"]
    without = lambda key: {k: v for k, v in source.items() if k != key}
    broken = [without("dataset"), without("dataset_ref"),
              *(source | {"dataset": value} for value in (None, [], "x", {}, captured | {"daily": []}))]
    for variant in broken:
        bad = [r | {"source": variant} if r is anchor else r for r in rows]
        with pytest.raises(ValueError, match="行业"):
            industry.validate_rows(bad, bad)
    for bad in ([{k: v for k, v in anchor.items() if k != "id"}], [anchor | {"source": None}]):
        with pytest.raises(ValueError, match="行业"):
            industry.validate_rows(bad, rows)


def test_same_period_growth_and_calculation_inputs_are_preserved():
    table = financial_table({k: pd.DataFrame(v) for k, v in DATA["financials"].items()}, DATA["market"])
    left, right = {"ref": "T.op_cash", "period": "2025-12-31"}, {"ref": "T.op_cash", "period": "2024-12-31"}
    row = calculate(table, "经营现金流同比", "growth_pct", left, right)
    values = next(r["exact_values"] for r in table if r["id"] == "T.op_cash")
    expected = ((Decimal(values[left["period"]]) / Decimal(values[right["period"]]) - 1) * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    assert row["values"] == {"result": str(expected)}
    assert row["calculation"]["inputs"][1]["value"] == values["2024-12-31"]
    assert row["label"] == "相对变动率" and row["calculation"]["requested_label"] == "经营现金流同比"
    with pytest.raises(ValueError, match=r"left\.period=2026-06-30，right\.period=2024-12-31.*上年同月日.*2025-06-30.*change_pct"):
        calculate(table, "不可比", "growth_pct", left | {"period": "2026-06-30"}, right)
    # Cross-period / sequential relative change and chained C.n references without explicit period.
    seq = calculate(table, "半年较上年全年相对变动", "change_pct", left | {"period": "2026-06-30"}, right)
    assert seq["unit"] == "%" and seq["calculation"]["operation"] == "change_pct"
    chained = calculate(table + [row], "同比增速占ROE比", "ratio", {"ref": row["id"]}, {"ref": "T.roe", "period": "2025-12-31"})
    assert chained["calculation"]["inputs"][0]["period"] == "result"
    with pytest.raises(ValueError, match="单位"):
        calculate(table, "不同单位", "ratio", left, {"ref": "T.roe", "period": "2025-12-31"})
    with pytest.raises(ValueError, match="可用期间：.*2024-12-31"):
        calculate(table, "缺失", "ratio", left, right | {"period": "1900-06-30"})
    with pytest.raises(ValueError, match=r"T\.op_cash.*须指定 period.*可用期间：.*2024-12-31"):
        calculate(table, "缺失基期", "growth_pct", left, {"ref": "T.op_cash"})
    with pytest.raises(ValueError, match="表中没有 T.nope"):
        calculate(table, "缺失", "ratio", left, {"ref": "T.nope", "period": "2025-12-31"})

    # Direct calculations on verified PDF disclosure figures (exact quote token + unit conversion).
    pdf_2025 = {"source": "D0", "page": 9, "quote": "销售费用 7,253,499,600.68 5,639,300,059.49 28.62",
                "value": "7,253,499,600.68", "unit": "元", "period": "2025-12-31", "label": "销售费用"}
    pdf_2024 = pdf_2025 | {"value": "5,639,300,059.49", "period": "2024-12-31"}
    # The shared excerpt starts at the row itself: with page 8 unread its unit is unknown.
    with pytest.raises(ValueError, match=r"第9页引文上方未见单位声明，第8页尚未读取.*read_disclosure"):
        calculate(MATERIAL.table, "表头未读", "ratio_pct",
                  pdf_2025, {"ref": "T.revenue", "period": "2025-12-31"}, material=MATERIAL)
    # The same captured page 9 with the table header lines the excerpt left out.
    headed = deepcopy(MATERIAL)
    headed.pages[9] = ("1、 利润表及现金流量表相关科目变动分析表\n单位：元 币种：人民币\n"
                       "科目 本期数 上年同期数 变动比例（%）\n" + headed.pages[9])
    share = calculate(headed.table, "销售费用占营收比", "ratio_pct",
                      pdf_2025, {"ref": "T.revenue", "period": "2025-12-31"}, material=headed)
    assert share["values"] == {"result": "4.22"}
    assert share["calculation"]["normalized_inputs"] == [
        {"value": "72.5349960068", "unit": "亿元"}, {"value": "1720.54", "unit": "亿元"}]
    assert share["calculation"]["inputs"][0]["value"] == "7253499600.68"
    assert share["calculation"]["inputs"][0]["unit"] == "元"
    env = Environment(loader=FileSystemLoader(Path(__file__).parents[1] / "a_share_research/templates"),
                      autoescape=True)
    render = env.from_string('{% from "_macros.html" import cites %}{{ cites(item, rows) }}')
    def show_calculation(row):
        return render.render(item={"cites": [{"ref": row["id"]}]},
                             rows={r["id"]: r for r in MATERIAL.table + [row]})
    html = show_calculation(share)
    assert "72.5349960068 / 1720.54 * 100" in html
    assert "7253499600.68 / 1720.54" not in html
    assert "7253499600.68 元" in html  # Preserve exact original source input.
    # Historical rows lack normalized inputs: never invent or show a wrong numeric equation.
    share["calculation"].pop("normalized_inputs")
    html = show_calculation(share)
    assert "故不展示代入算式" in html
    assert "7253499600.68 / 1720.54" not in html
    yoy = calculate(headed.table, "销售费用同比", "growth_pct", pdf_2025, pdf_2024, material=headed)
    assert yoy["values"] == {"result": "28.62"}
    yoy["calculation"].pop("normalized_inputs")
    assert "(7253499600.68 / 5639300059.49 - 1) * 100" in show_calculation(yoy)
    with pytest.raises(ValueError, match="原数"):
        calculate(headed.table, "缩放或符号不符", "ratio_pct",
                  pdf_2025 | {"value": "72.53"}, {"ref": "T.revenue", "period": "2025-12-31"}, material=headed)
    with pytest.raises(ValueError, match="声明单位为 元"):
        calculate(headed.table, "伪造单位", "ratio_pct",
                  pdf_2025 | {"unit": "亿元"}, {"ref": "T.revenue", "period": "2025-12-31"}, material=headed)
    with pytest.raises(ValueError, match="同一指标"):
        calculate(headed.table, "不同科目同比", "growth_pct",
                  pdf_2025, pdf_2024 | {"label": "管理费用"}, material=headed)


def test_huadong_calculations_keep_source_precision_and_legacy_material_limits():
    captured = json.loads((Path(__file__).parent / "data/calculation-precision.json").read_text())["000963"]
    table = financial_table({k: pd.DataFrame(v) for k, v in captured["financials"].items()}, {})
    current = {"ref": "T.op_cash", "period": "2026-09-30"}
    half = {"ref": "T.op_cash", "period": "2026-06-30"}
    profit = {"ref": "T.net_profit", "period": "2026-09-30"}
    cash = next(row for row in table if row["id"] == "T.op_cash")
    assert cash["values"]["2026-09-30"] == "18.61"
    quarter = calculate(table, "单季经营现金流", "difference", current, half)
    assert quarter["values"]["result"] == "-6.39"
    assert Decimal(quarter["exact_values"]["result"]) * Decimal("1e8") == Decimal("-638637273.00")
    assert quarter["calculation"]["inputs"][0]["value"] == "18.6078225763"
    assert calculate(table, "现金与利润比", "ratio_pct", current, profit)["values"]["result"] == "67.13"
    # Reusing the computed quarter must not reintroduce its rounded display value.
    combined = calculate(table + [quarter], "累计经营现金流", "sum",
                         {"ref": quarter["id"], "period": "result"}, half)
    assert Decimal(combined["exact_values"]["result"]) == Decimal("18.6078225763")
    historical = calculate(captured["saved_table"], "单季经营现金流", "difference", current, half)
    assert historical["values"]["result"] == "-6.38"
    assert "精度受该表值限制" in historical["calculation"]["precision"]
    assert historical["calculation"]["inputs"][0]["value_field"] == "values"


def test_real_pdf_ratio_does_not_promote_the_requested_metric_name():
    captured = json.loads((Path(__file__).parent / "data/calculation-precision.json").read_text())["603606"]
    doc = Document(**captured["document"])
    material = Material(doc.code, doc.name, doc, {}, {}, [], "2026-10-29",
                        {"sources": {"D1": {k: captured[k] for k in ("document", "pages", "raw_pages")}}})
    row = calculate(material.table, **captured["request"], material=material)
    assert row["values"]["result"] == "11.13"
    assert row["label"] == "比值（百分比）"
    assert row["calculation"]["requested_label"] == "三季度营业利润率"
    material.table.append(row)
    assert load_material(json.loads(json.dumps(material.snapshot()))).table == material.table
    env = Environment(loader=FileSystemLoader(Path(__file__).parents[1] / "a_share_research/templates"), autoescape=True)
    template = env.from_string('{% from "_macros.html" import cites %}{{ cites(item, rows) }}')
    html = template.render(item={"cites": [{"ref": row["id"]}]}, rows={row["id"]: row})
    assert "比值（百分比）" in html and "三季度营业利润率" not in html
    assert "归母净利润" in html and "营业收入" in html


def test_multisource_and_calculation_snapshot_keeps_real_evidence():
    material = deepcopy(MATERIAL)
    material.extra = {"sources": {"D1": {"document": {"title": MATERIAL.doc.title}, "pages": MATERIAL.pages,
                                       "raw_pages": MATERIAL.raw_pages}}}
    calc = calculate(material.table, "经营现金流差额", "difference",
                     {"ref": "T.op_cash", "period": "2025-12-31"}, {"ref": "T.op_cash", "period": "2024-12-31"})
    material.table.append(calc)
    serialized = json.loads(json.dumps(material.snapshot()))
    restored = load_material(serialized)
    assert json.loads(json.dumps(restored.snapshot())) == serialized and "sha256" not in serialized
    result = report()
    result["business"][0]["cites"][0]["source"] = "D1"
    result["financial"] = [{"text": "经营现金流减少309.42亿元。", "cites": [{"ref": calc["id"], "period": "result"}]}]
    assert check(result, restored) == []
    # Optional answers are exported to API consumers even without an explicit question.
    result["answer"] = [{"text": "经营现金流减少309.42亿元。", "cites": []}]
    assert any(p["where"] == "answer[0]" for p in check(result, restored))
    result.pop("answer")
    result["business"][0]["cites"][0]["source"] = "D99"
    assert any(p["where"] == "business[0]" for p in check(result, restored))


def test_idempotency_and_feedback_reference_real_report(tmp_path):
    path = tmp_path / "app.db"
    conn = db.migrate_database(path)
    # Concurrent web requests use separate connections to the same database.
    with closing(db.open(path)) as peer, ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(lambda writer: service.submit(writer, MATERIAL.code, "same", question="现金流为何减少？"),
                            (conn, peer)))
    assert ids[0] == ids[1]
    with pytest.raises(service.RequestError, match="不同内容"):
        service.submit(conn, MATERIAL.code, "same", question="营业收入为何减少？")
    run_id = ids[0]
    peer_rows = [
        {"id": "M.close", "label": "收盘价", "unit": "元", "values": {"2026-10-22": "1318.49"},
         "source": {"provider": "TuShare", "code": "600519.SH", "retrieved_at": "2026-10-23T15:15:32+08:00"}},
        {"id": "P000858.T.revenue", "label": "五粮液·营业总收入", "unit": "亿元", "values": {"2026-06-30": "284.17"},
         "source": {"provider": "TuShare", "code": "000858", "retrieved_at": "2026-10-23T15:15:49+08:00"}},
    ]
    gaps = ["尚未完成剔除财务公司影响后的酒业经营现金流与利润勾稽，不能给出调整后现金转化率。"]
    body = report() | {"table": MATERIAL.table + peer_rows, "gaps": gaps}
    insert_captured_report(conn, run_id, MATERIAL.code, MATERIAL.name, MATERIAL.doc.period, True, body["verdict"], body)
    report_id = conn.execute("SELECT id FROM reports").fetchone()[0]
    with pytest.raises(service.RequestError, match="尚未就绪"):
        service.report_view(conn, report_id)
    with pytest.raises(service.RequestError, match="尚未就绪"):
        service.submit(conn, "", "unready-parent", parent_report_id=report_id,
                       feedback={"location": "risks[0]", "text": "核查现金流"})
    db.update_run(conn, run_id, status="done", material=json.dumps(MATERIAL.snapshot()))
    before = conn.total_changes
    view = service.report_view(conn, report_id)
    assert view["passed"]
    assert view["coverage"]["periods"] == ["2024-12-31", "2025-12-31"]
    assert view["coverage"]["missing"] == gaps
    assert view["evidence"]["table"] == body["table"]
    assert conn.total_changes == before
    with pytest.raises(service.RequestError, match="有效段落"):
        service.submit(conn, MATERIAL.code, "bad-location", parent_report_id=report_id,
                       feedback={"location": "financial[50]", "text": "核查现金流口径"})
    with pytest.raises(service.RequestError, match="公司不一致"):
        service.submit(conn, "600900", "wrong-company", parent_report_id=report_id)
    feedback_id = service.submit(conn, "", "feedback", parent_report_id=report_id,
                                 feedback={"location": "risks[0]", "text": "现金流是否受到财务公司成员存款影响？"})
    assert feedback_id != run_id
    conn.close()


def test_failed_report_feedback_uses_the_visible_fact_positions(tmp_path):
    captured = json.loads((Path(__file__).parent / "data/603606-review.json").read_text())
    facts = _verified_facts(captured["report"], captured["problems"], reviewed=True)
    conn = db.migrate_database(tmp_path / "app.db")
    run_id = db.create_run(conn, "603606.SH", status="failed")
    insert_captured_report(conn, run_id, "603606.SH", "东方电缆", "2026-06-30", False, None,
                   {"facts": facts, "facts_reviewed": True, "problems": captured["problems"]})
    report_id = conn.execute("SELECT id FROM reports").fetchone()[0]
    assert service.report_view(conn, report_id)["report"]["facts_reviewed"] is True
    service.submit(conn, "603606", "failed-feedback", parent_report_id=report_id,
                   feedback={"location": "risks[1]", "text": "负债率上升能否全部解释为银行借款增加？"})
    context = _research_context(conn, "603606.SH", report_id)
    assert context[0]["basis"] == "facts"
    assert context[0]["claims_to_recheck"]["risks"][1] == facts["risks"][1]
    assert context[0]["claims_to_recheck"]["risks"] == captured["report"]["risks"][:2]
    conn.close()


def test_failed_review_does_not_endorse_unreviewed_claims():
    captured = json.loads((Path(__file__).parent / "data/603606-review.json").read_text())
    issues = captured["problems"]
    # A completed semantic review preserves the two unflagged captured claims.
    assert _verified_facts(captured["report"], issues, reviewed=True)["risks"] == captured["report"]["risks"][:2]
    # Mechanical failure skips review, and a repaired report cannot inherit prior endorsement.
    assert _verified_facts(captured["report"], issues) == {}
    # Review-wide failure cannot endorse any claims even when reviewed=True.
    assert _verified_facts(captured["report"], [{"where": "review", "problem": "复核输出无法解析"}], reviewed=True) == {}


def test_failed_report_api_preserves_review_status_without_inference(tmp_path):
    captured = json.loads((Path(__file__).parent / "data/603606-review.json").read_text())
    conn = db.migrate_database(tmp_path / "app.db")
    for reviewed in (None, False, True):
        run_id = db.create_run(conn, "603606.SH", status="failed")
        body = {"facts": captured["report"], "problems": captured["problems"]}
        if reviewed is not None:
            body["facts_reviewed"] = reviewed
        insert_captured_report(conn, run_id, "603606.SH", "东方电缆", "2026-06-30", False, None, body)
        report_id = conn.execute("SELECT max(id) FROM reports").fetchone()[0]
        assert service.report_view(conn, report_id)["report"]["facts_reviewed"] is reviewed
    conn.close()


@pytest.mark.parametrize("where", [
    "report", "global", "unknown", "summary", "missing", "risks[3]", "business[0]",
    "risks[2] / global", "risks[2] / summary", "risks[2] / risks[3]", "risks[-1]", "risks[2] trailing text",
])
def test_unlocatable_review_findings_preserve_no_claims(where):
    # Structural boundary cases, not captured model findings or synthetic financial evidence.
    captured = json.loads((Path(__file__).parent / "data/603606-review.json").read_text())
    issue = captured["problems"][0] | {"where": where}
    assert _verified_facts(captured["report"], [issue], reviewed=True) == {}


def test_review_targets_are_canonical_and_empty_facts_are_not_endorsed():
    captured = json.loads((Path(__file__).parent / "data/603606-review.json").read_text())
    # Structural variations of the captured location, using its unchanged real claims.
    issue = captured["problems"][0] | {"where": "risks[02] / missing"}
    assert _verified_facts(captured["report"], [issue], reviewed=True)["risks"] == captured["report"]["risks"][:2]
    issue = issue | {"where": "risks"}
    facts = _verified_facts(captured["report"], [issue], reviewed=True)
    assert facts == {}
    # Render the actual failure-notice fragment without inventing report metadata.
    template = (Path(__file__).parents[1] / "a_share_research/templates/report.html").read_text()
    notice = template[template.index("{% if report.passed %}"):template.index('{% if body.question %}<p class="small">研究问题')]
    html = Environment(autoescape=True).from_string(notice).render(
        report={"passed": False}, body={"facts": facts, "facts_reviewed": True})
    assert "也未保留可单独展示的事实条目" in html
    assert "仅保留本次" not in html


def test_evidence_session_flush_batches_real_calculations_and_errors(tmp_path):
    from contextlib import closing
    from a_share_research.research_tools import EvidenceSession
    from a_share_research.evidence import EvidenceError

    def read_saved(conn, run_id):
        return load_material(json.loads(conn.execute("SELECT material FROM runs WHERE id=?", (run_id,)).fetchone()[0]))

    reject = ("CREATE TEMP TRIGGER reject_material BEFORE UPDATE OF material ON runs "
              "BEGIN SELECT RAISE(ABORT, 'disk full'); END")
    material = deepcopy(MATERIAL)
    with closing(db.migrate_database(tmp_path / 'app.db')) as conn:
        run_id = db.create_run(conn, material.code)
        db.save_material(conn, run_id, material.snapshot())
        session = EvidenceSession(conn, run_id, material)
        conn.execute(reject)
        args = {'label': '经营现金流差额', 'operation': 'difference',
                'left': {'ref': 'T.op_cash', 'period': '2025-12-31'},
                'right': {'ref': 'T.op_cash', 'period': '2024-12-31'}}
        session.call('calculate', args, 'author')
        session.call('calculate', args, 'author')  # Toolkit cache still reuses C.1.
        bad = args | {'left': {'ref': 'T.missing'}}
        assert session.call('calculate', bad, 'author')[1]
        trace_count = len(session.traces)
        assert session.call('calculate', bad, 'author')[1]
        assert len(session.traces) == trace_count  # Identical failure is served from cache without adding a trace.
        # Tool calls alone never write; the rejecting trigger would have raised.
        saved = read_saved(conn, run_id)
        assert not saved.extra.get('tools')
        assert len(material.table) == len(MATERIAL.table) + 1
        # A failed write keeps the evidence pending for the next boundary.
        with pytest.raises(sqlite3.IntegrityError, match='disk full'):
            session.flush()
        conn.execute("DROP TRIGGER reject_material")
        session.flush()
        saved = read_saved(conn, run_id)
        assert saved.extra['tools'] == session.traces
        conn.execute(reject)
        session.flush()  # A clean session has nothing to write.
        conn.execute("DROP TRIGGER reject_material")

        # A deliberately misbound real document must retain the failed trace.
        material.extra['catalog']['D0']['period'] = '2024-12-31'
        with pytest.raises(EvidenceError):
            session.call('read_disclosure', {'source': 'D0', 'page': 9}, 'author')
        session.flush()
        saved = read_saved(conn, run_id)
        assert saved.extra['tools'][-1]['error']


def test_research_context_cache_preserves_prompts_and_refreshes_after_tools(tmp_path):
    from contextlib import closing
    from a_share_research import research_mcp
    from a_share_research.drafts import program_valuation
    from a_share_research.reviewing import ReviewLedger

    material = deepcopy(MATERIAL)
    with closing(db.migrate_database(tmp_path / 'app.db')) as conn:
        run_id = db.create_run(conn, material.code)
        session = research_mcp.ResearchSession(conn, run_id, material, ReviewLedger())
        initial = session._context()
        limits = session.active_profile.profile.limits
        prompt_fields = ('system_prompt', 'prompt')
        assert {k: initial[k] for k in prompt_fields} == research_mcp.author_prompt(
            material, material_block=material.prompt_block(),
            model_calls=limits.model_calls, run_seconds=limits.run_seconds)
        session._call('calculate', {'label': '经营现金流差额', 'operation': 'difference',
                                   'left': {'ref': 'T.op_cash', 'period': '2025-12-31'},
                                   'right': {'ref': 'T.op_cash', 'period': '2024-12-31'}})
        assert session._context()['material_block'] == material.prompt_block() != initial['material_block']
        material.extra['methods_used'] = [{'card': 'earnings-quality-and-cash-conversion', 'title': '盈利质量'}]
        assert 'methods_used' not in material.prompt_block(include_methods=False)
        draft = report()
        receipt = session._call('submit_draft', {'draft': draft}).structured_content
        request = session.ledger.request(draft)
        assert receipt == {'status': 'review', **research_mcp.review_prompt(
            material, draft, request, material_block=material.prompt_block(include_methods=False),
            valuation=program_valuation(draft, material))}
        # Submitting moved to a new stage, which persisted the tool evidence.
        saved_snap = json.loads(conn.execute("SELECT material FROM runs WHERE id=?", (run_id,)).fetchone()[0])
        saved = load_material(saved_snap)
        assert "sha256" not in saved_snap and saved.snapshot() == material.snapshot()
        assert saved.extra['tools'] == session.evidence.traces


def test_calculate_multi_operand_sum_and_rendering():
    table = financial_table({k: pd.DataFrame(v) for k, v in DATA["financials"].items()}, DATA["market"])
    terms = [
        {"ref": "T.revenue", "period": "2024-12-31"},
        {"ref": "T.net_profit", "period": "2024-12-31"},
        {"ref": "T.op_cash", "period": "2024-12-31"},
        {"assumption": "示例补贴（万元）", "value": 50000, "unit": "万元"},
    ]
    total = calculate(table, "四项合计", "sum", terms[0], terms[1], more=terms[2:])
    vals = {rid: Decimal(next(r["exact_values"]["2024-12-31"] for r in table if r["id"] == rid))
            for rid in ("T.revenue", "T.net_profit", "T.op_cash")}
    expected = (vals["T.revenue"] + vals["T.net_profit"] + vals["T.op_cash"] + Decimal("5.0")).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP)
    assert total["unit"] == "亿元" and total["values"] == {"result": str(expected)}
    assert total["calculation"]["formula"] == "sum(inputs)"
    assert len(total["calculation"]["normalized_inputs"]) == 4
    assert total["calculation"]["assumptions"] == [{"assumption": "示例补贴（万元）", "value": "50000", "unit": "万元"}]

    env = Environment(loader=FileSystemLoader(Path(__file__).parents[1] / "a_share_research/templates"), autoescape=True)
    html = env.from_string('{% from "_macros.html" import cites %}{{ cites(item, rows) }}').render(
        item={"cites": [{"ref": total["id"]}]}, rows={r["id"]: r for r in table + [total]})
    assert " + ".join(x["value"] for x in total["calculation"]["normalized_inputs"]) in html

    with pytest.raises(ValueError, match="more 仅用于 sum"):
        calculate(table, "误用差额", "difference", terms[0], terms[1], more=[terms[2]])
    with pytest.raises(ValueError, match="1–10 项"):
        calculate(table, "空数组", "sum", terms[0], terms[1], more=[])
    with pytest.raises(ValueError, match="1–10 项"):
        calculate(table, "超长数组", "sum", terms[0], terms[1], more=[terms[2]] * 11)
    with pytest.raises(ValueError, match="不能直接加总"):
        calculate(table, "混用百分比", "sum", terms[0], terms[1], more=[{"ref": "T.roe", "period": "2024-12-31"}])


@pytest.mark.parametrize(("name", "args"), [
    ("macro", {"series": "gdp"}),
    ("macro", {"series": "pmi", "count": 0}),
    ("macro", {"series": "pmi", "count": 25}),
    ("macro", {"series": "pmi", "count": 2.0}),
    ("announcements", {"code": "600900", "days": 551}),
    ("announcements", {"code": "600900", "days": True}),
    ("announcements", {"code": "600900", "query": "长" * 41}),
])
def test_condition_and_announcement_bounds_are_enforced_by_tool_schema(name, args):
    """conditions.macro and sources.announcements trust the validated tool arguments."""
    from a_share_research.research_tools import TOOL_VALIDATORS

    assert not TOOL_VALIDATORS[name].is_valid(args)


def test_evidence_tool_schemas_are_strict_non_nullable_and_ref_free():
    from jsonschema import Draft202012Validator
    from a_share_research.research_tools import TOOL_VALIDATORS, TOOLS

    assert len(TOOLS) == 12
    for tool in TOOLS:
        schema = tool["parameters"]
        Draft202012Validator.check_schema(schema)
        dumped = json.dumps(schema, ensure_ascii=False)
        assert '"null"' not in dumped
        assert '"$ref"' not in dumped
        assert schema["additionalProperties"] is False
    calc_validator = TOOL_VALIDATORS["calculate"]
    assert calc_validator.is_valid({
        "label": "合计", "operation": "sum",
        "left": {"assumption": "税率", "value": 0.25, "unit": "倍"},
        "right": {"assumption": "基数", "value": "100", "unit": "亿元"},
    })
    assert not calc_validator.is_valid({
        "label": "布尔误传", "operation": "sum",
        "left": {"assumption": "税率", "value": True, "unit": "倍"},
        "right": {"ref": "T.revenue", "period": "2024-12-31"},
    })
    assert not calc_validator.is_valid({
        "label": "多余字段", "operation": "sum",
        "left": {"ref": "T.revenue", "unknown": 1},
        "right": {"ref": "T.net_profit"},
    })
