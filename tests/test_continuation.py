"""Same-company continuation and report pages on real runs and reports.

Records come from the production database and the isolated K2 validation copies (see the data file).
"""

import json
import sys
from contextlib import closing
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from markupsafe import escape

from a_share_research import db, reading
from a_share_research.research import _prior_report, _research_context
from a_share_research.reading import since_prior
from support import memos
from support.continuation import read_body, BODY, RECORDS, load
from support.templates import render

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(('question', 'intent'), [('', 'continuation'), ('现金流改善了吗？', 'user_question')])
def test_cli_question_sets_run_intent(monkeypatch, question, intent):
    from a_share_research import research

    monkeypatch.setattr(sys, 'argv', ['research', '603606', '--question', question])
    monkeypatch.setattr(research, 'execute', lambda conn, run_id: None)
    monkeypatch.setattr(research.eval_report, 'report_runs', lambda ids: None)
    research.main()
    with closing(db.open()) as conn:
        row = conn.execute('SELECT intent,request FROM runs').fetchone()
        assert row['intent'] == intent
        assert json.loads(row['request']) == ({'question': question} if question else {})


def test_prior_report_skips_real_feedback_and_replays_and_carries_only_the_agenda(conn):
    # 茅台: report 12 is a correction and 143 a replay, so 11 (a follow-up) is the latest judgment.
    prior = _prior_report(conn, "600519.SH", 999)
    assert prior is not None and prior["report_id"] == 11
    assert prior["announcement_searches"] == []  # No recorded cutoff on this older report.
    assert prior["risks"] == [item["text"] for item in BODY[11]["risks"]]
    assert "verdict" not in prior and "summary" not in prior
    # 东方电缆: the continuation 39 is the latest; from 39's own run only 37 is earlier.
    assert (_prior_report(conn, "603606.SH", 999) or {}).get("report_id") == 39
    assert (_prior_report(conn, "603606.SH", 56) or {}).get("report_id") == 37
    assert _prior_report(conn, "603606.SH", 53) is None


def test_followups_on_a_report_see_its_checkpoints_with_citations(conn):
    claims = _research_context(conn, "603606.SH", 39)[0]["claims_to_recheck"]
    assert claims["checkpoints"] == BODY[39]["checkpoints"] and all(c["cites"] for c in claims["checkpoints"])


def test_continuation_window_preserves_scoped_search_dates_for_the_subject(conn):
    searches = BODY[39]["announcement_searches"]
    # Marked variant: the keyword search was truncated and a peer had a later cutoff.
    scoped = [searches[0], searches[1] | {"truncated": True}]
    peer = searches[0] | {"code": "600519", "until": "2026-10-29"}
    body = BODY[39] | {"announcement_searches": [*scoped, peer]}
    conn.execute("UPDATE reports SET body=? WHERE id=39", (json.dumps(body),))
    for baseline in (_prior_report(conn, "603606", 999), _research_context(conn, "603606", 39)[0]):
        assert baseline["period"] == "2026-06-30"
        assert [(s["query"], s["until"], s["truncated"]) for s in baseline["announcement_searches"]] == [
            ("", "2026-10-27", False), ("中标", "2026-10-27", True)]


def test_home_lists_own_research_and_counts_batch_only_companies(conn):
    latest = reading.latest_reports(conn)
    companies = [r for r in latest if r['own']]
    batch_only = sum(1 for r in latest if not r['own'])
    assert [(c["code"], c["id"]) for c in companies] == [("603606.SH", 39), ("600519.SH", 11)]
    assert batch_only == 1  # 格力: a batch report plus a replay, never researched on its own


