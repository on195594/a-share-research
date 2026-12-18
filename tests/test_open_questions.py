"""Which unresolved review issues may ship as named gaps: real issues from production reports 106/108."""
import json
from copy import deepcopy
from pathlib import Path

import pytest

from a_share_research.drafts import open_questions
from support import memos

CAPTURED = json.loads((Path(__file__).parent / "data/review-open-questions-20261105.json").read_text())


@pytest.mark.parametrize("report_id", ["106", "108"])
def test_unanswered_parts_of_a_reviewed_question_ship_as_gaps(report_id):
    # 中国电信 106 (3–5 年回报未求值) and 格力 108 (20% 压力测试只算 19.51%) failed only on these.
    problems = [p | {"blocking": False} for p in CAPTURED[report_id]["problems"]]
    assert open_questions(problems, reviewed=True) == problems


def test_nothing_ships_without_a_completed_review_of_the_final_draft():
    assert open_questions([p | {"blocking": False} for p in CAPTURED["108"]["problems"]], reviewed=False) is None


@pytest.mark.parametrize("change", [{"blocking": True}, {"blocking": None}, {"id": None}])
def test_any_other_unresolved_issue_still_blocks(change):
    problems = [p | {"blocking": False} for p in CAPTURED["108"]["problems"]]
    problems[0] |= change
    assert open_questions(problems, reviewed=True) is None
    # Old problems without a successful category decision cannot authorize a new publication.
    assert open_questions(CAPTURED["108"]["problems"], reviewed=True) is None


@pytest.mark.parametrize("where", ["risks[0]", "missing", "stance", "valuation"])
def test_unresolved_omissions_ship_wherever_they_point(where):
    problems = [p | {"blocking": False} for p in CAPTURED["108"]["problems"]]
    problems[0] |= {"type": "omission", "where": where}
    assert open_questions(problems, reviewed=True) == problems
    assert open_questions(problems, reviewed=False) is None
    problems[0]["id"] = None
    assert open_questions(problems, reviewed=True) is None


def test_mechanical_failures_without_review_still_block():
    assert open_questions([{"where": "risks[0]", "problem": "引文不在所引页"}], reviewed=False) is None
    assert open_questions([], reviewed=True) is None


def _execute(tmp_path, monkeypatch, problems, *, blocking=None, evidence=""):
    from a_share_research import db, research
    from support.reports import MATERIAL
    conn = db.migrate_database(tmp_path / "isolated.db")
    run = db.create_run(conn, MATERIAL.code)
    monkeypatch.setattr(research, "gather", lambda code: deepcopy(MATERIAL))
    def reviewed(session):
        issues = [{"text": p["problem"], "evidence": evidence} for p in problems]
        categories = [blocking if blocking and i == 1 else "omission" if p["type"] == "omission" else "judgment"
                      for i, p in enumerate(problems)]
        for turn in range(3 if blocking else 1):
            memos.write(session, memos.TEXT.replace("现金流波动", "现金流" + "仍" * turn + "波动"))
            receipt = session._submit({})
            assert session._classify_result(memos.classified(receipt))["status"] == "review"
            verdict = session._review(memos.APPROVE | {"issues": issues})
            result = session._classify_result(memos.classified(verdict, *categories))
            assert result["status"] == (("rejected" if turn < 2 else "failed") if blocking else "complete")

    monkeypatch.setattr(research.runner_process, "run_research", reviewed)
    research.execute(conn, run)
    row = conn.execute("SELECT r.status, p.passed, p.body FROM runs r JOIN reports p ON p.run_id = r.id").fetchone()
    from a_share_research.model_profile import judgment_identity
    frozen = json.loads(conn.execute("SELECT identity FROM runs WHERE id=?", (run,)).fetchone()[0])
    assert json.loads(row["body"])["judgment"] == judgment_identity(frozen)
    conn.close()
    return row["status"], row["passed"], json.loads(row["body"])


@pytest.mark.parametrize("report_id,where", [("106", None), ("108", None), ("108", "memo[2]")])
def test_open_questions_publish_the_report_with_named_gaps(tmp_path, monkeypatch, report_id, where):
    problems = deepcopy(CAPTURED[report_id]["problems"])
    status, passed, body = _execute(tmp_path, monkeypatch, problems, evidence="[T.revenue]" if where else "")
    assert [q["where"] for q in body["open_questions"]] == [where or "missing"] * len(problems)
    if where:
        assert body["evidence_index"][2]["question_ids"] == [q["id"] for q in body["open_questions"]]
        assert all("question_ids" not in p for i, p in enumerate(body["evidence_index"]) if i != 2)
    assert (status, passed) == ("done", 1) and "failure" not in body and "problems" not in body
    assert [q["id"] for q in body["open_questions"]] == [f"R1.{i+1}" for i in range(len(problems))]
    assert body["gaps"][-len(problems):] == [f"复核认为尚未完成：{p['problem']}" for p in problems]
    assert [q["type"] for q in body["open_questions"]] == ["question"] * len(problems)
    from a_share_research import db, research_queries, service
    conn = db.migrate_database(tmp_path / "isolated.db")
    conn.execute('PRAGMA query_only=ON')
    before = conn.total_changes
    card = service.company_card(conn, body["code"][:6])
    assert card["status"] == "有效" and card["open_questions"] == body["open_questions"]
    assert research_queries.card_or_none(conn, body["code"][:6])["open_questions"] == body["open_questions"]
    assert service.report_view(conn, card["report_id"], compact=True)["report"]["open_questions"] == body["open_questions"]
    assert conn.total_changes == before
    conn.close()


@pytest.mark.parametrize("blocking", ["fact", "basis", "calculation"])
def test_a_disputed_claim_still_fails_the_report(tmp_path, monkeypatch, blocking):
    problems = deepcopy(CAPTURED["108"]["problems"])
    status, passed, body = _execute(tmp_path, monkeypatch, problems, blocking=blocking)
    assert len(body["review_audit"]["rounds"]) == 3
    assert body["facts"] == {} and body["facts_reviewed"] is True
    assert not {"memo", "risks", "checkpoints", "verdict"} & body.keys()
    assert (status, passed) == ("failed", 0) and body["failure"]["category"] == "substantive_review"
    assert "open_questions" not in body


def test_an_unresolved_omission_publishes_with_its_label(tmp_path, monkeypatch):
    problems = deepcopy(CAPTURED["108"]["problems"])
    problems[0] |= {"type": "omission", "where": "risks[0]"}
    status, passed, body = _execute(tmp_path, monkeypatch, problems)
    assert (status, passed) == ("done", 1) and "failure" not in body
    assert body["open_questions"][0]["type"] == "omission"
    assert body["gaps"][-len(problems)] == f"复核指出遗漏：{problems[0]['problem']}"
