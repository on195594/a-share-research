"""Method retrieval and revision using two real, reviewed Moutai corrections."""

import json
from contextlib import closing
from copy import deepcopy
from pathlib import Path

import pytest

from a_share_research.gate import digest
from a_share_research import api_keys, db, service
from a_share_research.checking import check
from a_share_research.research import _research_context
from a_share_research.research_tools import (
    ResearchTools, method_cards, method_catalog, research_methods, run_method_catalog,
)
from a_share_research.tools.registry import Context, invoke, visible_tools
from support.reports import MATERIAL, report

CARDS = Path(__file__).parent / "data/method-cards"  # real card copied from the shared wiki, 2026-11-14
CAPTURED = json.loads((Path(__file__).parent / "data/research-methods.json").read_text())["reports"]


def test_only_completed_revision_replaces_the_target_method(tmp_path):
    conn = db.migrate_database(tmp_path / "app.db")
    for row in CAPTURED:
        conn.execute("INSERT INTO runs(id,code,status,created_at,intent,request) VALUES (?,?,?,?,?,?)",
                     (row["run_id"], row["code"], "done", row["created_at"],
                      "feedback" if (row["request"] or {}).get("feedback") else "user_question", json.dumps(row["request"])))
        conn.execute("INSERT INTO reports(id,run_id,code,period,passed,body,created_at) VALUES (?,?,?,?,?,?,?)",
                     (row["id"], row["run_id"], row["code"], row["period"], row["passed"],
                      json.dumps(row["body"]), row["created_at"]))
    original = conn.execute("SELECT body FROM reports WHERE id=11").fetchone()[0]
    frozen = method_catalog(conn, before=CAPTURED[0]["created_at"])
    for status in ("running", "failed", "done"):
        db.update_run(conn, 18, status=status)
        found = research_methods(conn, "现金流 口径")
        keys = {(r["report_id"], r["location"]) for r in found}
        assert ((11, "methods[0]") in keys) == (status != "done")
        assert ((12, "methods[0]") in keys) == (status == "done")
        assert (11, "methods[1]") in keys
    assert found[0]["code"] == "600519.SH"
    assert found[0]["sources"]["D1"]["document"]["url"].startswith("https://static.cninfo.com.cn/")
    assert conn.execute("SELECT body FROM reports WHERE id=11").fetchone()[0] == original
    assert all(not entry["claims_to_recheck"].get("methods") for entry in _research_context(conn, "600519.SH", None))
    assert _research_context(conn, "600519.SH", 12)[0]["claims_to_recheck"]["methods"] == CAPTURED[1]["body"]["methods"]
    assert research_methods(conn, "no matching research method") == []
    # A later method correction cannot change the catalog available to an already-started batch/run.
    material = deepcopy(MATERIAL)
    material.extra["method_catalog"] = frozen
    retrieved = ResearchTools(material, conn).research_methods("现金流 口径")
    assert (11, "methods[0]") in {(r["report_id"], r["location"]) for r in retrieved}
    assert all(r["report_id"] != 12 for r in retrieved)
    assert material.extra["methods_used"] == retrieved
    assert method_catalog(conn) != frozen
    assert method_catalog(conn, before=CAPTURED[0]["created_at"]) == frozen
    feedback_id = service.submit(conn, "600519", "method-review", parent_report_id=12,
                                 feedback={"location": "methods[0]", "text": CAPTURED[1]["request"]["feedback"]["text"]})
    assert feedback_id > 18
    conn.close()


def test_method_claims_must_have_evidence_in_this_material():
    # These real methods cite half-year pages absent from the annual-only material.
    result = report(methods=CAPTURED[0]["body"]["methods"])
    problems = check(result, MATERIAL)
    assert problems and all(p["where"].startswith("methods[") for p in problems)
    assert check(report(methods=[]), MATERIAL) == []