def test_report_pages_render_for_reports_before_and_after_checkpoints(conn):
    for report_id in (37, 39):
        record = next(r["report"] for r in RECORDS if r["report"]["id"] == report_id)
        body = record["body"]
        html = render("report.html", report=record, body=body, run=reading.report_run(conn, record["run_id"]), feedback=None, feedback_label="", replay_of=None,
                      rows={r["id"]: r for r in body["table"]}, price=None, followups=[],
                      comparison=reading.comparison(conn, conn.execute("SELECT * FROM reports WHERE id=?", (report_id,)).fetchone()),
                      market=[r for r in body["table"] if r["id"].startswith("M.")],
                      fin=[r for r in body["table"] if r["id"].startswith("T.")])
        assert ('id="checkpoints"' in html) == (report_id == 39)
        assert ("与上次研究对照" in html) == (report_id == 39)
        assert "本报告未记录经营序列" in html
        assert all(str(escape(risk["text"])) in html for risk in body["risks"])
        assert all(
            str(escape(cite["quote"])) in html
            for risk in body["risks"] for cite in risk["cites"] if cite.get("quote")
        )


def test_report_empty_risks_and_missing_summary_keep_unknown_explicit():
    record = next(r['report'] for r in RECORDS if r['report']['id'] == 39)
    body = json.loads(json.dumps(record['body']))
    body.pop('risks')
    body.pop('summary')
    body.pop('gaps')
    html = render('report.html', report=record, body=body, feedback=None, feedback_label='', replay_of=None,
                  rows={r['id']: r for r in body['table']}, price=None, followups=[],
                  comparison={}, market=[], fin=[])
    assert '本报告未记录可列出的风险。' in html
    assert '本报告未记录一句话结论' in html
    assert '未记录明确的证据缺口。' in html
    assert '研究判断：</span><strong>需要谨慎</strong>' in html
    assert '<section id="answer"' in html


def test_since_prior_separates_backfilled_comparison_periods_from_new_disclosures():
    tables = json.loads((ROOT / "tests/data/since-prior-600519.json").read_text())["tables"]
    change = since_prior(tables["5"], tables["8"])
    # Report 8 added the prior-year half as a comparison period; nothing newer was disclosed in between.
    assert change["backfilled"] == ["2025-06-30"] and change["disclosed"] == []
    assert change["revised"] == [] and change["uncollected"] == []
    assert {v["label"]: (v["before"], v["after"]) for v in change["valuation"]}["市盈率TTM"] == (
        ("2026-10-22", "20.24"), ("2026-10-22", "20.24"))
    # Reversed, the half year is no longer new and an absent row is never read as zero.
    assert since_prior(tables["8"], tables["5"])["backfilled"] == []


def test_since_prior_treats_a_later_valuation_date_as_a_move_not_a_gap():
    change = since_prior(BODY[8]["table"], BODY[11]["table"])  # market data 2026-10-22 → 2026-10-23
    assert change["uncollected"] == []
    assert {v["label"]: v["unchanged"] for v in change["valuation"]}["市盈率TTM"] is False


def test_since_prior_lists_indicators_the_earlier_report_never_collected():
    tables = json.loads((ROOT / "tests/data/since-prior-600900.json").read_text())["tables"]
    change = since_prior(tables["4"], tables["10"])
    # Report 4 predates the growth and margin rows; report 10 has them for periods report 4 already covered.
    assert change["uncollected"] == ["营业收入同比", "归母净利同比", "扣非净利同比", "毛利率", "加权ROE", "资产负债率"]
    assert change["backfilled"] == ["2025-06-30"] and change["revised"] == []


