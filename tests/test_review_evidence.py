"""Protocol boundary mutations over real captured reports; no semantic/model verdict is simulated."""
from copy import deepcopy
import json
import re
from pathlib import Path

import pytest

from a_share_research.evidence import (EvidenceError, source_registry, projection, quote_match,
                                      citation_link, citation_errors, report_source_view)
from a_share_research.material import ResearchError
from a_share_research.checking import check
from a_share_research.workspace import evidence_files
from a_share_research.research_mcp import VALIDATORS
from support import memos
from a_share_research import service, db
from support.reports import MATERIAL, SALES, report
from support.templates import ENV


DATA = Path(__file__).parent / "data"
RECORDS = json.loads((DATA / "continuation-records.json").read_text())["records"]
BODY = next(r["report"]["body"] for r in RECORDS if r["report"]["id"] == 37)
REVIEW = json.loads((DATA / "603606-review.json").read_text())
FAILURE = json.loads((DATA / "research-delivery-failure.json").read_text())


def captured_registry():
    # The 10/23 capture contains quoted excerpts, not whole pages or the task60 final draft.
    pages = {"D0": {}, "D1": {}}
    for item in REVIEW["report"]["risks"]:
        for cite in item["cites"]:
            if "quote" in cite:
                pages[cite["source"]].setdefault(cite["page"], [])
                pages[cite["source"]][cite["page"]].append(cite["quote"])
    return source_registry(BODY["document"], {p: "\n".join(q) for p, q in pages["D0"].items()},
                           sources={"D1": {"document": BODY["sources"]["D1"]["document"],
                                            "pages": {p: "\n".join(q) for p, q in pages["D1"].items()}}})


def test_d0_and_supplementary_quotes_use_same_identity_and_official_link_contract():
    registry = captured_registry()
    for item in REVIEW["report"]["risks"]:
        for cite in item["cites"]:
            if "quote" not in cite:
                continue
            assert citation_errors([cite], registry, BODY["table"]) == []
            link = citation_link(cite, registry)
            assert link["url"] == registry[cite["source"]]["href"] + f'#page={cite["page"]}'
    # Annual and interim source periods differ; both remain lawful evidence for a cross-period claim.
    assert registry["D0"]["document"]["period"] != registry["D1"]["document"]["period"]
    assert all("http" not in r["text"] for r in REVIEW["report"]["risks"])


def test_catalog_identity_never_grants_unread_quote_and_projection_does_not_mutate_snapshot():
    material = deepcopy(MATERIAL)
    material.extra = {"catalog": {"D1": BODY["sources"]["D1"]["document"]}}
    before = material.snapshot()
    registry = material.source_registry()
    assert projection(registry)["D1"]["state"] == "listed"
    assert quote_match(SALES | {"source": "D1"}, registry) is None
    assert "D1" in evidence_files(material)["disclosures/index.md"]
    assert material.snapshot() == before
    assert check(report(), material) == []  # Unknown base URL doesn't invent one or require prose duplication.


@pytest.mark.parametrize("field", ["code", "period", "url", "sha256"])
def test_source_identity_conflicts_fail_instead_of_selecting_a_version(field):
    doc = deepcopy(BODY["document"])
    conflicting = deepcopy(BODY["sources"]["D1"]["document"])
    catalog = deepcopy(doc)
    catalog[field] = conflicting[field] if conflicting[field] != doc[field] else "conflict"
    with pytest.raises(EvidenceError):
        source_registry(doc, catalog={"D0": catalog})
    view = report_source_view(BODY | {"sources": {"D0": {"document": doc}}})
    assert view["sources"] == {} and view["error"]


def test_neighbor_and_cross_page_matches_link_actual_pages_not_claimed_page():
    registry = captured_registry()
    cite = REVIEW["report"]["risks"][2]["cites"][-1]
    assert citation_link(cite | {"page": 20}, registry)["pages"] == [21]
    assert citation_link(cite | {"page": 20}, registry)["url"].endswith("#page=21")
    # Boundary split of the same real continuous excerpt; no invented financial content.
    text = cite["quote"]
    split = len(text) // 2
    registry["D0"]["pages"] = {21: text[:split], 22: text[split:]}
    assert quote_match(cite, registry) == [21, 22]
    registry["D0"]["pages"] = {20: text[:split], 22: text[split:]}
    assert quote_match(cite, registry) is None  # Never bridge an unread missing page.


def test_legacy_manifest_links_pdf_without_fabricated_page_verification():
    view = report_source_view(BODY)
    cite = REVIEW["report"]["risks"][2]["cites"][-1]
    link = citation_link(cite, view["sources"])
    assert link["url"] == BODY["document"]["url"] and link["pages"] == []
    html = ENV.get_template("_macros.html").module.cites({"cites": [cite]}, {}, view["sources"])
    assert "匹配页未核定" in html and "#page=" not in html
    full = ENV.get_template("_macros.html").module.cites({"cites": [cite | {"page": 20}]}, {}, captured_registry())
    assert "匹配第 21 页" in full and "#page=21" in full


def issue():
    # Actual 10/23 criticism, with a real captured same-year inventory row. NOT task60 or a semantic endorsement.
    return REVIEW["problems"][0] | {"where": "missing", "type": "omission",
                                    "importance": REVIEW["problems"][0]["problem"],
                                    "changes_conclusion": True,
                                    "evidence": [{"ref": "T.inventory", "period": "2025-12-31"}]}


def historical_issues():
    return [issue() | {"id": "I1", "status": "unresolved"}]


