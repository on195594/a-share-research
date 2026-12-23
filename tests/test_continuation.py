"""Same-company continuation and report pages on real runs and reports.

Records come from the production database and the isolated K2 validation copies (see the data file).
"""

import json
from pathlib import Path

import pytest

from a_share_research import db
from a_share_research.research import _prior_report, _research_context
from a_share_research.reading import since_prior
from support import memos
from support.continuation import BODY, load

ROOT = Path(__file__).resolve().parents[1]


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