def test_table_comparison_counts_only_compared_rows_on_real_continuations():
    # Production K2 pairs: 五粮液 6→40 (half year → Q3), 40→42 and 万华 41→44 (same-period reruns).
    wly = json.loads((ROOT / "tests/data/since-prior-000858.json").read_text())["tables"]
    wh = json.loads((ROOT / "tests/data/since-prior-600309.json").read_text())["tables"]
    cases = {(6, 40): (wly["6"], wly["40"], ["2026-06-30"]), (40, 42): (wly["40"], wly["42"], ["2025-09-30"]),
             (41, 44): (wh["41"], wh["44"], [])}
    for pair, (old, new, dropped) in cases.items():
        result = reading.table_comparison(old, new)
        # Valuation rows are keyed by market date and C.* rows are numbered per report: neither is "missing".
        assert result["missing"] == [] and result["excluded"] == [], pair
        # A T.* period the new table no longer keeps is one period, not every indicator sharing it.
        assert result["dropped"] == dropped, pair
        assert result["diff"]["revised"] == [], pair
        assert {v["label"] for v in result["diff"]["valuation"]} == {"市盈率TTM", "市净率", "股息率TTM"}, pair
    # The noise was real: per-report calculations reuse ids with different labels across reports.
    assert {r["label"] for r in wly["40"] if r["id"] == "C.1"} != {r["label"] for r in wly["42"] if r["id"] == "C.1"}
    # Mutation: a genuinely absent statement row and a changed same-period value still surface.
    new = [dict(r) for r in wly["42"] if r["id"] != "T.inventory"]
    row = next(r for r in new if r["id"] == "T.revenue")
    period = next(p for p in row["values"] if p in next(r for r in wly["40"] if r["id"] == "T.revenue")["values"])
    row["values"] = row["values"] | {period: "1"}
    result = reading.table_comparison(wly["40"], new)
    assert result["missing"] == ["存货"] and [r["period"] for r in result["diff"]["revised"]] == [period]
    # Mutation: a T.* row whose unit changed is excluded rather than compared.
    new = [dict(r, unit="万元") if r["id"] == "T.revenue" else r for r in wly["42"]]
    assert reading.table_comparison(wly["40"], new)["excluded"] == ["营业总收入"]


def test_comparison_page_does_not_announce_valuation_moves_as_changes(conn):
    for report_id in (9, 11, 39):
        comparison = reading.comparison(conn, conn.execute("SELECT * FROM reports WHERE id=?", (report_id,)).fetchone())
        assert comparison["missing"] == [], report_id  # was M.*, peer and C.* labels before
        assert comparison["diff"]["valuation"] and not comparison["diff"]["revised"]
        html = render("_comparison.html", comparison=comparison)
        assert "项同口径数值修订" not in html and "项变动" not in html and "<details open" not in html
        assert "估值快照" in html


def test_continuation_answer_is_never_folded_and_company_card_links_to_it(conn):
    record = next(r["report"] for r in RECORDS if r["report"]["id"] == 39)
    comparison = reading.comparison(conn, conn.execute("SELECT * FROM reports WHERE id=39").fetchone())

    def answer_section(body):
        html = render("report.html", report=record, body=body, feedback=None, feedback_label="", replay_of=None,
                      rows={r["id"]: r for r in body["table"]}, price=None, followups=[], comparison=comparison,
                      market=[], fin=[r for r in body["table"] if r["id"].startswith("T.")])
        start = html.index('<section id="answer"')
        return html[start:html.index('</section>', start)]
    # 39 continues 37 with 8 answer items; the old-agenda statuses at the end stay visible.
    body = record["body"]
    assert len(body["answer"]) > 5 and body["prior"]["report_id"] == 37
    assert "展开其余" not in answer_section(body)
    # Mutation: the same answer without a continuation still folds after four items.
    plain = {k: v for k, v in body.items() if k != "prior"}
    assert "展开其余 4 条" in answer_section(plain)
    # The company card links to the continuation answer only when the report continued an earlier one.
    assert reading.card(record, read_body(body))["prior"]["report_id"] == 37
    assert reading.card(record, read_body(plain))["prior"] is None
    assert reading.card(record | {"passed": 0}, read_body(body))["prior"] is None
    card = reading.card(record, read_body(body)) | {"coverage": "2026-06-30", "created_at": record["created_at"]}
    meta = {**record, "replay_of": None, "question": body.get("question"), "parent_report_id": None,
            "feedback_text": None, "prior_report_id": 37}
    stock = render("stock.html", reports=[meta], code=record["code"], vitals=None, vitals_report=None,
                   comparison=comparison, price=None, track=None, due=None, card=card)
    assert f'href="/reports/39#answer">相对上次（资料至 {body["prior"]["period"]}）的风险与检查点复核' in stock