def test_only_feedback_publishes_methods_from_a_reviewed_draft(tmp_path, monkeypatch):
    from a_share_research import research
    from support.reports import SALES

    method = {"text": "结合年报的变动原因说明核对销售费用。", "cites": [SALES]}
    draft = report(methods=[method], answer=report()["business"])
    monkeypatch.setattr(research, "gather", lambda code: deepcopy(MATERIAL))

    def reviewed(session, *, replay_of):
        assert session._submit(draft)["status"] == "review"
        session._review(dict(version=1, draft_sha256=digest(draft),
                             material_sha256=session.material.snapshot()["sha256"], issues=[], resolutions=[], risk_resolutions=[]))

    monkeypatch.setattr(research.runner_process, "run_research", reviewed)
    with closing(db.migrate_database(tmp_path / "methods.db")) as conn:
        run = service.submit(conn, "600519", "question", question="销售费用变化的原因是什么？")
        research.execute(conn, run)
        parent, body = conn.execute("SELECT id, body FROM reports WHERE run_id=? AND passed=1", (run,)).fetchone()
        assert "methods" not in json.loads(body)

        run = service.submit(conn, "600519", "feedback", parent_report_id=parent,
                             feedback={"location": "summary", "text": "请核对费用变动原因。"})
        research.execute(conn, run)
        body, = conn.execute("SELECT body FROM reports WHERE run_id=? AND passed=1", (run,)).fetchone()
        assert json.loads(body)["methods"] == [method]
        assert [entry["method"] for entry in method_catalog(conn)] == [method]


def test_method_cards_join_only_single_stock_catalogs_and_carry_no_evidence_identity(tmp_path, caplog):
    raw = (CARDS / "cyclical-earnings-normalization.md").read_bytes()
    cards = method_cards(CARDS)
    assert [card["card"] for card in cards] == ["cyclical-earnings-normalization"]
    card = cards[0]
    assert "sha256" not in card
    assert card["source_urls"] == [
        "https://pages.stern.nyu.edu/~adamodar/New_Home_Page/littlebook/commodityvaluedrivers.htm"]
    assert card["title"] and card["verified_at"] == "2026-11-14"
    assert card["method"]["text"].startswith("# ") and "status: stable" not in card["method"]["text"]
    # A card is guidance only: it has no report, evidence source or table row a report could cite.
    assert not {"report_id", "sources", "table", "code"} & set(card)

    conn = db.migrate_database(tmp_path / "app.db")
    assert run_method_catalog(conn, before=None, cards_dir=CARDS) == cards
    assert run_method_catalog(conn, before=None, cards_dir=None) == []
    conn.close()

    # Retrieval, the returned-record trail and the digest reuse the existing frozen-catalog path.
    material = deepcopy(MATERIAL)
    material.extra["method_catalog"] = cards
    tools = ResearchTools(material, None)
    assert tools.research_methods("低PE 正常化") == cards
    assert tools.research_methods("应收保理") == []
    assert material.extra["methods_used"] == cards
    assert '"card": "cyclical-earnings-normalization"' in material.prompt_block()

    # Minimal labelled variants of the real card: drafts and pages without frontmatter are not loaded.
    (tmp_path / "draft.md").write_bytes(raw.replace(b"status: stable", b"status: draft"))
    (tmp_path / "plain.md").write_text("# no frontmatter")
    assert method_cards(tmp_path) == []
    assert "draft.md" in caplog.text and "plain.md" in caplog.text


def test_registry_method_search_returns_the_catalog_or_directory_gap(tmp_path, monkeypatch):
    path = tmp_path / "app.db"
    with closing(db.migrate_database(path)) as conn:
        token = api_keys.create(conn, "method-reader")
        conn.execute("PRAGMA query_only=ON")
        ctx = Context(conn, path, api_keys.authenticate(conn, token))
        assert next(tool.describe() for tool in visible_tools() if tool.name == "research_methods")["access"] == "read"

        def search(query):
            return invoke(ctx, "research_methods", {"query": query})["data"]

        monkeypatch.setenv("METHOD_CARDS_DIR", str(CARDS))
        catalog = method_cards(CARDS)
        found = search("低PE")
        assert found == {"cards": catalog, "gaps": []}
        assert "不因行业标签就认定周期性" in found["cards"][0]["method"]["text"]
        assert search("应收保理") == {"cards": [], "gaps": []}

        empty = tmp_path / "method-cards"
        empty.mkdir()
        for root, reason in ((empty / "missing", "目录未挂载"), (empty, "没有可用卡片")):
            monkeypatch.setenv("METHOD_CARDS_DIR", str(root))
            result = search("低PE")
            assert result["cards"] == [] and "catalog_sha256" not in result
            assert reason in result["gaps"][0]


@pytest.mark.parametrize("query", [None, 42, [], "", "  \t", "x" * 81])
def test_method_query_rejects_invalid_input(query):
    with pytest.raises(ValueError, match="1–80"):
        research_methods(None, query, catalog=[])


