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
from a_share_research import service, db, evidence
from support.reports import MATERIAL, SALES, load_material, report
from support.templates import ENV
from support.continuation import load

PROTOCOL = "synthetic-private-debug-content"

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


def test_real_peer_identity_is_allowed_but_false_explicit_identity_is_rejected():
    # Same actual excerpt added as a supplementary source while base is the real Moutai fixture.
    peer = captured_registry()["D1"]
    registry = source_registry(MATERIAL.doc.info(), MATERIAL.pages, sources={"D1": peer})
    cite = REVIEW["report"]["risks"][0]["cites"][-1]
    assert citation_errors([cite], registry, MATERIAL.table) == []
    assert citation_errors([cite | {"source_code": MATERIAL.code}], registry, MATERIAL.table)
    assert citation_errors([cite | {"page": 1}], registry, MATERIAL.table)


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


def test_quote_match_reuses_compact_page_text_without_mutating_sources():
    registry = captured_registry()
    cite = REVIEW["report"]["risks"][2]["cites"][-1]
    original = json.dumps(registry, ensure_ascii=False)
    assert quote_match(cite, registry) == [cite["page"]]
    before = evidence._compact_page.cache_info()
    assert quote_match(cite, registry) == [cite["page"]]
    after = evidence._compact_page.cache_info()
    assert after.hits > before.hits and after.misses == before.misses
    assert json.dumps(registry, ensure_ascii=False) == original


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


def test_malformed_citation_fields_are_blocked_without_crashing_or_becoming_facts():
    for cite in ({"ref": []}, {"source": [], "page": 9, "quote": SALES["quote"]},
                 {"ref": "T.op_cash", "period": []}, {"ref": "T.op_cash", "quote": SALES["quote"]}):
        assert citation_errors([cite], MATERIAL.source_registry(), MATERIAL.table)
        assert check(report(body=[{"text": SALES["quote"], "cites": [cite]}]), MATERIAL)


def test_old_actual_43_opinions_remain_unresolved_unknown_not_silent_pass():
    diagnostics = service.diagnostics("failed", FAILURE)
    assert diagnostics["failure"] is None and diagnostics["stop_reasons"] == []
    assert "issue_states" not in diagnostics
    assert diagnostics["problems"] == FAILURE["problems"]  # Don't infer causality from old budget text.


def test_interrupted_repair_keeps_unresolved_opinion_and_safe_stage_in_api_and_page():
    pending = historical_issues()
    failure = {"stage": "repair", "category": "model_error", "message": "研究阶段未能完成"}
    diagnostics = service.diagnostics("failed", {"failure": failure, "review_audit": {"issues": pending}}, report_available=False)
    assert diagnostics["failure"] == failure and diagnostics["problems"] == pending
    html = ENV.get_template("run.html").render(run={"status": "failed", "code": BODY["code"], "error": failure["message"]},
                diagnostics=diagnostics, steps={"repair": "按复核意见修改"}, csrf="", request_id="local",
                retry={"label": "重新运行这次研究", "note": None})
    assert "按复核意见修改" in html and "中断前仍未解决" in html and "不会自动重试" in html


@pytest.mark.parametrize("step,expected_desc", [
    ("gather", "正在获取披露原文与财务数据"),
    ("author", "正在检索披露原文、同业对比、执行程序计算并撰写或修正报告"),
    ("review", "正在启动独立复核员"),
    ("explore", "正在检索披露原文、同业对比并执行程序计算"),
    ("compose", "正在组织事实、反证与结构化预测"),
    ("repair", "正在根据复核员的意见进行补充取证与修正"),
])
def test_run_progress_bar_uses_three_steps_and_maps_historical_steps(web, step, expected_desc):
    html = ENV.get_template("run.html").render(
        run={"status": "running", "code": BODY["code"], "name": "东方电缆", "step": step},
        steps=web.STEPS, elapsed=65, ahead=0, diagnostics=None, csrf="",
        request_id="local", retry={"label": "重新运行", "note": None},
    )
    assert "取资料" in html and "取证与撰写" in html and "独立复核" in html
    assert "撰写报告" not in html
    assert expected_desc in html