@pytest.mark.parametrize("target", [None, "prior-status", "claim-memo-1"])
def test_company_prior_link_has_a_target_in_the_saved_report(web, owner_request, target):
    body = BODY[39] | {"prior_status": [], "question": "", "answer": []}
    body["evidence_index"] = [{"section": "summary", "heading": "结论", "text": body["summary"], "cites": []}]
    if target == "prior-status":
        body["prior_status"] = [{"ref": "risks[0]", "status": "无法判断", "text": "缺少后续披露。"}]
    if target == "claim-memo-1":
        body["answer"] = BODY[39]["answer"][:1]
        body["evidence_index"].append({"section": "answer", "heading": "回答", **body["answer"][0]})
    web.conn.execute("UPDATE reports SET body=? WHERE id=39", (json.dumps(body),))
    stock = BeautifulSoup(web.stock_page(owner_request("/stock/603606"), "603606").body, "html.parser")
    page = BeautifulSoup(web.report_page(owner_request("/reports/39"), 39).body, "html.parser")
    links = [a["href"] for a in stock.select(".card-actions a") if "相对上次" in a.get_text()]
    if target is None:
        assert not page.select("#answer, #prior-status") and not links
    else:
        link, = links
        assert link.startswith("/reports/39") and link.endswith(f"#{target}") and page.find(id=target)


def test_report_header_compares_with_the_parent_and_links_it_only_when_finished(web, owner_request):
    def header(report_id):
        response = web.report_page(owner_request(f"/reports/{report_id}"), report_id)
        return BeautifulSoup(response.body, "html.parser").select_one("#summary")

    for report_id in (9, 11, 39):
        report = web.conn.execute("SELECT * FROM reports WHERE id=?", (report_id,)).fetchone()
        old = reading.comparison(web.conn, report)["old"]
        page = header(report_id)
        assert page.select_one(f'.decision-change a[href="/reports/{old["id"]}"]')
        assert "未变" in page.select_one(".decision-change").get_text()
        assert "前后变化" in page.select_one("details#comparison > summary").get_text()
    # Marked variant: the parent's run still running, so its page would answer 409.
    web.conn.execute("UPDATE runs SET status='running' WHERE id=(SELECT run_id FROM reports WHERE id=?)", (old["id"],))
    page = header(39)
    assert '尚未就绪' in page.get_text() and not page.select_one('.decision-change')
    assert not page.select_one(f'a[href="/reports/{old["id"]}"]')