def test_method_query_empty_and_boundary_inputs():
    assert research_methods(None, "x" * 80, catalog=[]) == []
    assert research_methods(None, "  x  ", catalog=[]) == []


@pytest.mark.parametrize("term,prioritize", [("低PE", True), ("正常化", False)])
def test_overflow_priority_with_captured_card_without_wiki(term, prioritize):
    # Multiplicity-only boundary fixture: real correction text and a real card, no new prose.
    historical = [{"method": CAPTURED[1]["body"]["methods"][0]},
                  {"method": CAPTURED[0]["body"]["methods"][1]}] * 3
    card = method_cards(CARDS)[0]
    catalog = historical + [card]
    frozen = deepcopy(catalog)
    found = research_methods(None, f"利润 {term}", catalog=catalog)
    assert found == ([card] + historical[:4] if prioritize else historical[:5])
    assert catalog == frozen


def test_retrieved_methods_page_label_is_not_adoption():
    from support.templates import render
    from support.valuation import BODY, RECORD

    cards = method_cards(CARDS)
    body = deepcopy(BODY) | {"methods_used": cards}
    html = render("report.html", report=RECORD | {"passed": True}, body=body,
                  rows={row["id"]: row for row in body["table"]}, fin=[], market=[],
                  comparison={"old": None}, retry={"label": "重试原研究问题", "note": ""})
    assert "检索到的方法" in html and cards[0]["title"] in html
    assert cards[0]["source_urls"][0] in html


def test_release_method_cards_parse_multiline_sources_via_mcp(tmp_path, monkeypatch):
    root_cards = Path(__file__).resolve().parents[1] / "method-cards"
    cards = method_cards(root_cards)
    assert len(cards) == 7 and all(card["source_urls"] for card in cards)
    solvency = next(card for card in cards if card["card"] == "balance-sheet-solvency-and-distress-risk")
    assert len(solvency["source_urls"]) == 8
    assert solvency["source_urls"][0].endswith("/NewDistress.pdf")
    assert solvency["source_urls"][-1].endswith("/disclosure-of-supplier-finance-program-obligations")

    path = tmp_path / "app.db"
    with closing(db.migrate_database(path)) as conn:
        token = api_keys.create(conn, "release-card-reader")
        conn.execute("PRAGMA query_only=ON")
        ctx = Context(conn, path, api_keys.authenticate(conn, token))
        monkeypatch.setenv("METHOD_CARDS_DIR", str(root_cards))
        for query in (
            "债务到期墙",
            "永续经营假设",
            "资产负债表、偿债能力与财务困境风险",
        ):
            found = invoke(ctx, "research_methods", {"query": query})["data"]["cards"]
            assert [card["card"] for card in found] == ["balance-sheet-solvency-and-distress-risk"]
            assert found[0]["source_urls"] == solvency["source_urls"]

        for query in ("MICAP", "战略包", "竞争优势持续期与资本配置"):
            found = invoke(ctx, "research_methods", {"query": query})["data"]["cards"]
            assert [card["card"] for card in found] == [
                "competitive-advantage-period-and-capital-allocation"
            ]

        for query in ("集采", "关税", "汇兑损益"):
            found = invoke(ctx, "research_methods", {"query": query})["data"]["cards"]
            assert [card["card"] for card in found] == ["china-policy-and-external-exposure"]
            assert len(found[0]["source_urls"]) == 5


def test_research_execute_loads_repo_method_cards_by_default(tmp_path, monkeypatch):
    from a_share_research import research

    monkeypatch.delenv("METHOD_CARDS_DIR", raising=False)
    monkeypatch.setattr(research, "gather", lambda code: deepcopy(MATERIAL))
    captured = {}

    def fake_run_research(session, *, replay_of):
        captured["cards"] = [m["card"] for m in session.material.extra.get("method_catalog", []) if "card" in m]
        draft = report()
        assert session._submit(draft)["status"] == "review"
        session._review({"version": 1, "draft_sha256": digest(draft),
                         "material_sha256": session.material.snapshot()["sha256"],
                         "issues": [], "resolutions": [], "risk_resolutions": []})

    monkeypatch.setattr(research.runner_process, "run_research", fake_run_research)
    with closing(db.migrate_database(tmp_path / "app.db")) as conn:
        run_id = service.submit(conn, "600519", "question", question="销售费用率如何变化？")
        research.execute(conn, run_id)
    assert len(captured["cards"]) == 7
    assert "earnings-quality-and-cash-conversion" in captured["cards"]