def test_interrupted_task_metadata_does_not_rehash_or_modify_evidence(tmp_path):
    pending = historical_issues()
    conn = db.migrate_database(tmp_path / "isolated.db")
    run = db.create_run(conn, BODY["code"], status="failed")
    material = MATERIAL.snapshot()
    # Lifecycle-only field mutation over captured material, not a real model failure or a report43 replay.
    db.save_material(conn, run, material)
    db.update_run(conn, run, identity=json.dumps({"failure": {"stage": "repair", "category": "model_error"},
                                                 "review_audit": {"issues": pending}}))
    view = service.run_view(conn, run_id=run)
    assert view["diagnostics"]["failure"] == {"stage": "repair", "category": "model_error"}
    assert view["diagnostics"]["problems"] == pending
    saved = json.loads(conn.execute("SELECT material FROM runs WHERE id=?", (run,)).fetchone()[0])
    assert saved == json.loads(json.dumps(material))
    assert load_material(saved).snapshot() == material and "sha256" not in material
    assert conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0] == 0
    conn.close()


def test_full_evidence_projection_preserves_raw_text_for_api_consumers():
    registry = MATERIAL.source_registry()
    assert projection(registry, raw=True)["D0"]["raw_pages"] == MATERIAL.raw_pages
    assert "raw_pages" not in projection(registry)["D0"]  # Don't duplicate text in every model prompt.


def test_report_and_material_source_id_conflict_is_visible_not_silently_overridden():
    # A deliberately mismatched pair of two actual captured companies must never borrow a source URL.
    view = report_source_view(BODY, MATERIAL.snapshot()["data"])
    assert view["error"] and view["sources"] == {}


@pytest.mark.parametrize("snapshot_sources", [{}, {"D1": {"document": {}, "pages": {}}}])
def test_partial_material_retains_report_manifest_without_inventing_page_text(snapshot_sources):
    material = {"doc": {}, "extra": {"sources": snapshot_sources}}
    before = deepcopy((BODY, material))
    view = report_source_view(BODY, material)
    assert not view["error"]
    assert set(view["sources"]) == {"D0", *BODY["sources"]}
    for source_id in BODY["sources"]:
        original = BODY["sources"][source_id]
        saved = view["sources"][source_id]
        assert saved["document"] == original["document"]
        assert saved["read_pages"] == original["pages"]
        assert saved["pages"] == {} and saved["raw_pages"] == {}
    cite = REVIEW["report"]["risks"][0]["cites"][-1]
    link = citation_link(cite, view["sources"])
    assert link["url"] == BODY["sources"]["D1"]["document"]["url"] and not link["pages"]
    html = ENV.get_template("_macros.html").module.cites({"cites": [cite]}, {}, view["sources"])
    assert "匹配页未核定" in html
    assert (BODY, material) == before


def test_manifest_merge_still_rejects_source_identity_and_page_conflicts():
    material = {"doc": BODY["document"], "extra": {"sources": {"D1": {
        "document": BODY["document"], "pages": {}}}}}
    assert report_source_view(BODY, material)["error"]
    body = deepcopy(BODY)
    body["sources"]["D1"]["pages"] = {23: REVIEW["report"]["risks"][0]["cites"][-1]["quote"]}
    material["extra"]["sources"]["D1"] = {"document": body["sources"]["D1"]["document"],
                                             "pages": {23: MATERIAL.pages[9]}}
    assert report_source_view(body, material)["error"]


def test_unknown_reviewer_fields_never_enter_stored_or_public_audit():
    finding = {"text": "问题", "evidence": "[T.inventory]"}
    for payload in (memos.APPROVE | {"prompt": PROTOCOL}, memos.APPROVE | {"issues": [finding | {"debug": PROTOCOL}]}):
        assert not VALIDATORS["review_submit"].is_valid(payload)
    audit = {"version": "memo", "binding": {"prompt": PROTOCOL, "draft_seq": 1, "completed": True},
             "rounds": [{"agree": False, "critique": "有争议", "debug": PROTOCOL, "issues": [
                 finding | {"prompt": PROTOCOL, "cites": [{"ref": "T.inventory", "debug": PROTOCOL}]}]}]}
    public = service.diagnostics("done", {"review_audit": audit})
    assert PROTOCOL not in json.dumps(public, ensure_ascii=False)
    assert public["review_audit"]["issues"][0] == finding | {"cites": [{"ref": "T.inventory"}]}
    assert public["review_binding"] == {"draft_seq": 1, "completed": True}
    legacy = {"issues": [issue() | {"status": "dismissed", "resolution": {"status": "dismissed"}}], "rounds": [{}]}
    legacy["prompt"] = PROTOCOL
    legacy["rounds"][0]["prompt"] = PROTOCOL
    legacy["issues"][0]["resolution"]["debug"] = PROTOCOL
    public = service.diagnostics("done", {"review_audit": legacy})
    assert PROTOCOL not in json.dumps(public, ensure_ascii=False)
    assert legacy["prompt"] == PROTOCOL
    assert public["review_audit"]["issues"][0]["status"] == "dismissed"