def test_agenda_attaches_valuation_anchor_only_for_priced_v2_and_isolates_urls(conn):
    from copy import deepcopy
    from a_share_research import valuation
    from a_share_research.research import _corrected_agenda, _prior_source_urls
    from support.valuation import assumptions, material as val_material

    # Pre-v2 reports in continuation-records.json lack valuation_calc.v2, so valuation_anchor is omitted.
    assert "valuation_anchor" not in (_prior_report(conn, "603606.SH", 999) or {})

    mat = val_material()
    val = assumptions()
    calc = valuation.compute(val, mat.table, mat.market_date)
    priced_body = deepcopy(BODY[39]) | {
        "valuation": val,
        "valuation_calc": calc,
        "sources": {
            "D1": {"document": {"url": "https://example.com/b.pdf"}, "pages": [1]},
            "D2": {"document": {"url": "https://example.com/a.pdf"}, "pages": [2]},
        },
    }
    conn.execute("INSERT INTO runs(id, kind, code, status, created_at, intent, request) VALUES (?,?,?,?,?,'user_question',?)",
                 (900, "research", "603606.SH", "done", "2026-12-01 10:00:00+08:00", "{}"))
    conn.execute("INSERT INTO reports(id, run_id, code, name, period, passed, body, created_at)"
                 " VALUES (?,?,?,?,?,?,?,?)",
                 (900, 900, "603606.SH", "东方电缆", "2026-09-30", 1,
                  json.dumps(priced_body, ensure_ascii=False), "2026-12-01 10:05:00+08:00"))
    # A holdings-aware report must never leak its valuation_anchor into blind prior_report.
    holdings_body = deepcopy(priced_body) | {
        "valuation_calc": deepcopy(calc) | {"v2": deepcopy(calc["v2"]) | {"support_below": 99.99}},
    }
    conn.execute("INSERT INTO runs(id, kind, code, status, created_at, intent, request) VALUES (?,?,?,?,?,'user_question',?)",
                 (901, "research", "603606.SH", "done", "2026-12-02 10:00:00+08:00",
                  json.dumps({"holdings_context": True})))
    conn.execute("INSERT INTO reports(id, run_id, code, name, period, passed, body, created_at)"
                 " VALUES (?,?,?,?,?,?,?,?)",
                 (901, 901, "603606.SH", "东方电缆", "2026-09-30", 1,
                  json.dumps(holdings_body, ensure_ascii=False), "2026-12-02 10:05:00+08:00"))
    conn.commit()

    blind_prior = _prior_report(conn, "603606.SH", 999, holdings=False)
    assert blind_prior["report_id"] == 900
    assert blind_prior["valuation_anchor"] == {
        "basis": val["basis"],
        "years": val["years"],
        "payout_pct": val["payout_pct"],
        "scenarios": val["scenarios"],
        "hurdle_price": round(float(calc["v2"]["support_below"]), 4),
        "researched": "2026-12-01",
    }
    assert _prior_source_urls(conn, 900) == sorted([
        BODY[39]["document"]["url"],
        "https://example.com/a.pdf",
        "https://example.com/b.pdf",
    ])
    aware_prior = _prior_report(conn, "603606.SH", 999, holdings=True)
    assert aware_prior["report_id"] == 901 and aware_prior["valuation_anchor"]["hurdle_price"] == 99.99

    # D0 + supplementary URLs are both captured by _prior_source_urls.
    assert BODY[39]["document"]["url"] in _prior_source_urls(conn, 900)
    # _corrected_agenda strips valuation_anchor so correction context stays focused on ref text.
    corrected = _corrected_agenda(conn, {"prior": {"report_id": 900}})
    assert corrected is not None and "valuation_anchor" not in corrected


