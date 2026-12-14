"""Research MCP over the wire, using the unmodified production snapshot for 600519 run 7."""

import asyncio
import gzip
import json
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from mcp import ClientSession, types
from mcp.shared.exceptions import MCPError
from mcp.shared.memory import create_client_server_memory_streams

from a_share_research import db, research_mcp
from a_share_research.drafts import program_valuation
from a_share_research.evidence import EvidenceError
from a_share_research.material import Material, replay_material
from a_share_research.core.json_schema import strict_tool_schema
from a_share_research.prompts import render_prompt
from a_share_research.research_mcp import AcquisitionStop, ModelError, ResearchSession, repair_prompt
from a_share_research.gate import digest
from a_share_research.reviewing import ReviewLedger
from support.reports import report
from support.valuation import STORED, material as company_material, with_probabilities

PROTOCOL = render_prompt("protocol.j2")

pytestmark = pytest.mark.anyio

# From prepare-4881924-20261117-180142/original/app.db. The v1 snapshot contains
# the annual report pages and TuShare rows only, without requests or account data.
SNAPSHOT = Path(__file__).parent / "data/600519-frozen-run-7.json.gz"
FROZEN_HASH = "eb89b09535970a12e43268794245a7290ed6cc765546fd7043cd2111e7856aa9"
EVIDENCE_TOOLS = {
    "industry_trend", "macro", "commodities", "commodity", "research_methods", "announcements",
    "peers", "disclosures", "read_disclosure", "financials", "valuation", "calculate",
}
CONTROL_TOOLS = {"submit_draft", "submit_patch", "review_decide", "record_call"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


def bind(conn, *, replay=False):
    snapshot = json.loads(gzip.decompress(SNAPSHOT.read_bytes()))
    material = Material.from_snapshot(snapshot)
    run_id = db.create_run(conn, material.code, status="running")
    db.save_material(conn, run_id, snapshot)
    return ResearchSession(conn, run_id, material, ReviewLedger(),
                           replay_sha256=snapshot["sha256"] if replay else None)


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
        if tool.name != "record_call":
            assert '"null"' not in json.dumps(tool.input_schema)


@pytest.mark.parametrize("tool,field,model", [
    ("submit_draft", "draft", research_mcp.DraftInput), ("submit_patch", "patch", research_mcp.PatchInput),
])
def test_source_dispositions_in_strict_draft_and_patch_schemas(tool, field, model):
    schema = research_mcp.VALIDATORS[tool].schema["properties"][field]
    assert schema == strict_tool_schema(model, omit_optional_nulls=True)
    validator = Draft202012Validator(schema["properties"]["sources"])
    doc = {"id": "D0", "url": json.loads(gzip.decompress(SNAPSHOT.read_bytes()))["data"]["doc"]["url"]}
    for source in (doc, *(doc | {"disposition": d} for d in ("included", "immaterial", "unable"))):
        assert validator.is_valid([source])
    for invalid in ({"disposition": None}, {"disposition": "complete"}, {"private": "x"}):
        assert not validator.is_valid([doc | invalid])


def test_unpriced_draft_and_prior_status_patch_accept_uncited_open_items():
    good = draft()
    prior = [{"ref": "risks[0]", "status": "无法判断", "text": "尚缺财务公司存款变动的拆解。"},
             {"ref": "checkpoints[0]", "status": "未到期", "text": "等待下一期经营现金流披露。", "cites": []}]
    research_mcp.VALIDATORS["submit_draft"].validate({
        "draft": good | {"valuation": report()["valuation"], "prior_status": prior},
    })
    research_mcp.VALIDATORS["submit_patch"].validate({
        "patch": {"ops": [{"op": "add", "where": "prior_status", "value": item} for item in prior]},
    })


async def test_explore_system_and_tool_declarations_match_across_captured_companies(scan_db):
    moutai = bind(scan_db)
    other = company_material()
    assert other.code != moutai.material.code
    run_id = db.create_run(scan_db, other.code, status="running")
    prefixes = []
    for run in (moutai, ResearchSession(scan_db, run_id, other, ReviewLedger())):
        async with connected(run) as client:
            resource = await client.read_resource("research://run/context")
            ctx = json.loads(resource.contents[0].text)
            stage = ctx["stage_tools"]["explore"]
            tools = [t.model_dump_json(by_alias=True, exclude_none=True) for t in (await client.list_tools()).tools
                     if t.name in [stage["submit"], *stage["evidence"]]]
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
        assert bad.structured_content["evidence_delta"] == 0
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
        assert context["compute_tools"] == ["calculate", "valuation"]
        assert context["stage_tools"] == {
            "explore": {"evidence": sorted(EVIDENCE_TOOLS), "submit": "submit_draft"},
            "compose": {"evidence": [], "submit": "submit_draft"},
            "review": {"evidence": [], "submit": "review_decide"},
            "repair": {"evidence": sorted(EVIDENCE_TOOLS - {"peers", "financials", "research_methods"}),
                       "submit": "submit_patch", "fallback_submit": "submit_draft"},
        }
        listing = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert listing.keys() == EVIDENCE_TOOLS | CONTROL_TOOLS
        assert "runner-only" in listing["record_call"].description.lower()
        assert PROTOCOL not in listing["review_decide"].description
        malformed = await client.call_tool("read_disclosure", {"source": "D0", "page": "9"})
        assert malformed.is_error and "$.page" in malformed.structured_content["result"]["error"]
        assert malformed.structured_content["evidence_delta"] == 0 and not malformed.structured_content["charged"]
        first = await client.call_tool("calculate", args)
        assert not first.is_error
        assert first.structured_content["result"]["values"] == {"result": "-309.42"}
        assert first.structured_content["evidence_delta"] == 1 and first.structured_content["charged"]
        for charge in (True, False):
            failure = await client.call_tool("calculate", dependent)
            assert failure.is_error and "C.2" in failure.content[0].text
            assert failure.structured_content["evidence_delta"] == 0 and failure.structured_content["charged"] is charge
        same_value = await client.call_tool("calculate", args | {"label": "现金流差额"})
        assert same_value.structured_content["result"]["id"] == "C.2"
        assert same_value.structured_content["evidence_delta"] == 0 and same_value.structured_content["charged"]
        ratio = await client.call_tool("calculate", dependent)
        assert not ratio.is_error and ratio.structured_content["evidence_delta"] == 1
        assert ratio.structured_content["result"]["values"] == {"result": "-17.98"}
        stop = types.Request[AcquisitionStop, str](method="research/acquisition_stop", params=AcquisitionStop(reason="tool_limit"))
        for _ in range(2):
            await client.send_request(stop, types.EmptyResult)

    saved, _ = replay_material(scan_db, run.run_id)
    assert saved.table[-1] == ratio.structured_content["result"]
    assert [t["error"] for t in saved.extra["tools"]] == [False, True, False, False]
    assert not saved.extra["gaps"]
    assert saved.extra["stop_reasons"] == [{"stage": "explore", "category": "acquisition_stop", "reason": "tool_limit"}]
    assert "failure" not in saved.extra and run.failure is None


@pytest.mark.parametrize("defect", ["draft_hash", "issue_location"])
async def test_replay_repair_and_review_bound_to_frozen_material(scan_db, defect):
    run = bind(scan_db, replay=True)
    good = draft()
    prices = program_valuation(good, run.material)
    assert "hurdle_price" in prices
    async with connected(run) as client:
        assert {t.name for t in (await client.list_tools()).tools} == CONTROL_TOOLS
        with pytest.raises(MCPError, match="不可用"):
            await client.call_tool("disclosures", {"code": "600519"})
        # A mistyped figure passes the input schema but still requires an evidence-based repair.
        bad = good | {"summary": good["summary"].replace("1720.54", "9120.54")}
        submission = await client.call_tool("submit_draft", {"draft": bad})
        assert submission.structured_content == {"status": "repair", **repair_prompt(
            bad, run.problems, acquire=False, material_block=run.material.prompt_block(), valuation=prices)}
        assert any(p["where"] == "summary" and "9120.54" in p["problem"] for p in run.problems)

        patch = await client.call_tool("submit_patch", {"patch": {"summary": good["summary"]}})
        review = patch.structured_content
        assert review.keys() == {"status", "system_prompt", "prompt"} and review["status"] == "review"
        assert PROTOCOL in review["system_prompt"] and prices in review["prompt"]
        assert digest(good) in review["prompt"] and FROZEN_HASH in review["prompt"]
        decision = {"version": 1, "draft_sha256": digest(good), "material_sha256": FROZEN_HASH,
                    "issues": [], "resolutions": [], "risk_resolutions": []}
        if defect == "draft_hash":
            invalid = decision | {"draft_sha256": "0" * 64}
        else:
            invalid = decision | {"issues": [{"type": "question", "where": "risks[0] / risks[1]",
                                               "problem": "现金流是否持续下降？", "importance": "影响结论", "evidence": []}]}
        rejected = await client.call_tool("review_decide", invalid)
        assert rejected.is_error and not run.ledger.rounds
        if defect == "issue_location":
            assert "issues[0]" in rejected.content[0].text
        accepted = await client.call_tool("review_decide", decision)
        assert not accepted.is_error and accepted.structured_content["status"] == "complete"
    final, problems, binding = run.finish()
    assert final == good and not problems
    assert binding == {"draft_sha256": digest(good), "material_sha256": FROZEN_HASH,
                       "completed": True, "pending_issue_ids": []}
    saved, sha = replay_material(scan_db, run.run_id)
    assert run.material.snapshot()["sha256"] == saved.snapshot()["sha256"] == sha == FROZEN_HASH


async def test_structurally_invalid_drafts_are_rejected_before_checking(scan_db):
    run = bind(scan_db, replay=True)
    good = draft()
    business = good["business"][0]
    cite = business["cites"][0]
    valuation = good["valuation"]
    scenarios = valuation["scenarios"]
    low_probability = scenarios | {"保守": scenarios["保守"] | {"probability": 3}}
    unpriced = report()["valuation"]
    async with connected(run) as client:
        for change, expected in [
            ({"verdict": ""}, ("$.draft.verdict",)),
            ({"business": [business | {"cites": [cite | {"ref": "T.op_cash"}]}]},
             ("$.draft.business[0].cites[0]", "source、page、quote", "ref", "不可混用")),
            ({"business": [business | {"cites": [cite | {"page": "9"}]}]},
             ("$.draft.business[0].cites[0].page", "integer", "source、page、quote")),
            ({"valuation": valuation | {"scenarios": low_probability}},
             ("$.draft.valuation.scenarios['保守'].probability", "minimum of 5")),
            ({"valuation": {k: v for k, v in valuation.items() if k != "payout_pct"}},
             ("$.draft.valuation", "'payout_pct' is a required property", "三情景", "not_priced")),
            ({"valuation": {"not_priced": unpriced["not_priced"]}},
             ("$.draft.valuation", "'next_evidence' is a required property", "not_priced")),
            ({"valuation": valuation | unpriced}, ("$.draft.valuation", "三情景", "not_priced", "不可混用")),
        ]:
            reply = await client.call_tool("submit_draft", {"draft": good | change})
            assert reply.is_error
            message = reply.structured_content["error"]
            assert all(fragment in message for fragment in expected), message
            assert repr(valuation["rationale"]) not in message
            assert run.draft is None and run.stage == "compose"


async def test_invalid_operations_and_wrong_section_entries_are_rejected_atomically(scan_db):
    run = bind(scan_db, replay=True)
    good = draft()
    original = good | {"summary": good["summary"].replace("1720.54", "9120.54")}
    async with connected(run) as client:
        submitted = await client.call_tool("submit_draft", {"draft": original})
        assert submitted.structured_content["status"] == "repair"
        risk = good["risks"][0]
        added_risk_path = f"$.risks[{len(good['risks'])}]"
        for op, expected in [
            ({"op": "add", "where": "risks"}, ("$.patch.ops[0]", "'value' is a required property", "delete 仅含")),
            ({"op": "add", "where": "risks", "value": {"text": risk["text"]}},
             ("$.patch.ops[0].value", "text 与 cites", "ref、status、text")),
            ({"op": "add", "where": "risks", "value": good["checkpoints"][0]}, (added_risk_path, "forecast")),
            ({"op": "add", "where": "risks", "value": risk | {"ref": "risks[0]", "status": "无法判断"}},
             (added_risk_path, "ref", "status")),
        ]:
            reply = await client.call_tool("submit_patch", {"patch": {
                "summary": good["summary"], "ops": [op],
            }})
            assert reply.is_error
            message = reply.structured_content["error"]
            assert all(fragment in message for fragment in expected), message
            assert run.draft == original and run.stage == "repair"


async def test_null_patch_and_forged_issue_id_cannot_change_the_bound_draft(scan_db):
    run = bind(scan_db, replay=True)
    good = draft()
    decision = {"version": 1, "draft_sha256": digest(good), "material_sha256": FROZEN_HASH,
                "issues": [], "resolutions": [], "risk_resolutions": []}
    question = {"type": "question", "where": "missing", "problem": "下一期经营现金流能否恢复？",
                "importance": "关系到现金转化判断。", "evidence": []}
    async with connected(run) as client:
        submitted = await client.call_tool("submit_draft", {"draft": good})
        assert not submitted.is_error and submitted.structured_content["status"] == "review"
        for broken in ({}, {"version": 1}, {"issues": []}, decision | {"version": 1.0},
                       decision | {"resolutions": [{"id": "issue-1", "status": "done", "reason": "理由"}]}):
            invalid = await client.call_tool("review_decide", broken)
            assert invalid.is_error and not run.ledger.rounds and run.draft == good and run.stage == "review"
        forged = await client.call_tool("review_decide", decision | {"issues": [question | {"id": "issue-1"}]})
        assert forged.is_error and "$.issues[0]" in forged.structured_content["error"]
        assert not run.ledger.rounds
        reviewed = await client.call_tool("review_decide", decision | {"issues": [question]})
        assert not reviewed.is_error and reviewed.structured_content["status"] == "repair"
        for field in ("valuation", "stance"):
            rejected = await client.call_tool("submit_patch", {"patch": {field: None}})
            assert rejected.is_error and f"$.patch.{field}" in rejected.structured_content["error"]
            if field == "valuation":
                assert "不可为 null" in rejected.structured_content["error"]
            assert run.draft == good and run.stage == "repair"

        issue_id = run.ledger.pending()[0]["id"]
        risk = good["risks"][0]
        revised = risk | {"text": risk["text"] + "是否持续仍需下一期披露。"}
        rebuttal = {"id": issue_id, "reason": "原稿已列出观察现金流恢复的检查点。", "evidence": risk["cites"]}
        binding = run.ledger.snapshot()
        for patch, path in [
            ([], "$.patch"), ({"ops": [], "risks": good["risks"]}, "$.patch"), ({"ops": [None]}, "$.patch.ops[0]"),
            ({"ops": [{"op": "replace", "where": "risks[0]", "value": None}]}, "$.patch.ops[0].value"),
            ({"verdict": None}, "$.patch.verdict"), ({"summary": []}, "$.patch.summary"),
            ({"gaps": [risk]}, "$.patch.gaps[0]"), ({"rebuttals": rebuttal}, "$.patch.rebuttals"),
            ({"rebuttals": [rebuttal | {"status": "resolved"}]}, "$.patch.rebuttals[0]"),
            ({"rebuttals": [rebuttal | {"evidence": []}]}, "$.patch.rebuttals[0].evidence"),
            ({"rebuttals": [rebuttal | {"evidence": [risk["text"]]}]}, "$.patch.rebuttals[0].evidence[0]"),
        ]:
            rejected = await client.call_tool("submit_patch", {"patch": patch})
            assert rejected.is_error and path in rejected.structured_content["error"]
            assert run.draft == good and run.stage == "repair" and run.ledger.snapshot() == binding
        # Keep the original citations and distinguish the observed decline from its persistence.
        patched = await client.call_tool("submit_patch", {"patch": {
            "ops": [{"op": "delete", "where": "risks[0]"}, {"op": "add", "where": "risks", "value": revised},
                    {"op": "replace", "where": "checkpoints[0]", "value": good["checkpoints"][0]}],
            "rebuttals": [rebuttal],
        }})
        assert not patched.is_error and patched.structured_content["status"] == "review"
        assert run.draft["repair_rebuttals"] == [rebuttal]
        risk_id, = run.ledger.risk_changes(run.draft)
        reviewed = await client.call_tool("review_decide", decision | {
            "draft_sha256": digest(run.draft),
            "resolutions": [{"id": issue_id, "status": "unresolved", "reason": question["problem"]}],
            "risk_resolutions": [{"id": risk_id, "status": "retained", "targets": ["risks[0]"],
                                  "evidence": risk["cites"], "reason": revised["text"]}],
        })
        assert not reviewed.is_error and reviewed.structured_content["status"] == "repair"
        assert [p["id"] for p in run.ledger.pending()] == [issue_id]


async def test_replay_eof_detects_changed_evidence(scan_db):
    run = bind(scan_db, replay=True)
    with pytest.raises(EvidenceError):
        async with connected(run) as client:
            await client.list_tools()
            # Simulate an erroneous host-side change after the freeze.
            del run.material.pages[9]


@pytest.mark.parametrize("replay", [True, False])
async def test_delivery_rechecks_reviewed_material_after_eof(scan_db, replay):
    run = bind(scan_db, replay=replay)
    good = draft()
    async with connected(run) as client:
        submission = await client.call_tool("submit_draft", {"draft": good})
        assert submission.structured_content["status"] == "review"
        accepted = await client.call_tool("review_decide", {
            "version": 1, "draft_sha256": digest(good), "material_sha256": run.material.snapshot()["sha256"],
            "issues": [], "resolutions": [], "risk_resolutions": [],
        })
        assert accepted.structured_content["status"] == "complete"
    del run.material.pages[9]
    with pytest.raises(EvidenceError if replay else ValueError, match="冻结快照" if replay else "独立复核"):
        run.finish()
    saved, _ = replay_material(scan_db, run.run_id)
    assert 9 in saved.pages


async def test_rejects_bad_arguments_before_download_and_charges_only_real_fetches(scan_db, monkeypatch):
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
            assert rejected.is_error and not rejected.structured_content["charged"]
        for tool, args in [("announcements", {"code": "600519", "days": 1.0}),
                           ("industry_trend", {"code": "123456"}), ("macro", {"series": "pmi", "count": 1.0})]:
            rejected = await client.call_tool(tool, args)
            assert rejected.is_error and not rejected.structured_content["charged"]
        assert not calls
        for charged in (True, False):
            rejected = await client.call_tool("read_disclosure", {"source": "D0", "page": len(pages) + 1})
            assert rejected.is_error and rejected.structured_content["charged"] is charged
        assert len(calls) == 1 and run.material.source_registry() == before
        good = await client.call_tool("read_disclosure", {"source": "D0", "page": 1, "count": 1, "query": "字" * 120})
        assert not good.is_error
        cached = await client.call_tool("read_disclosure", {"source": "D0", "page": len(pages) + 2})
        assert cached.is_error and not cached.structured_content["charged"]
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
    saved, _ = replay_material(scan_db, run.run_id)
    assert saved.source_registry() == before
    assert len(saved.extra["tools"]) == 1 and saved.extra["tools"][0]["error"]


async def test_mechanical_source_conflict_returns_failed_report(scan_db):
    run = bind(scan_db)
    # A misbound catalog entry is discovered by the mechanical check itself.
    run.material.extra["catalog"]["D0"]["period"] = "2024-12-31"
    async with connected(run) as client:
        result = await client.call_tool("submit_draft", {"draft": draft()})
        assert not result.is_error and result.structured_content["status"] == "failed"
    _, problems, binding = run.finish()
    assert not binding["completed"] and problems[0]["type"] == "source_input"


async def test_runner_audit_round_trip_including_failed_completion(scan_db):
    run = bind(scan_db)
    async with connected(run) as client:
        block = run.material.prompt_block()
        messages = [{"role": "user", "content": block}]
        tools = [(await client.list_tools()).tools[0].model_dump(by_alias=True, exclude_none=True)]
        identity = {"requested": {"provider": "openai-codex", "model": "gpt-6.2-sol"},
                    "actual": {"provider": "openai-codex", "model": "gpt-6.2-sol"}}
        payload = {"step": "explore", "messages": messages, "tools": tools, "response": "继续核对",
                   "identity": identity, "usage": {"input": 500, "output": 5}, "seconds": 0.125,
                   "stop_reason": "stop", "error_kind": None}
        logged = await client.call_tool("record_call", payload)
        first = logged.structured_content["call_id"]
        next_messages = messages + [{"role": "assistant", "content": [{"type": "text", "text": "继续核对"}]}]
        failed = await client.call_tool("record_call", payload | {
            "messages": next_messages, "response": {"errorMessage": "private provider detail"},
            "error_kind": "provider_error", "stop_reason": "error",
        })
        second = failed.structured_content["call_id"]

    for call_id, sent in ((first, messages), (second, next_messages)):
        prompt = json.dumps({"messages": sent, "tools": tools}, ensure_ascii=False)
        assert db.call_prompt(scan_db, call_id) == prompt
        row = scan_db.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
        assert row["run_id"] == run.run_id and row["step"] == "explore" and row["seconds"] == 0.125
        assert json.loads(row["usage"]) == payload["usage"]
        audit = json.loads(row["identity"])
        assert audit["actual"] == identity["actual"] and "prompt_sha256" not in audit
        if call_id == first:
            assert row["response"] == "继续核对" and row["prompt_block"] and audit["stop_reason"] == "stop"
        else:
            assert row["prompt_base"] == first and row["response"] is None and audit["stop_reason"] == "error"
            assert row["error"] and "private provider detail" not in row["error"]


async def test_terminal_model_error_preserves_the_last_provider_attempt(scan_db):
    run = bind(scan_db)
    async with connected(run) as client:
        context = json.loads((await client.read_resource("research://run/context")).contents[0].text)
        call = await client.call_tool("record_call", {
            "step": "explore", "messages": [{"role": "user", "content": context["prompt"]}], "tools": [],
            "response": None, "identity": {}, "usage": None, "seconds": 0.125,
            "stop_reason": "error", "error_kind": "provider_error",
        })
        assert not call.is_error and run.last_error_kind == "provider_error"
        rows = scan_db.execute("SELECT * FROM calls WHERE run_id=?", (run.run_id,)).fetchall()
        assert len(rows) == 1 and "provider_error" in rows[0]["error"]
        request = types.Request[ModelError, str](method="research/model_error", params=ModelError(kind="timeout"))
        await client.send_request(request, types.EmptyResult)
        assert run.last_error_kind == "timeout"
        assert scan_db.execute("SELECT * FROM calls WHERE run_id=?", (run.run_id,)).fetchall() == rows


async def test_warm_author_repair_compacts_call_chain_and_review_dedups_material_block(scan_db, tmp_path):
    from a_share_research import integrity

    run = bind(scan_db)
    run.material.extra["methods_used"] = [{"card": "cyclical-earnings-normalization", "title": "周期利润正常化"}]
    async with connected(run) as client:
        ctx = json.loads((await client.read_resource("research://run/context")).contents[0].text)
        block = run.material.prompt_block()
        review_block = run.material.prompt_block(include_methods=False)
        assert block != review_block and "methods_used" not in review_block
        author_tools = [(await client.list_tools()).tools[0].model_dump(by_alias=True, exclude_none=True)]
        m1 = [{"role": "user", "content": ctx["prompt"]}]
        identity = {"requested": {"provider": "openai-codex", "model": "gpt-6.2-sol"},
                    "actual": {"provider": "openai-codex", "model": "gpt-6.2-sol"}}
        c1 = (await client.call_tool("record_call", {
            "step": "explore", "messages": m1, "tools": author_tools, "response": "初稿完成",
            "identity": identity, "usage": {"input": 100, "output": 10}, "seconds": 0.1,
            "stop_reason": "toolUse", "error_kind": None,
        })).structured_content["call_id"]

        bad = draft() | {"summary": draft()["summary"].replace("1720.54", "9120.54")}
        repair_receipt = (await client.call_tool("submit_draft", {"draft": bad})).structured_content
        assert repair_receipt["status"] == "repair" and block not in repair_receipt["continuation_prompt"]

        m2 = m1 + [
            {"role": "assistant", "content": [{"type": "text", "text": "初稿完成"}]},
            {"role": "user", "content": repair_receipt["continuation_prompt"]},
        ]
        c2 = (await client.call_tool("record_call", {
            "step": "repair", "messages": m2, "tools": author_tools, "response": "补丁完成",
            "identity": identity, "usage": {"input": 20, "cacheRead": 90, "output": 8}, "seconds": 0.1,
            "stop_reason": "toolUse", "error_kind": None,
        })).structured_content["call_id"]

        rev_receipt = (await client.call_tool("submit_patch", {"patch": {"summary": draft()["summary"]}})).structured_content
        assert rev_receipt["status"] == "review" and f"# 资料\n{review_block}" in rev_receipt["prompt"]
        c3 = (await client.call_tool("record_call", {
            "step": "review", "messages": [{"role": "user", "content": rev_receipt["prompt"]}], "tools": [],
            "response": "复核完成", "identity": identity, "usage": {"input": 80, "output": 5}, "seconds": 0.1,
            "stop_reason": "toolUse", "error_kind": None,
        })).structured_content["call_id"]

        rev_reject = (await client.call_tool("review_decide", {
            "version": 1, "draft_sha256": digest(draft()), "material_sha256": run.material.snapshot()["sha256"],
            "issues": [{"type": "question", "where": "missing", "problem": "下一期经营现金流能否恢复？",
                        "importance": "关系到现金转化判断。", "evidence": []}],
            "resolutions": [], "risk_resolutions": [],
        })).structured_content
        assert rev_reject["status"] == "repair" and block not in rev_reject["continuation_prompt"]

        m4 = m2 + [
            {"role": "assistant", "content": [{"type": "text", "text": "补丁完成"}]},
            {"role": "user", "content": rev_reject["continuation_prompt"]},
        ]
        c4 = (await client.call_tool("record_call", {
            "step": "repair", "messages": m4, "tools": author_tools, "response": "二次补丁完成",
            "identity": identity, "usage": {"input": 25, "cacheRead": 100, "output": 8}, "seconds": 0.1,
            "stop_reason": "toolUse", "error_kind": None,
        })).structured_content["call_id"]

    rows = {r["id"]: r for r in scan_db.execute("SELECT id, step, prompt_base, prompt_block FROM calls WHERE run_id=?", (run.run_id,))}
    assert rows[c2]["prompt_base"] == c1
    assert rows[c3]["prompt_base"] is None and rows[c3]["prompt_block"] is not None
    assert json.loads(rows[c3]["prompt_block"])["sha256"] != json.loads(rows[c1]["prompt_block"])["sha256"]
    assert rows[c4]["prompt_base"] == c2
    assert db.call_prompt(scan_db, c2) == json.dumps({"messages": m2, "tools": author_tools}, ensure_ascii=False)
    assert db.call_prompt(scan_db, c3) == json.dumps({"messages": [{"role": "user", "content": rev_receipt["prompt"]}], "tools": []}, ensure_ascii=False)
    assert db.call_prompt(scan_db, c4) == json.dumps({"messages": m4, "tools": author_tools}, ensure_ascii=False)
    scan_db.commit()
    db_file = scan_db.execute("PRAGMA database_list").fetchone()[2]
    problems, counts = integrity.check(Path(db_file), tmp_path / "pdf")
    assert counts["calls"] == 4 and [p for p in problems if not p.startswith("PDF ")] == []
