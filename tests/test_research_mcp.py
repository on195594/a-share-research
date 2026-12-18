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
from pydantic import ValidationError
from a_share_research.evidence import EvidenceError
from a_share_research.research_mcp import ModelError, ResearchSession
from support import memos
from support.reports import load_material
from support.valuation import material as company_material

pytestmark = pytest.mark.anyio

# From prepare-4881924-20261117-180142/original/app.db. The v1 snapshot contains
# the annual report pages and TuShare rows only, without requests or account data.
SNAPSHOT = Path(__file__).parent / "data/600519-frozen-run-7.json.gz"
EVIDENCE_TOOLS = {
    "industry_trend", "macro", "commodities", "commodity", "research_methods", "announcements",
    "peers", "disclosures", "read_disclosure", "financials", "valuation", "calculate",
}
CONTROL_TOOLS = {"submit", "review_submit", "classify_result", "record_call", "record_read"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


def bind(conn):
    snapshot = json.loads(gzip.decompress(SNAPSHOT.read_bytes()))
    material = load_material(snapshot)
    run_id = db.create_run(conn, material.code, status="running")
    db.save_material(conn, run_id, snapshot)
    return ResearchSession(conn, run_id, material)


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


def test_control_schemas_validate_and_keep_optional_fields_non_nullable():
    for tool in research_mcp.CONTROL_TOOLS:
        Draft202012Validator.check_schema(tool.input_schema)
        if tool.name not in ("record_call", "classify_result"):  # runner plumbing, never shown to the model
            assert '"null"' not in json.dumps(tool.input_schema)


def test_source_dispositions_in_strict_draft_schemas():
    doc = {"id": "D0"}
    for disposition in ("included", "immaterial", "unable"):
        assert research_mcp.Disposition.model_validate(doc | {"disposition": disposition}).id == "D0"
    for invalid in ({}, {"disposition": None}, {"disposition": "complete"},
                    {"disposition": "included", "url": "untrusted"}):
        with pytest.raises(ValidationError):
            research_mcp.Disposition.model_validate(doc | invalid)


def test_unpriced_draft_and_prior_status_accept_uncited_open_items(scan_db):
    good = memos.decision(bind(scan_db).material)
    prior = [{"ref": "risks[0]", "status": "无法判断", "text": "尚缺财务公司存款变动的拆解。"},
             {"ref": "checkpoints[0]", "status": "未到期", "text": "等待下一期经营现金流披露。"}]
    parsed = research_mcp.Decision.model_validate(good | {"prior_status": prior})
    assert parsed.valuation.not_priced and [i.model_dump() for i in parsed.prior_status] == prior


async def test_author_system_and_tool_declarations_match_across_captured_companies(scan_db):
    moutai = bind(scan_db)
    other = company_material()
    assert other.code != moutai.material.code
    run_id = db.create_run(scan_db, other.code, status="running")
    prefixes = []
    for run in (moutai, ResearchSession(scan_db, run_id, other)):
        async with connected(run) as client:
            resource = await client.read_resource("research://run/context")
            ctx = json.loads(resource.contents[0].text)
            stage = ctx["stage_tools"]["author"]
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
        assert context["run_id"] == run.run_id and context["workspace"]["author"] == str(run.workspace.author)
        assert "compute_tools" not in context
        assert context["stage_tools"] == {
            "author": {"evidence": sorted(EVIDENCE_TOOLS), "submit": "submit"},
            "review": {"evidence": ["calculate"], "submit": "review_submit"},
        }
        listing = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert listing.keys() == EVIDENCE_TOOLS | CONTROL_TOOLS
        assert "runner-only" in listing["record_call"].description.lower()
        assert "record_read" not in context["stage_tools"]["author"]["evidence"]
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


async def settle(client, receipt, *categories):
    assert receipt["status"] == "classify", receipt
    return (await client.call_tool("classify_result", memos.classified(receipt, *categories))).structured_content


async def submit(client, run, text=memos.TEXT, **fields):
    memos.write(run, text, **fields)
    return await settle(client, (await client.call_tool("submit", {})).structured_content)


async def test_whole_memo_repairs_a_mechanical_rejection(scan_db):
    run = bind(scan_db)
    async with connected(run) as client:
        bad = memos.TEXT.replace("现金流波动", "现金流为9120.54亿元")
        memos.write(run, bad)
        receipt = (await client.call_tool("submit", {})).structured_content
        assert receipt["stage"] == "check" and "9120.54" in receipt["problems"][0]["problem"]
        assert (run.workspace.review / "submission/report.md").read_text() == bad
        assert (await client.call_tool("submit", {"edits": []})).is_error
        assert run.submission.memo == bad and run.draft_seq == 1
        assert (await submit(client, run))["status"] == "review"
        assert run.submission.memo == memos.TEXT and run.draft_seq == 2


@pytest.mark.parametrize("defect", ["extra_hash", "issue_location"])
async def test_same_session_mechanical_review_rebuttal_and_approval_flow(scan_db, defect):
    run = bind(scan_db)
    issue = {"text": "口径混淆", "evidence": "[T.op_cash]"}
    async with connected(run) as client:
        assert (await submit(client, run))["status"] == "review"
        invalid = ({"draft_sha256": "bad"} if defect == "extra_hash" else {"issues": [issue | {"where": "invented"}]})
        assert (await client.call_tool("review_submit", memos.APPROVE | invalid)).is_error
        for mark in ("[D0 p999 L1]", "[T.missing]", "[T.op_cash 1800-01-01]", "伪造"):
            assert (await client.call_tool("review_submit", memos.APPROVE | {"issues": [issue | {"evidence": mark}]})).is_error
        assert not run.review_rounds and not run.reviewed_seq
        receipt = await client.call_tool("review_submit", memos.APPROVE | {"issues": [issue]})
        blocked = await settle(client, receipt.structured_content, "basis")
        assert blocked["status"] == "rejected" and blocked["problems"][0]["id"] == "R1.1"
        assert (await client.call_tool("submit", {"responses": [{"issue": "R1.1"}]})).is_error
        memos.write(run, memos.TEXT.replace("波动", "较上期波动"))
        receipt = await client.call_tool("submit", {"responses": [{"issue": "R1.1", "reply": "核对了合并口径"}]})
        review = await settle(client, receipt.structured_content)
        assert "R1.1" in review["prompt"] and "核对了合并口径" in review["prompt"]
        with pytest.raises(ValueError, match="缺少独立复核"):
            run.finish()
        assert (await client.call_tool("review_submit", memos.APPROVE)).structured_content["status"] == "complete"
    report, problems, reviewed = run.finish()
    assert reviewed and not problems and "较上期波动" in report["memo"] and "responses" not in report


async def test_structurally_invalid_drafts_are_rejected_before_checking(scan_db):
    run = bind(scan_db)
    async with connected(run) as client:
        for change, key in [({"verdict": "bad"}, "verdict"), ({"valuation": {"not_priced": True}}, "valuation"),
                            ({"stance": {"action": "回避", "text": "bad"}}, "stance"),
                            ({"sources": [{"id": "D0"}]}, "sources"), ({"business": []}, "business"),
                            ({"forecasts": [{"low": True}]}, "forecasts")]:
            memos.write(run, **change)
            result = (await client.call_tool("submit", {})).structured_content
            assert result["status"] == "rejected" and result["problems"][0]["where"] == "decision.json"
            assert key in result["problems"][0]["problem"] and run.parsed is None


async def test_submitting_new_draft_after_approved_review_invalidates_reviewed_state(scan_db):
    run = bind(scan_db)
    async with connected(run) as client:
        assert (await submit(client, run))["status"] == "review"
        await client.call_tool("review_submit", memos.APPROVE)
        assert run.finish()[2]
        assert (await submit(client, run, gaps=["补证"]))["status"] == "review"
        with pytest.raises(ValueError, match="缺少独立复核"):
            run.finish()
        await client.call_tool("review_submit", memos.APPROVE)
        memos.write(run, "## 结论")
        assert (await client.call_tool("submit", {})).structured_content["status"] == "rejected"
        assert run.finish()[1] and not run.finish()[2]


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
        memos.write(run)
        result = await client.call_tool("submit", {})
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
        assert "周期利润正常化" not in (run.workspace.review / "company.md").read_text()
        identity = {"requested": {"provider": "openai-codex", "model": "gpt-6.2-sol"},
                    "actual": {"provider": "openai-codex", "model": "gpt-6.2-sol"}}
        c1 = (await client.call_tool("record_call", {
            "step": "author", "identity": identity, "usage": {"input": 100, "output": 10}, "seconds": 0.1,
            "stop_reason": "toolUse", "error_kind": None,
        })).structured_content["call_id"]

        memos.write(run, memos.TEXT.replace("现金转化", "9120.54亿元现金转化"))
        mech_reject = (await client.call_tool("submit", {})).structured_content
        assert mech_reject["status"] == "rejected" and mech_reject["stage"] == "check"

        c2 = (await client.call_tool("record_call", {
            "step": "author", "identity": identity, "usage": {"input": 20, "cacheRead": 90, "output": 8},
            "seconds": 0.1, "stop_reason": "toolUse", "error_kind": None,
        })).structured_content["call_id"]

        rev_receipt = await submit(client, run)
        assert rev_receipt["status"] == "review" and memos.TEXT in rev_receipt["prompt"]
        c3 = (await client.call_tool("record_call", {
            "step": "review", "identity": identity, "usage": {"input": 80, "output": 5}, "seconds": 0.1,
            "stop_reason": "toolUse", "error_kind": None,
        })).structured_content["call_id"]

        receipt = await client.call_tool("review_submit", memos.APPROVE | {
            "issues": [{"text": "现金流期间有误", "evidence": "[T.op_cash]"}]})
        rev_reject = await settle(client, receipt.structured_content, "fact")
        assert rev_reject["status"] == "rejected" and rev_reject["stage"] == "review"

        c4 = (await client.call_tool("record_call", {
            "step": "author", "identity": identity, "usage": {"input": 25, "cacheRead": 100, "output": 8},
            "seconds": 0.1, "stop_reason": "toolUse", "error_kind": None,
        })).structured_content["call_id"]

    rows = {r["id"]: r for r in scan_db.execute("SELECT * FROM calls WHERE run_id=?", (run.run_id,))}
    assert {k for k, row in rows.items() if row["step"] != "classify"} == {c1, c2, c3, c4}
    assert [row["step"] for row in rows.values()].count("classify") == 2
    for row in rows.values():
        assert tuple(row.keys()) == ("id", "run_id", "step", "usage", "seconds", "error", "created_at", "identity")
    assert [rows[cid]["step"] for cid in (c1, c2, c3, c4)] == ["author", "author", "review", "author"]
    assert "prompt_blocks" not in {row[0] for row in scan_db.execute("SELECT name FROM sqlite_master")}
    scan_db.commit()
    db_file = scan_db.execute("PRAGMA database_list").fetchone()[2]
    problems, counts = integrity.check(Path(db_file), tmp_path / "pdf")
    assert counts["calls"] == 6 and [p for p in problems if not p.startswith("PDF ")] == []


async def test_finish_review_format_tracks_current_round_review_calls(scan_db):
    run = bind(scan_db)
    async with connected(run) as client:
        assert (await submit(client, run))["status"] == "review"
        with pytest.raises(ValueError, match="缺少独立复核"):
            run.finish()
        await client.call_tool("record_call", {"step": "review", "usage": {}, "seconds": 0.1,
                                               "error_kind": None, "identity": {}, "stop_reason": "stop"})
        assert run.finish()[1][0]["type"] == "review_format"
        receipt = await client.call_tool("review_submit", memos.APPROVE | {
            "issues": [{"text": "重算", "evidence": ""}]})
        assert (await settle(client, receipt.structured_content, "calculation"))["status"] == "rejected"
        assert (await submit(client, run))["status"] == "review"
        with pytest.raises(ValueError, match="缺少独立复核"):
            run.finish()


async def test_later_review_keeps_prior_objection_and_ships_judgment(scan_db):
    run = bind(scan_db)
    async with connected(run) as client:
        first = await submit(client, run)
        issues = [{"text": "前一轮数字有误", "evidence": "[T.op_cash]"}]
        receipt = await client.call_tool("review_submit", memos.APPROVE | {"issues": issues})
        assert (await settle(client, receipt.structured_content, "fact"))["status"] == "rejected"
        second = await submit(client, run)
        assert "前一轮数字有误" not in first["prompt"] and "前一轮数字有误" in second["prompt"]
        issues = [{"text": "利润预测乐观", "evidence": "[T.revenue]"}]
        receipt = await client.call_tool("review_submit", memos.APPROVE | {"issues": issues})
        assert (await settle(client, receipt.structured_content, "judgment"))["status"] == "complete"
        report, problems, reviewed = run.finish()
        assert reviewed and [p["id"] for p in problems] == ["R2.1"]
        assert not problems[0]["blocking"] and problems[0]["where"] == "memo[2]"
        assert report["evidence_index"][2]["question_ids"] == ["R2.1"]