@pytest.mark.parametrize(('intent', 'request_args', 'expected_prior'), [
    ('continuation', {}, 11), ('continuation', {'parent_report_id': 8}, 8),
    ('batch_screen', {}, 11),
    # A former automatic question can be submitted verbatim as a user request.
    ('user_question', {'question': BODY[39]['question']}, 11),
    ('user_question', {'parent_report_id': 8, 'question': '经营现金流改善了吗？'}, None),
])
def test_only_user_requests_require_an_answer_and_prior_is_an_independent_agenda(
        tmp_path, monkeypatch, intent, request_args, expected_prior):
    from copy import deepcopy
    from a_share_research import checking, research, research_mcp, service
    from a_share_research.report import BatchScreenRun, ContinuationRun
    from support.reports import MATERIAL, SALES

    conn = db.migrate_database(tmp_path / 'continuation.db')
    load(conn, code='600519.SH')
    if intent == 'batch_screen':
        run = db.create_run(conn, '600519', 'batch-1-600519', **BatchScreenRun().db_fields())
    else:
        run = service.submit(conn, '600519', 'continued', **request_args)
    material = deepcopy(MATERIAL)
    material.doc.url = 'https://static.cninfo.com.cn/finalpage/2026-04-17/1225114741.PDF'
    material.extra['catalog'] = {'D0': material.doc.info()}
    monkeypatch.setattr(research, 'gather', lambda code: material)

    monkeypatch.setattr(research.runner_process, 'run_research', memos.reviewed)
    research.execute(conn, run)
    row = conn.execute('SELECT intent, status, reports.id, verdict, body FROM runs '
                       'JOIN reports ON reports.run_id=runs.id WHERE runs.id=?', (run,)).fetchone()
    assert row['status'] == 'done'
    assert material.request.intent == row['intent'] == intent
    body = json.loads(row['body'])
    claims = _research_context(conn, material.code, row['id'])[0]['claims_to_recheck']
    assert claims['summary'] == body['summary'] == '现金转化仍需核对。'
    assert claims['verdict'] == row['verdict'] == body['verdict'] == '需要谨慎'
    if expected_prior is not None:
        assert body['prior'] == {'report_id': expected_prior, 'period': '2026-06-30'}
        assert body['prior_status']
        # Same-period priced variant: the annual report was available but absent from the prior's source URLs.
        prior = material.extra['prior']
        assert material.doc.announced < prior['researched'] and material.doc.url not in material.extra['prior_source_urls']
        prior['valuation_anchor'] = {'same_period_no_events': True, 'researched': prior['researched']}
        prompt = research_mcp.author_prompt(material)['prompt']
        pure = deepcopy(material)
        pure.request = ContinuationRun()
        assert (prompt == research_mcp.author_prompt(pure)['prompt']) is (intent == 'continuation')
        changed = {'valuation': {'not_priced': {'cites': [SALES]}}}
        drift = checking._prior_valuation_drift(changed, material)
        assert [p['where'] for p in drift] == (['valuation.not_priced'] if intent == 'continuation' else [])
    else:
        assert 'prior' not in body and material.extra['context'][0]['report_id'] == request_args['parent_report_id']
    assert body['question'] == request_args.get('question', '')
    assert bool(body.get('answer')) is bool(body['question'])
    assert 'question' not in material.snapshot()['data']['extra']
    conn.close()


@pytest.mark.parametrize("legacy", [True, False])
def test_replay_gather_never_imports_historical_instructions_or_prior_behind_the_request(legacy):
    from copy import deepcopy
    from scripts import replay_research
    from support.reports import MATERIAL

    original = deepcopy(MATERIAL)
    original.extra.update(catalog={"D0": original.doc.info()}, question=BODY[39]["question"], prior=BODY[39]["prior"],
                          gaps=["缺少分部数据"])
    if not legacy:
        original.extra["replay_start"] = original.replay_start()
        original.extra["announcement_searches"] = BODY[39]["announcement_searches"]
    snapshot = json.loads(json.dumps(original.snapshot()))
    replayed, tools = replay_research.accepted(snapshot)
    assert replayed.extra == {"catalog": original.extra["catalog"], "sources": {}, "gaps": ["缺少分部数据"]}
    assert not tools and not replayed.question and replayed.pages == original.pages
    assert snapshot["data"]["extra"]["question"] == BODY[39]["question"]