@pytest.mark.parametrize("broken", [
    None, {}, {"issues": []}, {"version": 1}, [],
    {"version": 1, "draft_sha256": "a" * 64, "material_sha256": "b" * 64,
     "issues": [], "resolutions": [], "risk_resolutions": []},
])
def test_invalid_or_empty_review_is_not_legal_empty_issues(broken):
    validator = VALIDATORS["review_submit"]
    assert not validator.is_valid(broken)
    assert not validator.is_valid(memos.APPROVE | {"agree": 1})
    assert not validator.is_valid(memos.APPROVE | {"issues": [{}]})
    assert validator.is_valid(memos.APPROVE)


def test_resolution_omits_legacy_hashes_while_historical_audit_stays_readable():
    historical = {"issues": [issue() | {"status": "resolved"}], "rounds": [{}]}
    historical["issues"][0] |= {"material_sha256": "a" * 64, "reviewed_draft_sha256": "b" * 64,
                                "reviewed_material_sha256": "c" * 64}
    historical["rounds"][0] |= {"draft_sha256": "b" * 64, "material_sha256": "a" * 64}
    diag = service.diagnostics("done", {"review_audit": historical})
    assert diag["review_audit"]["issues"][0]["reviewed_material_sha256"] == "c" * 64
    assert diag["review_audit"]["rounds"][0]["material_sha256"] == "a" * 64


def test_interrupted_repair_keeps_unresolved_opinion_and_safe_stage_in_api_and_page():
    pending = historical_issues()
    failure = {"stage": "repair", "category": "model_error", "message": "研究阶段未能完成"}
    diagnostics = service.diagnostics("failed", {"failure": failure, "review_audit": {"issues": pending}}, report_available=False)
    assert diagnostics["failure"] == failure and diagnostics["problems"] == pending
    html = ENV.get_template("run.html").render(run={"status": "failed", "code": BODY["code"], "error": failure["message"]},
                diagnostics=diagnostics, steps={"repair": "按复核意见修改"}, csrf="", mode={"input_mode": "blind"},
                retry={"label": "重新运行这次研究", "note": None})
    assert "按复核意见修改" in html and "中断前仍未解决" in html and "不会自动重试" in html


def test_manifest_merge_still_rejects_source_identity_and_page_conflicts():
    material = {"doc": BODY["document"], "extra": {"sources": {"D1": {
        "document": BODY["document"], "pages": {}}}}}
    assert report_source_view(BODY, material)["error"]
    body = deepcopy(BODY)
    body["sources"]["D1"]["pages"] = {23: REVIEW["report"]["risks"][0]["cites"][-1]["quote"]}
    material["extra"]["sources"]["D1"] = {"document": body["sources"]["D1"]["document"],
                                             "pages": {23: MATERIAL.pages[9]}}
    assert report_source_view(body, material)["error"]


def test_own_failure_reason_reaches_the_run_instead_of_a_generic_notice(tmp_path, monkeypatch):
    from a_share_research import research
    conn = db.migrate_database(tmp_path / "isolated.db")
    run = db.create_run(conn, BODY["code"])

    def gather(code):
        raise ResearchError("未找到该公司的最新定期报告")

    monkeypatch.setattr(research, "gather", gather)
    research.execute(conn, run)
    row = conn.execute("SELECT error, identity FROM runs WHERE id=?", (run,)).fetchone()
    assert row["error"] == "未找到该公司的最新定期报告"
    assert json.loads(row["identity"])["failure"]["category"] == "source_input"
    assert conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0] == 0
    conn.close()


def test_provider_text_wrapped_in_source_error_stays_out_of_the_run(tmp_path, monkeypatch):
    from a_share_research import research, sources
    conn = db.migrate_database(tmp_path / "isolated.db")
    run = db.create_run(conn, BODY["code"])
    provider = "TuShare fina_indicator: upstream detail"  # The wrapping format sources.py uses for provider errors.

    def gather(code):
        raise sources.SourceError(provider)
    monkeypatch.setattr(research, "gather", gather)
    research.execute(conn, run)
    row = conn.execute("SELECT error FROM runs WHERE id=?", (run,)).fetchone()
    assert row["error"] == "来源输入未能完成，请核对已保存资料。" and "upstream" not in row["error"]
    conn.close()


def elided_page():
    # Two real, separated excerpts of one captured Moutai page; no text is invented.
    page, text = next(iter(MATERIAL.pages.items()))
    squashed = re.sub(r"\s+", "", text)
    third = len(squashed) // 3
    return page, squashed[:third], squashed[-third:]


def test_elided_excerpts_match_in_order_and_fabricated_joins_do_not():
    registry = MATERIAL.source_registry()
    page, head, tail = elided_page()
    cite = {"page": page, "quote": head + "……" + tail}
    assert quote_match(cite, registry) == [page]
    assert citation_errors([cite], registry, MATERIAL.table) == []
    assert quote_match(cite | {"quote": head + "..." + tail}, registry) == [page]
    # Mutations: wrong order, a fragment absent from the page, a fragment too short to locate.
    for quote in (tail + "……" + head, head + "……营业收入增长百分之九十", head + "……" + tail[:3]):
        assert quote_match(cite | {"quote": quote}, registry) is None
        assert "找不到引文" in citation_errors([cite | {"quote": quote}], registry, MATERIAL.table)[0]
    # Elision never bridges an unread page.
    registry["D0"]["pages"] = {page - 1: head, page + 1: tail}
    registry["D0"]["raw_pages"] = {}
    assert quote_match(cite, registry) is None