def test_diagnostics_falls_back_to_sanitized_issues_only_when_problems_are_absent():
    # Captured criticism plus malformed historical entries and a field outside the public allowlist.
    finding = issue() | {"status": "unresolved"}
    body = {"review_audit": {"issues": [None, finding | {"debug": PROTOCOL}]}}
    public = service.diagnostics("failed", body)
    assert public["problems"] == public["review_audit"]["issues"] == [finding]
    assert service.diagnostics("failed", body | {"problems": []})["problems"] == []


def test_full_api_keeps_report_sources_when_old_material_has_no_supplements(tmp_path):
    conn = db.migrate_database(tmp_path / "sources.db")
    load(conn)
    row = conn.execute("SELECT run_id, body FROM reports WHERE id=37").fetchone()
    body = json.loads(row["body"])
    # Metadata-presence boundary over the actual capture, not a complete replay snapshot.
    db.update_run(conn, row["run_id"], material=json.dumps({"data": {"extra": {"sources": {}}}}))
    changes = conn.total_changes
    view = service.report_view(conn, 37)
    for source_id, saved in body["sources"].items():
        source = view["evidence"]["sources"][source_id]
        assert source["document"] == saved["document"]
        assert source["read_pages"] == saved["pages"] and source["pages"] == {}
    assert view["evidence"]["source_error"] is None
    assert conn.execute("SELECT body FROM reports WHERE id=37").fetchone()[0] == row["body"]
    assert conn.total_changes == changes
    conn.close()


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


def test_unmatched_citation_errors_say_what_to_fix():
    registry = MATERIAL.source_registry()
    errors = citation_errors([{"page": "5", "quote": SALES["quote"]}, {"source": "D9", "page": 1, "quote": SALES["quote"]}],
                             registry, MATERIAL.table)
    assert "整数 page" in errors[0] and "D9 未读取" in errors[1]


# TuShare's gateway body as captured from api.waditu.com on 2026-11-18 during its outage.
TUSHARE_502 = ("<html>\r\n<head><title>502 Bad Gateway</title></head>\r\n<body>\r\n"
               "<center><h1>502 Bad Gateway</h1></center>\r\n<hr><center>nginx/1.26.1</center>\r\n</body>\r\n</html>\r\n")


def _tushare_response(status, text):
    import httpx
    return httpx.Response(status, content=text.encode())


def test_tushare_http_error_names_the_status_instead_of_an_empty_frame(tmp_path, monkeypatch):
    import httpx
    from a_share_research import research
    monkeypatch.setenv("TUSHARE_TOKEN", "captured-response-only")
    monkeypatch.setenv("TUSHARE_CACHE", "0")
    monkeypatch.setattr(httpx.Client, "post", lambda *a, **k: _tushare_response(502, TUSHARE_502))

    conn = db.migrate_database(tmp_path / "isolated.db")
    run = db.create_run(conn, "601600")
    research.execute(conn, run)
    row = conn.execute("SELECT error, identity FROM runs WHERE id=?", (run,)).fetchone()
    assert row["error"] == "TuShare fina_indicator 返回 HTTP 502，上游暂不可用，请稍后重试"
    assert json.loads(row["identity"])["failure"] | {} == {
        "stage": "gather", "category": "source_input", "message": row["error"]}
    conn.close()


def test_checked_tushare_client_keeps_sdk_decoding(monkeypatch):
    import httpx
    from a_share_research.core.providers.tushare_common import checked_client
    calls = []

    def post(client, url, json, timeout):
        calls.append((url, json, timeout))
        body = '{"code": 0, "msg": "", "data": {"fields": ["ts_code", "end_date"], "items": [["601600.SH", "20250930"]]}}'
        return _tushare_response(200, body)
    pro = checked_client("captured-response-only", limiter=None)
    monkeypatch.setattr(httpx.Client, "post", post)
    frame = pro.fina_indicator(ts_code="601600.SH", fields="ts_code,end_date")
    assert frame.to_dict("records") == [{"ts_code": "601600.SH", "end_date": "20250930"}]
    url, payload, timeout = calls[0]
    assert url == "http://api.waditu.com/dataapi/fina_indicator" and timeout == 30
    assert payload["token"] == "captured-response-only" and payload["params"]["ts_code"] == "601600.SH"
    rate_limited = '{"code": 40203, "msg": "抱歉，您每分钟最多访问该接口200次", "data": null}'
    monkeypatch.setattr(httpx.Client, "post", lambda *a, **k: _tushare_response(200, rate_limited))
    with pytest.raises(Exception, match="每分钟最多访问"):
        pro.fina_indicator(ts_code="601600.SH")