def test_replay_restores_the_preload_boundary_independent_of_tool_results_and_wording(scan_db, monkeypatch):
    from copy import deepcopy
    from a_share_research import facts, research, workspace
    from scripts import replay_research
    from support.reports import MATERIAL

    material = deepcopy(MATERIAL)
    gaps = ["公告检索超过范围", "公告检索高于范围", "financials：初始缺口"]
    material.extra.update(catalog={"D0": material.doc.info()}, gaps=gaps.copy())
    run = db.create_run(scan_db, material.code, intent="continuation")

    def preload(held):
        held.extra["gaps"].append("未能预载")
        held.pages[1] = held.raw_pages[1] = held.doc.title

    def reviewed(session):
        # A cached same-company lookup returns the original rows without appending them.
        assert not session._call("financials", {"code": "600519"}).is_error
        memos.reviewed(session)

    monkeypatch.setattr(research, "gather", lambda code: material)
    monkeypatch.setattr(workspace, "preload", preload)
    monkeypatch.setattr(research.runner_process, "run_research", reviewed)
    research.execute(scan_db, run)
    row = scan_db.execute("SELECT status, error, material FROM runs WHERE id=?", (run,)).fetchone()
    assert row["status"] == "done", row["error"]
    snapshot = facts.load_material(scan_db, row["material"])
    data = snapshot["data"]
    data["extra"]["gaps"].append("公告检索高于上限")
    data["table"].append(dict(data["table"][0], id="P600900.T.revenue"))
    data["extra"]["catalog"]["D2"] = material.doc.info() | {"url": "https://example.org/later.pdf"}
    replayed, tools = replay_research.accepted(snapshot)
    assert replayed.extra["gaps"] == gaps
    assert replayed.table == MATERIAL.table and tools
    assert replayed.pages == MATERIAL.pages and replayed.raw_pages == MATERIAL.raw_pages
    assert replayed.extra["catalog"] == {"D0": material.doc.info()}
    assert data["extra"]["gaps"][-1] == "公告检索高于上限"


@pytest.mark.parametrize("damage", ["legacy", "row_limit", "gap_type", "catalog", "pages", "pdf"])
def test_replay_rejects_unverifiable_inputs_before_writing(scan_db, monkeypatch, damage):
    from copy import deepcopy
    from a_share_research import evidence, sources
    from scripts import replay_research
    from support.reports import MATERIAL

    original = deepcopy(MATERIAL)
    original.doc.sha256 = "a" * 64
    original.extra["catalog"] = {"D0": original.doc.info()}
    if damage != "legacy":
        start = original.extra["replay_start"] = original.replay_start()
        if damage == "row_limit":
            start["rows"] -= 1
        elif damage == "gap_type":
            start["gaps"] = False
        elif damage == "catalog":
            original.extra["catalog"]["D1"] = original.doc.info() | {"url": "https://example.org/later.pdf"}
            start["catalog"].append("D1")
        elif damage == "pages":
            start["pages"] = [999]
    original.extra["tools"] = [{"tool": "financials", "arguments": {}, "result": original.table, "error": False}]
    run = db.create_run(scan_db, original.code, status="done", intent="continuation")
    db.save_material(scan_db, run, original.snapshot())

    def load_pdf(doc):
        if damage != "pdf":
            pytest.fail("Unexpected PDF read")
        doc.sha256 = "b" * 64
        return doc

    monkeypatch.setattr(sources, "load", load_pdf)
    before = scan_db.total_changes
    error, message = (SystemExit, "年报 PDF") if damage == "pdf" else (evidence.EvidenceError, "起点")
    with pytest.raises(error, match=message):
        replay_research.replay(scan_db, run)
    assert scan_db.total_changes == before


@pytest.mark.parametrize(("intent", "message"), [
    ("capital_followup", "已下线"), ("feedback", "已下线"), ("continuation", "研究请求"),
])
def test_non_executable_requests_stop_before_replay_or_worker_fetches(scan_db, monkeypatch, intent, message):
    from copy import deepcopy
    from a_share_research import research, service
    from scripts import replay_research
    from support.reports import MATERIAL

    def unexpected(*args):
        pytest.fail("An ineligible request reached evidence gathering or model execution")

    monkeypatch.setattr(research.sources, "load", unexpected)
    monkeypatch.setattr(research, "gather", unexpected)
    monkeypatch.setattr(research.runner_process, "run_research", unexpected)
    original = deepcopy(MATERIAL)
    original.extra["catalog"] = {"D0": original.doc.info()}
    run = db.create_run(scan_db, original.code, intent=intent, payload={"question": "经营现金流改善了吗？"})
    db.save_material(scan_db, run, original.snapshot())
    before = scan_db.total_changes
    with pytest.raises(SystemExit, match=message):
        replay_research.replay(scan_db, run)
    assert scan_db.total_changes == before

    research.execute(scan_db, run)
    view = service.run_view(scan_db, run_id=run)
    assert view["status"] == "failed" and message in view["error"]
    assert view["budget"]["model_calls_recorded"] == 0


