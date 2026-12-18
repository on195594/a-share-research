"""Research MCP over the wire, using the unmodified production snapshot for 600519 run 7."""

import asyncio
import gzip
import json
from contextlib import asynccontextmanager
from copy import deepcopy
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from mcp import ClientSession, types
from mcp.shared.exceptions import MCPError
from mcp.shared.memory import create_client_server_memory_streams

from a_share_research import db, research_mcp, valuation
from a_share_research.core.json_schema import strict_tool_schema
from a_share_research.drafts import open_questions, program_valuation
from a_share_research.evidence import EvidenceError
from a_share_research.gate import digest
from a_share_research.prompts import render_prompt
from a_share_research.research_mcp import ModelError, ResearchSession
from a_share_research.reviewing import ReviewLedger
from support.reports import load_material, report
from support.valuation import STORED, material as company_material, with_probabilities

PROTOCOL = render_prompt("protocol.j2")

pytestmark = pytest.mark.anyio

# From prepare-4881924-20261117-180142/original/app.db. The v1 snapshot contains
# the annual report pages and TuShare rows only, without requests or account data.
SNAPSHOT = Path(__file__).parent / "data/600519-frozen-run-7.json.gz"
EVIDENCE_TOOLS = {
    "industry_trend", "macro", "commodities", "commodity", "research_methods", "announcements",
    "peers", "disclosures", "read_disclosure", "financials", "valuation", "calculate",
}
CONTROL_TOOLS = {"revise_draft", "submit_draft", "review_decide", "record_call"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


def bind(conn):
    snapshot = json.loads(gzip.decompress(SNAPSHOT.read_bytes()))
    material = load_material(snapshot)
    run_id = db.create_run(conn, material.code, status="running")
    db.save_material(conn, run_id, snapshot)
    return ResearchSession(conn, run_id, material, ReviewLedger())


def saved_material(conn, run_id):
    raw = conn.execute("SELECT material FROM runs WHERE id=?", (run_id,)).fetchone()[0]
    return load_material(json.loads(raw))


@asynccontextmanager
async def connected(session):
    async with create_client_server_memory_streams() as (client_io, server_io):
        server = asyncio.create_task(session.serve(*server_io))
        try:
            async with ClientSession(*client_io, read_timeout_seconds=5) as client:
                await client.initialize()
                yield client
        finally:
            await client_io[1].aclose()
            await server


def draft():
    data = report(gaps=[])
    # The captured annual-report excerpts belong to the primary document.
    for section in ("risks", "business", "financial"):
        for item in data[section]:
            for cite in item["cites"]:
                if "quote" in cite:
                    cite["source"] = "D0"
    data["valuation"] = with_probabilities(next(r["valuation"] for r in STORED if r["code"] == "600519.SH"))
    data["valuation"]["rationale"] = data["financial"]
    # This snapshot already contains the interim filing, so its next period is Q3.
    data["checkpoints"][0]["forecast"]["period"] = data["stance"]["add_trigger"]["period"] = "2026-09-30"
    return data


def test_control_schemas_validate_and_keep_optional_fields_non_nullable():
    for tool in research_mcp.CONTROL_TOOLS:
        Draft202012Validator.check_schema(tool.input_schema)
        if tool.name not in ("record_call", "classify_result"):  # runner plumbing, never shown to the model
            assert '"null"' not in json.dumps(tool.input_schema)


def test_source_dispositions_in_strict_draft_schemas():
    schema = research_mcp.VALIDATORS["submit_draft"].schema["properties"]["draft"]
    assert schema == strict_tool_schema(research_mcp.DraftInput, omit_optional_nulls=True)
    validator = Draft202012Validator(schema["properties"]["sources"])
    doc = {"id": "D0", "url": json.loads(gzip.decompress(SNAPSHOT.read_bytes()))["data"]["doc"]["url"]}
    for source in (doc, *(doc | {"disposition": d} for d in ("included", "immaterial", "unable"))):
        assert validator.is_valid([source])
    for invalid in ({"disposition": None}, {"disposition": "complete"}, {"private": "x"}):
        assert not validator.is_valid([doc | invalid])


def test_unpriced_draft_and_prior_status_accept_uncited_open_items():
    good = draft()
    prior = [{"ref": "risks[0]", "status": "无法判断", "text": "尚缺财务公司存款变动的拆解。"},
             {"ref": "checkpoints[0]", "status": "未到期", "text": "等待下一期经营现金流披露。", "cites": []}]
    research_mcp.VALIDATORS["submit_draft"].validate({
        "draft": good | {"valuation": report()["valuation"], "prior_status": prior},
    })


async def test_author_system_and_tool_declarations_match_across_captured_companies(scan_db):
    moutai = bind(scan_db)
    other = company_material()
    assert other.code != moutai.material.code
    run_id = db.create_run(scan_db, other.code, status="running")
    prefixes = []
    for run in (moutai, ResearchSession(scan_db, run_id, other, ReviewLedger())):
        async with connected(run) as client:
            resource = await client.read_resource("research://run/context")
            ctx = json.loads(resource.contents[0].text)
            stage = ctx["stage_tools"]["author"]
            tools = [t.model_dump_json(by_alias=True, exclude_none=True) for t in (await client.list_tools()).tools
                     if t.name in [stage["submit"], stage["revise"], *stage["evidence"]]]
            prefixes.append((ctx["system_prompt"], tools))
    assert prefixes[0] == prefixes[1]


@pytest.mark.parametrize("years", [0.01, 1e-10])
async def test_out_of_range_calculation_is_correctable(scan_db, years):
    run = bind(scan_db)
    args = dict(label="年化回报", operation="annual_return", holding_years=years,
                left=dict(assumption="终值", value=2, unit="元"), right=dict(assumption="买入", value=1, unit="元"))
    async with connected(run) as client:
        bad = await client.call_tool("calculate", args)
        assert bad.is_error and "数值范围" in bad.structured_content["result"]["error"]
        fixed = await client.call_tool("calculate", args | {"holding_years": 1})
        assert fixed.structured_content["result"]["values"] == {"result": "100.00"}
    assert not run.failure and not run.material.extra["gaps"]


async def test_discovery_calculation_and_failed_cache_unlock(scan_db):
    run = bind(scan_db)
    args = {"label": "经营现金流差额", "operation": "difference",
            "left": {"ref": "T.op_cash", "period": "2025-12-31"},
            "right": {"ref": "T.op_cash", "period": "2024-12-31"}}
    dependent = {"label": "现金流差额占营收", "operation": "ratio_pct",
                 "left": {"ref": "C.2"}, "right": {"ref": "T.revenue", "period": "2025-12-31"}}

    async with connected(run) as client:
        resources = (await client.list_resources()).resources
        assert [str(resource.uri) for resource in resources] == ["research://run/context"]
        context = json.loads((await client.read_resource(resources[0].uri)).contents[0].text)
        assert context["run_id"] == run.run_id and context["material_block"] == run.material.prompt_block()
        assert "compute_tools" not in context
        assert context["stage_tools"] == {
            "author": {"evidence": sorted(EVIDENCE_TOOLS), "submit": "submit_draft", "revise": "revise_draft"},
            "review": {"evidence": [], "submit": "review_decide"},
        }
        listing = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert listing.keys() == EVIDENCE_TOOLS | CONTROL_TOOLS
        assert "runner-only" in listing["record_call"].description.lower()
        assert PROTOCOL not in listing["review_decide"].description
        malformed = await client.call_tool("read_disclosure", {"source": "D0", "page": "9"})
        assert malformed.is_error and "$.page" in malformed.structured_content["result"]["error"]
        first = await client.call_tool("calculate", args)
        assert not first.is_error
        assert first.structured_content["result"]["values"] == {"result": "-309.42"}
        for _ in range(2):
            failure = await client.call_tool("calculate", dependent)
            assert failure.is_error and "C.2" in failure.content[0].text
        same_value = await client.call_tool("calculate", args | {"label": "现金流差额"})
        assert same_value.structured_content["result"]["id"] == "C.2"
        ratio = await client.call_tool("calculate", dependent)
        assert not ratio.is_error
        assert ratio.structured_content["result"]["values"] == {"result": "-17.98"}

    saved = saved_material(scan_db, run.run_id)
    assert saved.table[-1] == ratio.structured_content["result"]
    assert [t["error"] for t in saved.extra["tools"]] == [False, True, False, False]
    assert not saved.extra["gaps"]
    assert "failure" not in saved.extra and run.failure is None


async def test_revise_draft_errors_preserve_raw_draft_and_fix_mechanical_rejection(scan_db):
    run = bind(scan_db)
    good = draft()
    bad = deepcopy(good)
    bad["summary"] = good["summary"].replace("1720.54", "9120.54")
    expected_val = valuation.program_summary(good["valuation"], run.material.table, run.material.market_date)
    before_snapshot = deepcopy(run.material.snapshot())
    assert expected_val and "hurdle_price" in expected_val

    async with connected(run) as client:
        # 1) Calling revise_draft before any submit_draft returns a self-correctable error without mutating state.
        no_prior = await client.call_tool("revise_draft", {
            "edits": [{"op": "replace", "path": "/summary", "value": good["summary"]}],
        })
        assert no_prior.is_error and "submit_draft" in no_prior.structured_content["error"]
        assert run.draft is None and run._raw_draft is None and run.problems == []
        assert run.stage == "author" and not run.ledger.rounds

        # 2) Mechanical rejection saves the raw draft so revise_draft can patch it.
        submitted_bad = await client.call_tool("submit_draft", {"draft": bad})
        assert not submitted_bad.is_error
        rejected = submitted_bad.structured_content
        assert rejected["status"] == "rejected" and rejected["stage"] == "check"
        assert rejected["pending_issues"] == [] and rejected["program_valuation"] == expected_val
        assert any(p["where"] == "summary" and "9120.54" in p["problem"] for p in rejected["problems"])
        assert run.stage == "author" and not run.ledger.rounds
        saved_problems = list(run.problems)
        saved_draft = deepcopy(run.draft)
        assert run._raw_draft == bad

        # 3) Disallowed op, invalid path, and post-patch schema errors all report the failing edits index
        #    and leave the saved draft and problems untouched.
        for edits, fragments in [
            ([{"op": "replace", "path": "/summary", "value": good["summary"]},
              {"op": "move", "from": "/summary", "path": "/verdict"}],
             ("edits[1]",)),
            ([{"op": "replace", "path": "/summary", "value": good["summary"]},
              {"op": "test", "path": "/verdict", "value": good["verdict"]}],
             ("edits[1]", "op")),
            ([{"op": "replace", "path": "/summary", "value": good["summary"]},
              {"op": "replace", "path": "/risks/9/text", "value": "越界"}],
             ("edits[1]", "/risks/9/text")),
            ([{"op": "replace", "path": "/missing_parent/x", "value": 1}],
             ("edits[0]", "/missing_parent/x")),
            ([{"op": "remove", "path": "/nonexistent"}],
             ("edits[0]", "/nonexistent")),
            ([{"op": "replace", "path": "summary", "value": good["summary"]}],
             ("edits[0]", "summary")),
            ([{"op": "add", "path": "/summary"}],
             ("edits[0]",)),
            ([{"op": "remove", "path": "/gaps"}],
             ("$.draft", "'gaps'")),
            ([{"op": "replace", "path": "/summary", "value": good["summary"]},
              {"op": "replace", "path": "/verdict", "value": ""}],
             ("$.draft.verdict",)),
            ([{"op": "remove", "path": "/verdict"}],
             ("$.draft", "'verdict'")),
            ([{"op": "add", "path": "/risks/-",
               "value": {"text": "新增风险", "cites": [{"source": "D0", "page": "9", "quote": "摘录"}]}}],
             ("$.draft.risks[1].cites[0].page", "integer")),
            ([{"op": "remove", "path": "/valuation/payout_pct"}],
             ("$.draft.valuation", "'payout_pct'")),
        ]:
            err = await client.call_tool("revise_draft", {"edits": edits})
            assert err.is_error, edits
            msg = err.structured_content["error"]
            assert all(fragment in msg for fragment in fragments), (edits, msg)
            assert repr(good["valuation"]["rationale"]) not in msg
            assert run.draft == saved_draft and run._raw_draft == bad
            assert run.problems == saved_problems and run.stage == "author" and not run.ledger.rounds

        # 4) Patching the bad summary and appending/removing via JSON Pointer fixes the mechanical error and enters review.
        fixed = await client.call_tool("revise_draft", {
            "edits": [
                {"op": "replace", "path": "/summary", "value": good["summary"]},
                {"op": "add", "path": "/gaps/-", "value": "临时缺口"},
                {"op": "remove", "path": "/gaps/0"},
            ],
        })
        assert not fixed.is_error
        assert fixed.structured_content["status"] == "review"
        assert run.stage == "review" and run.draft == good and run._raw_draft == good
        assert digest(good) not in fixed.structured_content["prompt"]
        assert "draft_sha256" not in fixed.structured_content["prompt"]
        assert "material_sha256" not in fixed.structured_content["prompt"]
        assert run.material.snapshot() == before_snapshot and "sha256" not in before_snapshot


@pytest.mark.parametrize("defect", ["extra_hash", "issue_location"])
async def test_same_session_mechanical_review_rebuttal_and_approval_flow(scan_db, defect):
    run = bind(scan_db)
    good = draft()
    before_snapshot = deepcopy(run.material.snapshot())
    prices_text = program_valuation(good, run.material)
    prices_summary = valuation.program_summary(good["valuation"], run.material.table, run.material.market_date)
    assert "hurdle_price" in prices_text and prices_summary

    decision = {"version": 1, "issues": [], "resolutions": [], "risk_resolutions": []}
    question = {"type": "question", "where": "missing", "problem": "下一期经营现金流能否恢复？",
                "importance": "关系到现金转化判断。", "changes_conclusion": True, "evidence": []}

    async with connected(run) as client:
        # 1) Mechanical problem returns rejected in author stage without waking review.
        bad = good | {"summary": good["summary"].replace("1720.54", "9120.54")}
        submission = await client.call_tool("submit_draft", {"draft": bad})
        assert not submission.is_error and submission.structured_content["status"] == "rejected"
        assert submission.structured_content["stage"] == "check"
        assert any(p["where"] == "summary" and "9120.54" in p["problem"] for p in run.problems)
        assert run.stage == "author" and not run.ledger.rounds

        # 2) Patching the bad summary via revise_draft enters isolated review.
        submitted = await client.call_tool("revise_draft", {
            "edits": [{"op": "replace", "path": "/summary", "value": good["summary"]}],
        })
        review = submitted.structured_content
        assert review.keys() == {"status", "system_prompt", "prompt"} and review["status"] == "review"
        assert PROTOCOL in review["system_prompt"] and prices_text in review["prompt"]
        assert digest(good) not in review["prompt"]
        assert "draft_sha256" not in review["prompt"] and "material_sha256" not in review["prompt"]
        assert run.stage == "review"

        # 3) Malformed review_decide responses are rejected without mutating the ledger.
        for broken in ({}, {"version": 1}, {"issues": []}, decision | {"version": 1.0},
                       decision | {"resolutions": [{"id": "issue-1", "status": "done", "reason": "理由"}]},
                       decision | {"issues": [question | {"id": "issue-1"}]}):
            invalid = await client.call_tool("review_decide", broken)
            assert invalid.is_error and not run.ledger.rounds and run.draft == good and run.stage == "review"

        if defect == "extra_hash":
            invalid = decision | {"draft_sha256": digest(good), "material_sha256": "0" * 64}
        else:
            invalid = decision | {"issues": [{"type": "question", "where": "risks[0] / risks[1]",
                                               "problem": "现金流是否持续下降？", "importance": "影响结论", "changes_conclusion": True, "evidence": []}]}
        rejected_rev = await client.call_tool("review_decide", invalid)
        assert rejected_rev.is_error and not run.ledger.rounds
        if defect == "issue_location":
            assert "issues[0]" in rejected_rev.content[0].text

        # 4) Review rejects with a question; session returns to author and protects original risks.
        reviewed = await client.call_tool("review_decide", decision | {"issues": [question]})
        assert not reviewed.is_error
        assert "draft_sha256" not in json.dumps(reviewed.structured_content)
        assert reviewed.structured_content == {
            "status": "rejected", "stage": "review",
            "problems": [{k: v for k, v in p.items() if k != "draft_sha256"} for p in run.problems],
            "program_valuation": prices_summary,
        }
        assert run.stage == "author"
        assert scan_db.execute("SELECT step FROM runs WHERE id=?", (run.run_id,)).fetchone()[0] == "author"

        # 5) Malformed rebuttals (schema and semantic) are rejected by both submit_draft and revise_draft.
        issue_id = run.ledger.pending()[0]["id"]
        risk = good["risks"][0]
        revised = risk | {"text": risk["text"] + "是否持续仍需下一期披露。"}
        rebuttal = {"id": issue_id, "reason": "原稿已列出观察现金流恢复的检查点。", "evidence": risk["cites"]}
        binding = run.ledger.snapshot()
        for tool, base_args in (("submit_draft", {"draft": good}), ("revise_draft", {"edits": []})):
            for bad_rebuttals, path in [
                (rebuttal, "$.rebuttals"),
                ([rebuttal | {"status": "resolved"}], "$.rebuttals[0]"),
                ([rebuttal | {"evidence": []}], "$.rebuttals[0].evidence"),
                ([rebuttal | {"evidence": [risk["text"]]}], "$.rebuttals[0].evidence[0]"),
            ]:
                err = await client.call_tool(tool, base_args | {"rebuttals": bad_rebuttals})
                assert err.is_error and path in err.structured_content["error"]
                assert run.draft == good and run._raw_draft == good and run.stage == "author"
                assert run.ledger.snapshot() == binding

        for mutation in ("unknown", "duplicate", "empty_reason"):
            note = deepcopy(rebuttal)
            notes = [note]
            if mutation == "unknown":
                note["id"] = "unknown"
            elif mutation == "duplicate":
                notes = [note, deepcopy(note)]
            else:
                note["reason"] = "   "
            for tool, base_args in (("submit_draft", {"draft": good}), ("revise_draft", {"edits": []})):
                sub = await client.call_tool(tool, base_args | {"rebuttals": notes})
                assert not sub.is_error and sub.structured_content["status"] == "rejected"
                assert sub.structured_content["stage"] == "check"
                assert any(p["type"] == "rebuttal" for p in sub.structured_content["problems"])
                assert run.stage == "author"

        # 6) Valid revise_draft patch with modified risk and rebuttal goes back to review; raw draft excludes repair_rebuttals.
        updated_draft = deepcopy(good)
        updated_draft["risks"] = [revised]
        resubmitted = await client.call_tool("revise_draft", {
            "edits": [{"op": "replace", "path": "/risks/0/text", "value": revised["text"]}],
            "rebuttals": [rebuttal],
        })
        assert not resubmitted.is_error and resubmitted.structured_content["status"] == "review"
        assert run.draft["repair_rebuttals"] == [rebuttal]
        assert "repair_rebuttals" not in run._raw_draft and run._raw_draft == updated_draft
        risk_id, = run.ledger.risk_changes(run.draft)
        round2 = await client.call_tool("review_decide", decision | {
            "resolutions": [{"id": issue_id, "status": "unresolved", "reason": question["problem"]}],
            "risk_resolutions": [{"id": risk_id, "status": "retained", "targets": ["risks[0]"],
                                  "evidence": risk["cites"], "reason": revised["text"]}],
        })
        assert not round2.is_error and round2.structured_content["status"] == "rejected"
        assert [p["id"] for p in run.ledger.pending()] == [issue_id]

        # 7) Next revise_draft without rebuttals drops previous repair_rebuttals; review dismisses and completes.
        resubmitted2 = await client.call_tool("revise_draft", {"edits": []})
        assert not resubmitted2.is_error and resubmitted2.structured_content["status"] == "review"
        assert "repair_rebuttals" not in run.draft
        accepted = await client.call_tool("review_decide", decision | {
            "resolutions": [rebuttal | {"status": "dismissed"}],
            "risk_resolutions": [{"id": risk_id, "status": "retained", "targets": ["risks[0]"],
                                  "evidence": risk["cites"], "reason": revised["text"]}],
        })
        assert not accepted.is_error and accepted.structured_content["status"] == "complete"

    final, problems, reviewed_ok = run.finish()
    assert final == updated_draft and not problems and reviewed_ok is True
    audit = run.ledger.snapshot()
    assert all("material_sha256" not in i and "reviewed_material_sha256" not in i and "reviewed_draft_sha256" not in i
               for i in audit["issues"])
    assert saved_material(scan_db, run.run_id).snapshot() == before_snapshot


async def test_structurally_invalid_drafts_are_rejected_before_checking(scan_db):
    run = bind(scan_db)
    good = draft()
    business = good["business"][0]
    cite = business["cites"][0]
    val = good["valuation"]
    scenarios = val["scenarios"]
    low_probability = scenarios | {"保守": scenarios["保守"] | {"probability": 3}}
    unpriced = report()["valuation"]
    async with connected(run) as client:
        for change, expected in [
            ({"verdict": ""}, ("$.draft.verdict",)),
            ({"business": [business | {"cites": [cite | {"ref": "T.op_cash"}]}]},
             ("$.draft.business[0].cites[0]", "source、page、quote", "ref", "不可混用")),
            ({"business": [business | {"cites": [cite | {"page": "9"}]}]},
             ("$.draft.business[0].cites[0].page", "integer", "source、page、quote")),
            ({"valuation": val | {"scenarios": low_probability}},
             ("$.draft.valuation.scenarios['保守'].probability", "minimum of 5")),
            ({"valuation": {k: v for k, v in val.items() if k != "payout_pct"}},
             ("$.draft.valuation", "'payout_pct' is a required property", "三情景", "not_priced")),
            ({"valuation": {"not_priced": unpriced["not_priced"]}},
             ("$.draft.valuation", "'next_evidence' is a required property", "not_priced")),
            ({"valuation": val | unpriced}, ("$.draft.valuation", "三情景", "not_priced", "不可混用")),
        ]:
            reply = await client.call_tool("submit_draft", {"draft": good | change})
            assert reply.is_error
            message = reply.structured_content["error"]
            assert all(fragment in message for fragment in expected), message
            assert repr(val["rationale"]) not in message
            assert run.draft is None and run._raw_draft is None and run.stage == "author"


async def test_submitting_new_draft_after_approved_review_invalidates_reviewed_state(scan_db):
    good = draft()
    ok_decision = {"version": 1, "issues": [], "resolutions": [], "risk_resolutions": []}

    # 1) A new passing draft submitted after an approved review cannot inherit the earlier approval.
    run1 = bind(scan_db)
    async with connected(run1) as client:
        assert (await client.call_tool("submit_draft", {"draft": good})).structured_content["status"] == "review"
        assert (await client.call_tool("review_decide", ok_decision)).structured_content["status"] == "complete"
        assert (await client.call_tool("submit_draft", {"draft": good | {"gaps": ["补证"]}})).structured_content["status"] == "review"
    with pytest.raises(ValueError, match="独立复核"):
        run1.finish()

    # 2) A new mechanically failing draft submitted after an approved review is delivered as unreviewed.
    run2 = bind(scan_db)
    bad = good | {"summary": good["summary"].replace("1720.54", "9120.54")}
    async with connected(run2) as client:
        assert (await client.call_tool("submit_draft", {"draft": good})).structured_content["status"] == "review"
        assert (await client.call_tool("review_decide", ok_decision)).structured_content["status"] == "complete"
        rejected = await client.call_tool("submit_draft", {"draft": bad})
        assert rejected.structured_content["status"] == "rejected" and rejected.structured_content["stage"] == "check"
    final, problems, reviewed = run2.finish()
    assert final["summary"] == bad["summary"] and problems and reviewed is False


async def test_rejects_bad_arguments_before_download_and_caches_fetches(scan_db, monkeypatch):
    from a_share_research import sources

    run = bind(scan_db)
    calls = []
    doc = run.material.doc
    pages = [run.material.pages.get(i, "") for i in range(1, max(run.material.pages) + 1)]
    raw = [run.material.raw_pages.get(i, "") for i in range(1, len(pages) + 1)]
    doc.pages = doc.raw_pages = []
    before = run.material.source_registry()

    def download(candidate):
        calls.append(candidate.url)
        candidate.pages, candidate.raw_pages = pages, raw

    monkeypatch.setattr(sources, "fetch", download)
    async with connected(run) as client:
        for args in ({"page": 0}, {"page": 1.0}, {"count": 1.0}, {"query": "字" * 121}, {"source": "D99"}):
            rejected = await client.call_tool("read_disclosure", {"source": "D0"} | args)
            assert rejected.is_error
        for tool, args in [("announcements", {"code": "600519", "days": 1.0}),
                           ("industry_trend", {"code": "123456"}), ("macro", {"series": "pmi", "count": 1.0})]:
            rejected = await client.call_tool(tool, args)
            assert rejected.is_error
        assert not calls
        for _ in range(2):
            rejected = await client.call_tool("read_disclosure", {"source": "D0", "page": len(pages) + 1})
            assert rejected.is_error
        assert len(calls) == 1 and run.material.source_registry() == before
        good = await client.call_tool("read_disclosure", {"source": "D0", "page": 1, "count": 1, "query": "字" * 120})
        assert not good.is_error
        cached = await client.call_tool("read_disclosure", {"source": "D0", "page": len(pages) + 2})
        assert cached.is_error and len(calls) == 1
        assert not run.material.extra["gaps"]


@pytest.mark.parametrize("fault", ["bad_date", "internal"])
async def test_financial_normalization_at_tool_boundary(scan_db, monkeypatch, fault):
    import pandas as pd
    from a_share_research.core.providers import tushare_common, tushare_financials

    run = bind(scan_db)
    monkeypatch.setenv("TUSHARE_TOKEN", "fixture")
    frame = pd.DataFrame([dict(ts_code="002648.SZ", ann_date="20260324", end_date="20251231",
                               update_flag="1", profit_dedt=6291539606.92)])
    monkeypatch.setattr(tushare_common.TushareClient, "query", lambda *_a, **_kw: frame)
    if fault == "bad_date":
        frame.loc[0, "ann_date"] = "20260230"
        async with connected(run) as client:
            result = await client.call_tool("financials", {"code": "002648"})
            assert result.is_error and "SCHEMA_CHANGED" in result.content[0].text
            assert not (await client.call_tool("research_methods", {"query": "风险"})).is_error
        assert run.material.extra["gaps"] and not run.failure
    else:
        def broken(*args, **kwargs):
            raise TypeError("internal defect")

        monkeypatch.setattr(tushare_financials, "normalize_columns", broken)
        with pytest.raises(RuntimeError, match="研究服务执行失败"):
            async with connected(run) as client:
                with pytest.raises(MCPError):
                    await client.call_tool("financials", {"code": "002648"})
        assert run.failure["category"] == "pipeline_error"
        assert not run.evidence.failures and not run.evidence.traces and not run.material.extra["gaps"]


@pytest.mark.parametrize("tool", ["peers", "financials"])
async def test_internal_failure_is_not_a_source_gap(scan_db, monkeypatch, tool):
    from a_share_research import market

    run = bind(scan_db)

    def broken(*args, **kwargs):
        raise TypeError("internal defect")

    if tool == "peers":
        monkeypatch.setattr(market, "client", broken)
    else:
        from a_share_research.core.providers.tushare_common import TushareClient
        monkeypatch.setenv("TUSHARE_TOKEN", "fixture")
        monkeypatch.setattr(TushareClient, "query", broken)
    with pytest.raises(RuntimeError, match="研究服务执行失败"):
        async with connected(run) as client:
            with pytest.raises(MCPError):
                await client.call_tool(tool, {"code": "002648"})
    assert run.failure["category"] == "pipeline_error"
    assert not run.evidence.failures and not run.evidence.traces and not run.material.extra["gaps"]


async def test_source_conflict_disconnects_and_keeps_held_page(scan_db):
    run = bind(scan_db)
    material = run.material
    # A fetched copy now presents page 10 as page 9. The held evidence is intact.
    material.doc.pages = [material.pages.get(i, "") for i in range(1, max(material.pages) + 1)]
    material.doc.raw_pages = [material.raw_pages.get(i, "") for i in range(1, max(material.pages) + 1)]
    material.doc.pages[8] = material.pages[10]
    before = material.source_registry()
    disconnect = None
    with pytest.raises(EvidenceError):
        async with connected(run) as client:
            try:
                await client.call_tool("read_disclosure", {"source": "D0", "page": 9, "count": 1})
            except MCPError as exc:
                disconnect = exc.code
    assert disconnect == types.CONNECTION_CLOSED and run.failure["category"] == "source_input"
    identity = scan_db.execute("SELECT identity FROM runs WHERE id=?", (run.run_id,)).fetchone()[0]
    assert json.loads(identity)["failure"] == run.failure
    saved = saved_material(scan_db, run.run_id)
    assert saved.source_registry() == before
    assert len(saved.extra["tools"]) == 1 and saved.extra["tools"][0]["error"]


async def test_mechanical_source_conflict_returns_failed_report(scan_db):
    run = bind(scan_db)
    # A misbound catalog entry is discovered by the mechanical check itself.
    run.material.extra["catalog"]["D0"]["period"] = "2024-12-31"
    async with connected(run) as client:
        result = await client.call_tool("submit_draft", {"draft": draft()})
        assert not result.is_error and result.structured_content["status"] == "failed"
    _, problems, reviewed = run.finish()
    assert not reviewed and problems[0]["type"] == "source_input"


async def test_runner_audit_round_trip_including_failed_completion(scan_db):
    run = bind(scan_db)
    async with connected(run) as client:
        identity = {"requested": {"provider": "openai-codex", "model": "gpt-6.2-sol"},
                    "actual": {"provider": "openai-codex", "model": "gpt-6.2-sol"}}
        payload = {"step": "author", "identity": identity, "usage": {"input": 500, "output": 5},
                   "seconds": 0.125, "stop_reason": "stop", "error_kind": None}
        logged = await client.call_tool("record_call", payload)
        first = logged.structured_content["call_id"]
        failed = await client.call_tool("record_call", payload | {
            "error_kind": "provider_error", "stop_reason": "error",
        })
        second = failed.structured_content["call_id"]

    for call_id in (first, second):
        row = scan_db.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
        assert row["run_id"] == run.run_id and row["step"] == "author" and row["seconds"] == 0.125
        assert tuple(row.keys()) == ("id", "run_id", "step", "usage", "seconds", "error", "created_at", "identity")
        assert json.loads(row["usage"]) == payload["usage"]
        audit = json.loads(row["identity"])
        assert audit["actual"] == identity["actual"] and "prompt_sha256" not in audit
        if call_id == first:
            assert row["error"] is None and audit["stop_reason"] == "stop"
        else:
            assert audit["stop_reason"] == "error"
            assert row["error"] and "provider_error" in row["error"]
    assert "prompt_blocks" not in {row[0] for row in scan_db.execute("SELECT name FROM sqlite_master")}


async def test_record_call_rejects_legacy_transcript_fields(scan_db):
    from a_share_research.research_mcp import VALIDATORS

    legacy = {
        "step": "author", "messages": [], "tools": [], "response": None,
        "identity": {}, "usage": None, "seconds": 0.1,
        "stop_reason": "stop", "error_kind": None,
    }
    assert not VALIDATORS["record_call"].is_valid(legacy)
    run = bind(scan_db)
    with pytest.raises(RuntimeError, match="研究服务执行失败"):
        async with connected(run) as client:
            with pytest.raises(MCPError):
                await client.call_tool("record_call", legacy)
    assert run.failure["category"] == "pipeline_error"
    assert scan_db.execute("SELECT count(*) FROM calls WHERE run_id=?", (run.run_id,)).fetchone()[0] == 0


async def test_terminal_model_error_preserves_the_last_provider_attempt(scan_db):
    run = bind(scan_db)
    async with connected(run) as client:
        await client.read_resource("research://run/context")
        call = await client.call_tool("record_call", {
            "step": "author", "identity": {}, "usage": None, "seconds": 0.125,
            "stop_reason": "error", "error_kind": "provider_error",
        })
        assert not call.is_error and run.last_error_kind == "provider_error"
        rows = scan_db.execute("SELECT * FROM calls WHERE run_id=?", (run.run_id,)).fetchall()
        assert len(rows) == 1 and "provider_error" in rows[0]["error"]
        assert tuple(rows[0].keys()) == ("id", "run_id", "step", "usage", "seconds", "error", "created_at", "identity")
        request = types.Request[ModelError, str](method="research/model_error", params=ModelError(kind="timeout"))
        await client.send_request(request, types.EmptyResult)
        assert run.last_error_kind == "timeout"
        assert scan_db.execute("SELECT * FROM calls WHERE run_id=?", (run.run_id,)).fetchall() == rows


async def test_same_session_author_and_review_log_metadata_and_pass_integrity(scan_db, tmp_path):
    from a_share_research import integrity

    run = bind(scan_db)
    run.material.extra["methods_used"] = [{"card": "cyclical-earnings-normalization", "title": "周期利润正常化"}]
    async with connected(run) as client:
        await client.read_resource("research://run/context")
        block = run.material.prompt_block()
        review_block = run.material.prompt_block(include_methods=False)
        assert block != review_block and "methods_used" not in review_block
        identity = {"requested": {"provider": "openai-codex", "model": "gpt-6.2-sol"},
                    "actual": {"provider": "openai-codex", "model": "gpt-6.2-sol"}}
        c1 = (await client.call_tool("record_call", {
            "step": "author", "identity": identity, "usage": {"input": 100, "output": 10}, "seconds": 0.1,
            "stop_reason": "toolUse", "error_kind": None,
        })).structured_content["call_id"]

        bad = draft() | {"summary": draft()["summary"].replace("1720.54", "9120.54")}
        mech_reject = (await client.call_tool("submit_draft", {"draft": bad})).structured_content
        assert mech_reject["status"] == "rejected" and mech_reject["stage"] == "check"

        c2 = (await client.call_tool("record_call", {
            "step": "author", "identity": identity, "usage": {"input": 20, "cacheRead": 90, "output": 8},
            "seconds": 0.1, "stop_reason": "toolUse", "error_kind": None,
        })).structured_content["call_id"]

        rev_receipt = (await client.call_tool("submit_draft", {"draft": draft()})).structured_content
        assert rev_receipt["status"] == "review" and f"# 资料\n{review_block}" in rev_receipt["prompt"]
        c3 = (await client.call_tool("record_call", {
            "step": "review", "identity": identity, "usage": {"input": 80, "output": 5}, "seconds": 0.1,
            "stop_reason": "toolUse", "error_kind": None,
        })).structured_content["call_id"]

        rev_reject = (await client.call_tool("review_decide", {
            "version": 1,
            "issues": [{"type": "question", "where": "missing", "problem": "下一期经营现金流能否恢复？",
                        "importance": "关系到现金转化判断。", "changes_conclusion": True, "evidence": []}],
            "resolutions": [], "risk_resolutions": [],
        })).structured_content
        assert rev_reject["status"] == "rejected" and rev_reject["stage"] == "review"

        c4 = (await client.call_tool("record_call", {
            "step": "author", "identity": identity, "usage": {"input": 25, "cacheRead": 100, "output": 8},
            "seconds": 0.1, "stop_reason": "toolUse", "error_kind": None,
        })).structured_content["call_id"]

    rows = {r["id"]: r for r in scan_db.execute("SELECT * FROM calls WHERE run_id=?", (run.run_id,))}
    assert set(rows) == {c1, c2, c3, c4}
    for row in rows.values():
        assert tuple(row.keys()) == ("id", "run_id", "step", "usage", "seconds", "error", "created_at", "identity")
    assert [rows[cid]["step"] for cid in (c1, c2, c3, c4)] == ["author", "author", "review", "author"]
    assert "prompt_blocks" not in {row[0] for row in scan_db.execute("SELECT name FROM sqlite_master")}
    scan_db.commit()
    db_file = scan_db.execute("PRAGMA database_list").fetchone()[2]
    problems, counts = integrity.check(Path(db_file), tmp_path / "pdf")
    assert counts["calls"] == 4 and [p for p in problems if not p.startswith("PDF ")] == []


async def test_finish_review_format_tracks_current_round_review_calls(scan_db):
    meta = {"step": "review", "identity": {}, "usage": {"input": 10, "output": 2},
            "seconds": 0.1, "stop_reason": "stop", "error_kind": None}

    # EOF in review stage before any review call raises missing-review ValueError.
    no_call = bind(scan_db)
    async with connected(no_call) as client:
        assert (await client.call_tool("submit_draft", {"draft": draft()})).structured_content["status"] == "review"
    with pytest.raises(ValueError, match="缺少独立复核"):
        no_call.finish()

    # EOF after a review call without review_decide yields review_format failure.
    with_call = bind(scan_db)
    async with connected(with_call) as client:
        assert (await client.call_tool("submit_draft", {"draft": draft()})).structured_content["status"] == "review"
        assert not (await client.call_tool("record_call", meta)).is_error
    _, problems, reviewed = with_call.finish()
    assert not reviewed and problems[-1]["type"] == "review_format"

    # A round-1 review call must not carry over after a round-2 submit_draft resets the counter.
    reset_round = bind(scan_db)
    async with connected(reset_round) as client:
        assert (await client.call_tool("submit_draft", {"draft": draft()})).structured_content["status"] == "review"
        assert not (await client.call_tool("record_call", meta)).is_error
        rejected = (await client.call_tool("review_decide", {
            "version": 1, "issues": [{"type": "question", "where": "missing", "problem": "下一期现金流待观察？",
                        "importance": "影响现金转化判断。", "changes_conclusion": True, "evidence": []}],
            "resolutions": [], "risk_resolutions": [],
        })).structured_content
        assert rejected["status"] == "rejected"
        assert (await client.call_tool("submit_draft", {"draft": draft()})).structured_content["status"] == "review"
    with pytest.raises(ValueError, match="缺少独立复核"):
        reset_round.finish()


async def test_later_review_round_sends_only_new_material_and_lets_late_findings_ship(scan_db):
    run = bind(scan_db)
    good = draft()
    question = {"type": "question", "where": "missing", "problem": "下一期经营现金流能否恢复？",
                "importance": "影响结论", "changes_conclusion": True, "evidence": []}
    empty = {"version": 1, "issues": [], "resolutions": [], "risk_resolutions": []}
    async with connected(run) as client:
        first = (await client.call_tool("submit_draft", {"draft": good})).structured_content
        seen_page = next(line.strip() for text in run.material.pages.values() for line in text.splitlines()
                         if len(line.strip()) > 20 and '"' not in line and "\\" not in line)
        assert "# 资料" in first["prompt"]
        rejected = (await client.call_tool("review_decide", empty | {"issues": [question]})).structured_content
        assert rejected["status"] == "rejected" and [i["blocking"] for i in rejected["problems"]] == [True]

        # Between rounds the author reads one more page and computes one more value.
        run.material.pages[999] = "上一轮之后新读的一页正文"
        run.material.table.append({"id": "C.99", "label": "新算的差额", "unit": "亿元",
                                   "values": {"result": "1.00"}, "exact_values": {"result": "1"}})
        second = (await client.call_tool("submit_draft", {"draft": good})).structured_content
        assert second["status"] == "review" and second["system_prompt"] == first["system_prompt"]
        prompt = second["prompt"]
        assert "# 资料" not in prompt and "上一轮之后新读的一页正文" in prompt and "C.99" in prompt
        assert seen_page in first["prompt"] and seen_page not in prompt and "[T.revenue]" not in prompt

        # A late finding, even one that would change the conclusion, ships as a named gap instead of another round.
        issue_id = run.ledger.pending()[0]["id"]
        dismissal = {"id": issue_id, "status": "dismissed", "reason": "检查点已覆盖下一期现金流。",
                     "evidence": good["risks"][0]["cites"]}
        late = question | {"problem": "复核后期才想到的疑问", "where": "risks[0].cites[0]"}
        done = (await client.call_tool("review_decide", empty | {"issues": [late], "resolutions": [dismissal]}))
        assert not done.is_error and done.structured_content["status"] == "complete"
    report, problems, reviewed = run.finish()
    assert reviewed and [(p["where"], p["blocking"]) for p in problems] == [("risks[0]", False)]
    assert open_questions(problems, reviewed) == problems