def test_independent_blind_rerun_skips_prior_and_corrections_but_keeps_events(conn, monkeypatch):
    from copy import deepcopy
    from a_share_research import research, service
    from support.reports import MATERIAL

    conn.execute(
        "INSERT INTO scans(id, status, requested_at, finished_at) VALUES (1, 'done', '2026-12-01T18:00:00+08:00', '2026-12-01T18:05:00+08:00')"
    )
    conn.execute(
        "INSERT INTO scan_events(id, scan_id, code, doc_key, title, announced, url, kind, severity, detected_at, action)"
        " VALUES (1, 1, '600519', 'doc-open-600519', '贵州茅台酒股份有限公司重大进展公告', '2026-12-01',"
        " 'https://static.cninfo.com.cn/finalpage/2026-12-01/open.pdf', 'major_risk', 2, '2026-12-01T18:05:00+08:00', 'queued_review')"
    )
    conn.commit()
    run_id = service.submit(conn, "600519", "ready:600519:2026-09-30", independent=True)
    material = deepcopy(MATERIAL)
    material.extra["catalog"] = {"D0": material.doc.info()}
    snapshot = material.snapshot()
    seen = {}

    def reviewed(session):
        extra = session.material.extra
        seen["extra"] = deepcopy(extra)
        seen["prompt"] = (session.workspace.author / "company.md").read_text()
        event, = extra["events"]
        memos.reviewed(session, sources=[{"id": event["source"], "disposition": "unable"}])

    from support.reports import load_material
    monkeypatch.setattr(research, "gather", lambda code: load_material(deepcopy(snapshot)))
    monkeypatch.setattr(research.runner_process, "run_research", reviewed)
    research.execute(conn, run_id)
    body = json.loads(conn.execute("SELECT body FROM reports WHERE run_id=?", (run_id,)).fetchone()[0])
    status, = conn.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()
    passed, = conn.execute("SELECT passed FROM reports WHERE run_id=?", (run_id,)).fetchone()
    ordinary = _research_context(conn, "600519", None)

    assert (status, passed) == ("done", 1)
    assert "material_sha256" not in body and "review_binding" not in body
    assert "prior" not in seen["extra"]
    assert "prior_source_urls" not in seen["extra"]
    assert "prior" not in body
    assert seen["extra"]["context"] == []
    assert [e["url"] for e in seen["extra"]["events"]] == ["https://static.cninfo.com.cn/finalpage/2026-12-01/open.pdf"]
    assert not body["question"] and "answer" not in body
    prompt = seen["prompt"]
    # Pending scan events reach the model.
    for kept in ("重大进展公告", "https://static.cninfo.com.cn/finalpage/2026-12-01/open.pdf"):
        assert kept in prompt, kept
    # Prior report judgment, feedback narrative, cherry-picked quotes and agenda do not.
    for dropped in ("需要谨慎", "反馈部分成立", "预收支持减弱", "请核查这条结论是否把证据边界收得过紧",
                    "98,421,697,395.39", "claims_to_recheck", "prior_agenda"):
        assert dropped not in prompt, dropped
    # Ordinary continuation keeps the full correction for rechecking.
    full = next(entry for entry in ordinary if entry["report_id"] == 12)
    assert full["claims_to_recheck"]["summary"] == BODY[12]["summary"]
    assert full["claims_to_recheck"]["answer"] == BODY[12]["answer"]
    assert full["request"]["feedback"]["text"].startswith("请核查这条结论是否把证据边界收得过紧")



