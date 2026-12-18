"""Run-local MCP tools over the worker's evidence, draft and review ledger."""
import io
import json
import logging
import sqlite3
import time
from collections.abc import Callable
from copy import deepcopy
from typing import Annotated, Any, BinaryIO, Literal, NoReturn

import anyio
import jsonpatch
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError, best_match
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import MCPError
from pydantic import BaseModel, Field, PositiveInt, create_model

from a_share_research import agenda, db, forecasts, report, stance, valuation
from a_share_research.checking import check
from a_share_research.core.json_schema import strict_tool_schema
from a_share_research.drafts import program_valuation
from a_share_research.evidence import EvidenceError, projection
from a_share_research.material import Material
from a_share_research.model_profile import ActiveProfile, load_active
from a_share_research.prompts import render_prompt, schema_facts
from a_share_research.report import SourceDoc
from a_share_research.research_tools import EVIDENCE_TOOLS, TOOLS, EvidenceSession
from a_share_research.reviewing import ReviewFormatError, ReviewLedger, public_issues

log = logging.getLogger(__name__)
CONTEXT_URI = "research://run/context"
ERROR_KINDS = ("timeout", "provider_error", "pi_runtime", "incomplete:length", "incomplete", "empty_output", "invalid_output")


class ModelError(types.RequestParams):
    kind: Literal[*ERROR_KINDS]


def _object_schema(fields):
    return {"type": "object", "properties": fields, "required": list(fields),
            "additionalProperties": False}


def _tool(name, description, fields):
    return types.Tool(name=name, description=description, input_schema=_object_schema(fields))


RECORD_CALL_META_FIELDS = {
    "usage": {"type": ["object", "null"]},
    "seconds": {"type": "number", "minimum": 0}, "error_kind": {"enum": [None, *ERROR_KINDS]},
    "identity": {"type": "object"}, "stop_reason": {"type": ["string", "null"]},
}


def record_call_tool(stages):
    return _tool("record_call", "runner-only：记录一次实际模型请求用量元数据；仅供 runner 使用。", {
        "step": {"enum": list(stages)},
        **RECORD_CALL_META_FIELDS,
    })


class Input(BaseModel, extra="forbid", strict=True):
    pass


Text = Annotated[str, Field(min_length=1)]


def _exclusive(schema: dict) -> None:
    # These closed object shapes are disjoint. Advertise oneOf so pi retains host-validated plain calls.
    schema["oneOf"] = schema.pop("anyOf")


class Quote(Input):
    source: Text
    page: PositiveInt
    quote: Text
    source_code: Text | None = None
    source_period: Text | None = None


class TableRef(Input):
    ref: Text
    period: Text | None = None


type Cite = Annotated[Quote | TableRef, Field(json_schema_extra=_exclusive)]


class Claim(Input):
    text: Text
    cites: list[Cite]


class Scenario(Input):
    profit: list[float] = Field(min_length=3, max_length=3)
    exit_pe: float = Field(gt=0, le=valuation.MAX_EXIT_PE)
    probability: int = Field(ge=5, le=90)


Scenarios = create_model("Scenarios", __base__=Input, **dict.fromkeys(valuation.SCENARIOS, (Scenario, ...)))


class Priced(Input):
    basis: Literal["net_profit", "core_profit"]
    years: list[int] = Field(min_length=3, max_length=3)
    scenarios: Scenarios
    payout_pct: float = Field(ge=0, le=100)
    rationale: list[Claim] = Field(min_length=1)


class Unpriced(Input):
    not_priced: Claim
    next_evidence: Text


type Valuation = Annotated[Priced | Unpriced, Field(json_schema_extra=_exclusive)]


class Trigger(Input):
    metric: Text
    period: Text
    op: Literal[*stance.OPERATORS]
    value: float


class Stance(Claim):
    action: Literal[*stance.ACTIONS]
    add_trigger: Trigger | None = None


class Forecast(Input):
    metric: Text
    period: Text
    low: float
    high: float
    confidence: Literal[*forecasts.CONFIDENCE]


class Checkpoint(Claim):
    forecast: Forecast | None = None


class PriorStatus(Input):
    ref: Text
    status: Literal[*agenda.RISK_STATUSES, *agenda.CHECKPOINT_STATUSES]
    text: Text
    cites: list[Cite] | None = None


class DraftInput(Input):
    verdict: Literal[*report.VERDICTS]
    summary: Text
    gaps: list[str]
    valuation: Valuation | None = None
    stance: Stance | None = None
    sources: list[SourceDoc] | None = None
    risks: list[Claim]
    business: list[Claim]
    financial: list[Claim]
    checkpoints: list[Checkpoint] | None = None
    answer: list[Claim] | None = None
    methods: list[Claim] | None = None
    prior_status: list[PriorStatus] | None = None


class Rebuttal(Input):
    id: Text
    reason: Text
    evidence: list[Cite] = Field(min_length=1)


class DraftSubmission(Input):
    draft: DraftInput
    rebuttals: list[Rebuttal] | None = None


class PatchEdit(Input):
    op: Literal["add", "remove", "replace"]
    path: Text
    value: Any = Field(default=None, json_schema_extra=lambda s: s.pop("default", None))


class DraftRevision(Input):
    edits: list[PatchEdit]
    rebuttals: list[Rebuttal] | None = None


class ReviewIssue(Input):
    type: Literal["omission", "claim", "question"]
    where: Text
    problem: Text
    importance: Text
    changes_conclusion: bool
    evidence: list[Cite]


class Resolution(Input):
    id: Text
    reason: Text
    targets: list[Text] | None = None
    evidence: list[Cite] | None = None
    status: Literal["resolved", "unresolved", "dismissed"]


class RiskResolution(Input):
    id: Text
    reason: Text
    targets: list[Text] | None = None
    evidence: list[Cite]
    status: Literal["retained", "merged", "dismissed"]


class ReviewDecisionInput(Input):
    version: Literal[1]
    issues: list[ReviewIssue]
    resolutions: list[Resolution]
    risk_resolutions: list[RiskResolution]


SUBMISSION_SCHEMA = strict_tool_schema(DraftSubmission, omit_optional_nulls=True)
REVISION_SCHEMA = strict_tool_schema(DraftRevision, omit_optional_nulls=True)
DRAFT_SCHEMA = SUBMISSION_SCHEMA["properties"]["draft"]
REVIEW_SCHEMA = strict_tool_schema(ReviewDecisionInput, omit_optional_nulls=True)
CLAIM_ITEM_SCHEMA = DRAFT_SCHEMA["properties"]["risks"]["items"]
CITE_SCHEMA = CLAIM_ITEM_SCHEMA["properties"]["cites"]["items"]
VALUATION_SCHEMA = DRAFT_SCHEMA["properties"]["valuation"]
STANCE_SCHEMA = DRAFT_SCHEMA["properties"]["stance"]

CONTROL_TOOLS = [
    types.Tool(name="submit_draft",
               description="提交完整研究稿及可选 rebuttals，由程序无条件执行机械核查；通过后触发独立复核。",
               input_schema=SUBMISSION_SCHEMA),
    types.Tool(name="revise_draft",
               description="按 RFC 6902 JSON Patch 修改上一份提交稿（只用于修改上一份提交稿；edits 仅支持 add/remove/replace，path 是 JSON Pointer，例如 /risks/2/cites/0，数组末尾追加用 /-）；应用补丁后走与 submit_draft 相同的结构校验、机械核查与独立复核，可选附 rebuttals。",
               input_schema=REVISION_SCHEMA),
    types.Tool(name="review_decide", description="提交本轮完整复核决议。", input_schema=REVIEW_SCHEMA),
    record_call_tool(("author", "review")),
]
STAGE_TOOLS = {
    "author": {"evidence": sorted(EVIDENCE_TOOLS), "submit": "submit_draft", "revise": "revise_draft"},
    "review": {"evidence": [], "submit": "review_decide"},
}
VALIDATORS = {tool.name: Draft202012Validator(tool.input_schema) for tool in CONTROL_TOOLS}
_ONE_OF_HINTS = (
    (CITE_SCHEMA, "原文引文须含 source、page、quote，表格引文须含 ref（可选 period），二者不可混用且不可为 null"),
    (VALUATION_SCHEMA, "三情景须含 basis、years、scenarios、payout_pct、rationale 五项，或只含 not_priced 与 next_evidence，二者不可混用且不可为 null"),
)


def _one_of_detail(problem: ValidationError) -> ValidationError | None:
    # A foreign key rules out that branch's advice about missing fields.
    excluded = {e.schema_path[0] for e in problem.context
                if not e.path and e.validator == "additionalProperties"}
    candidates = [e for e in problem.context if e.schema_path[0] not in excluded]
    unambiguous = len({e.schema_path[0] for e in candidates}) == 1
    return max((e for e in candidates if e.path or unambiguous), key=lambda e: len(e.path), default=None)


def _schema_error(validator: Draft202012Validator, args: dict) -> str | None:
    problem = best_match(validator.iter_errors(args))
    if problem is None:
        return None
    # best_match can descend into a branch even when the payload mixes incompatible shapes.
    while problem.parent is not None and problem.parent.validator == "oneOf":
        problem = problem.parent
    guidance = ""
    while problem.validator == "oneOf":
        hint = next(hint for schema, hint in _ONE_OF_HINTS if schema == problem.schema)
        if not isinstance(problem.instance, dict):
            return f"{problem.json_path}: 须为对象。{hint}"
        detail = _one_of_detail(problem)
        if detail is None:
            return f"{problem.json_path}: {hint}"
        problem = detail
        guidance = f"。{hint}"
    return f"{problem.json_path}: {problem.message}{guidance}"


def _receipt(value, *, error=False):
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(value, ensure_ascii=False))],
        structured_content=value, is_error=error)


def _prompts(stage: str, **facts) -> dict[str, str]:
    """Separate cacheable stage instructions from run-specific user inputs."""
    return {"system_prompt": render_prompt(f"{stage}_system.j2"), "prompt": render_prompt(f"{stage}.j2", **facts)}


def _budget_view(model_calls: int | None, run_seconds: int | None) -> dict | None:
    if model_calls is None or run_seconds is None:
        return None
    duration = f"{run_seconds // 60} 分钟" if run_seconds % 60 == 0 else f"{run_seconds} 秒"
    return {"model_calls": model_calls, "run_duration": duration}


def author_prompt(material: Material, *, material_block: str,
                  model_calls: int | None = None, run_seconds: int | None = None) -> dict[str, str]:
    latest = max(material.extra["catalog"].items(), key=lambda item: item[1].get("period", ""), default=None)
    cards = [m["title"] for m in material.extra.get("method_catalog", []) if "card" in m]
    return _prompts("author", latest=latest if latest and latest[1].get("period", "") > material.doc.period else None,
                    cards=cards, budget=_budget_view(model_calls, run_seconds),
                    material_block=material_block, **schema_facts(material))


def review_prompt(material: Material, report: dict, review_request: dict, *,
                  material_block: str, valuation: str) -> dict[str, str]:
    return _prompts("review", review_request=json.dumps(review_request, ensure_ascii=False),
                    report=json.dumps(report, ensure_ascii=False, indent=1),
                    program_valuation=valuation, material_block=material_block,
                    # Only the reviewer judges absence claims; the author already saw each tool result.
                    searches=material.extra.get("announcement_searches") or [])


def review_followup_prompt(report: dict, review_request: dict, *, valuation: str, sources: dict,
                           rows: list[dict], searches: list[dict]) -> dict[str, str]:
    """A later round in the same reviewer session: only what changed since the reviewer last saw the material."""
    return {"system_prompt": render_prompt("review_system.j2"),
            "prompt": render_prompt("review_followup.j2", review_request=json.dumps(review_request, ensure_ascii=False),
                                    report=json.dumps(report, ensure_ascii=False, indent=1),
                                    program_valuation=valuation, searches=searches,
                                    sources=json.dumps(sources, ensure_ascii=False) if sources else "",
                                    rows=json.dumps(rows, ensure_ascii=False) if rows else "")}


def _review_basis(material: Material) -> dict:
    return {"sources": projection(material.source_registry()),
            "rows": {r["id"]: json.dumps(r, ensure_ascii=False, sort_keys=True) for r in material.table},
            "searches": len(material.extra.get("announcement_searches") or [])}


def _material_delta(before: dict, after: dict, searches: list[dict]) -> dict:
    """Sources with newly read pages (only those pages), new or changed table rows, and new searches."""
    sources = {}
    for key, source in after["sources"].items():
        old = before["sources"].get(key)
        if old == source:
            continue
        if old:
            source = source | {"pages": {p: text for p, text in source["pages"].items() if old["pages"].get(p) != text}}
        sources[key] = source
    rows = [json.loads(row) for key, row in after["rows"].items() if before["rows"].get(key) != row]
    return {"sources": sources, "rows": rows, "searches": searches[before["searches"]:]}


def _valuation_summary(draft: dict, material: Material) -> dict | None:
    summary = valuation.program_summary(draft.get("valuation"), material.table, material.market_date)
    return None if not summary or "error" in summary else summary


class ResearchSession:
    """One worker run over its evidence session, draft gate and review ledger."""

    def __init__(self, conn: sqlite3.Connection, run_id: int, material: Material, ledger: ReviewLedger, *,
                 effective_model_call_limit: int | None = None,
                 deadline: float | None = None, active_profile: ActiveProfile | None = None):
        self.conn, self.run_id, self.material, self.ledger = conn, run_id, material, ledger
        self.active_profile = load_active() if active_profile is None else active_profile
        self.effective_model_call_limit = effective_model_call_limit
        self.deadline = deadline
        self.profile_sha256 = self.active_profile.sha256
        self.evidence = EvidenceSession(conn, run_id, material)
        self.stage = "author"
        self.draft: dict | None = None
        self._raw_draft: dict | None = None
        self.draft_seq = 0
        self.reviewed_seq: int | None = None
        self.problems: list[dict] = []
        self.failure: dict | None = None
        self.last_error_kind: str | None = None
        self._review_calls = 0
        self._material_blocks: dict[bool, str] = {}
        self._reviewed_material: dict | None = None
        self._server = self._build_server()

    def material_block(self, *, include_methods: bool = True):
        # Evidence tools can change tables, sources, methods and gaps; traces alone
        # are not part of the prompt. Invalidate after each tool execution.
        if include_methods not in self._material_blocks:
            self._material_blocks[include_methods] = self.material.prompt_block(include_methods=include_methods)
        return self._material_blocks[include_methods]

    def _stage(self, stage: str) -> None:
        self.evidence.flush()
        self.stage = stage
        db.update_run(self.conn, self.run_id, step=stage)

    def _context(self):
        block = self.material_block()
        limits = self.active_profile.profile.limits
        calls = limits.model_calls if self.effective_model_call_limit is None else min(
            self.effective_model_call_limit, limits.model_calls)
        return {"run_id": self.run_id, "material_block": block, "question": self.material.extra.get("question", ""),
                **author_prompt(self.material, material_block=block, model_calls=calls, run_seconds=limits.run_seconds),
                "profile_sha256": self.profile_sha256, "stage_tools": STAGE_TOOLS,
                "effective_model_call_limit": self.effective_model_call_limit,
                "remaining_ms": max(0, int((self.deadline - time.monotonic()) * 1000)) if self.deadline is not None else None}

    def _check_submission(self, draft: dict, rebuttals: list[dict] | None) -> tuple[dict, list[dict], dict | None]:
        candidate = dict(draft)
        candidate.pop("repair_rebuttals", None)
        rebuttal_problems: list[dict] = []
        if rebuttals:
            pending_ids = {p["id"] for p in self.ledger.pending() if p.get("id")}
            seen: set[str] = set()
            for i, note in enumerate(rebuttals):
                if note["id"] not in pending_ids or note["id"] in seen or not note["reason"].strip():
                    rebuttal_problems.append({
                        "where": f"rebuttals[{i}]",
                        "type": "rebuttal",
                        "problem": f"rebuttals[{i}] 须含唯一的未解决问题 id、非空 reason、非空出处对象数组 evidence；不能自行指定解决状态",
                    })
                else:
                    seen.add(note["id"])
            candidate["repair_rebuttals"] = list(rebuttals)
        problems = rebuttal_problems + check(candidate, self.material)
        return candidate, problems, _valuation_summary(candidate, self.material)

    def _submit(self, draft: dict, rebuttals: list[dict] | None = None) -> dict:
        raw = deepcopy(draft)
        candidate, problems, summary = self._check_submission(draft, rebuttals)
        self._raw_draft = raw
        self.draft = candidate
        self.draft_seq += 1
        self.reviewed_seq = None
        if problems:
            self.problems = problems + self.ledger.pending()
            if any(p.get("type") == "source_input" for p in self.problems):
                self._stage("check")
                return {"status": "failed", "problems": public_issues(self.problems)}
            return {"status": "rejected", "stage": "check", "problems": public_issues(self.problems),
                    "pending_issues": public_issues(self.ledger.pending()), "program_valuation": summary}
        self.problems = []
        self._stage("review")
        self._review_calls = 0
        request = self.ledger.request(candidate)
        valuation_text = program_valuation(candidate, self.material)
        before, self._reviewed_material = self._reviewed_material, _review_basis(self.material)
        if before is None:
            prompts = review_prompt(self.material, candidate, request, valuation=valuation_text,
                                    material_block=self.material_block(include_methods=False))
        else:
            prompts = review_followup_prompt(candidate, request, valuation=valuation_text, **_material_delta(
                before, self._reviewed_material, self.material.extra.get("announcement_searches") or []))
        return {"status": "review", **prompts}

    def _revise(self, args: dict) -> types.CallToolResult:
        if self._raw_draft is None:
            return _receipt({"error": "还没有可修改的上一份提交稿，请先调用 submit_draft 提交完整稿件。"}, error=True)
        edits = args["edits"]
        candidate = deepcopy(self._raw_draft)
        for i, edit in enumerate(edits):
            try:
                candidate = jsonpatch.JsonPatch([edit]).apply(candidate, in_place=True)
            except (jsonpatch.JsonPatchException, jsonpatch.JsonPointerException) as exc:
                # The library message can quote the whole draft; keep only the failing pointer.
                detail = str(exc).split(" not found in ", 1)[0]
                return _receipt({"error": f"edits[{i}] ({edit['op']} {edit['path']}): {detail}"}, error=True)
        submission = {"draft": candidate} | ({"rebuttals": args["rebuttals"]} if "rebuttals" in args else {})
        if message := _schema_error(VALIDATORS["submit_draft"], submission):
            return _receipt({"error": f"补丁应用后草稿结构无效：{message}"}, error=True)
        return _receipt(self._submit(candidate, args.get("rebuttals")))

    def _review(self, args: dict) -> dict:
        if self.stage != "review" or self.draft is None or self.reviewed_seq is not None:
            raise ReviewFormatError("请先提交一份通过机械核查、等待复核的报告")
        self.problems = self.ledger.accept(args, self.draft, self.material.source_registry(), self.material.table)
        self.reviewed_seq = self.draft_seq
        # Non-blocking issues ship as named gaps (drafts.open_questions) instead of costing another round.
        if self.ledger.blocking():
            self.ledger.protect_risks(self.draft)
            self._stage("author")
            return {"status": "rejected", "stage": "review", "problems": public_issues(self.problems),
                    "program_valuation": _valuation_summary(self.draft, self.material)}
        return {"status": "complete", "problems": []}

    def _record_call(self, args):
        step = args["step"]
        identity = args["identity"] | {"stop_reason": args["stop_reason"]}
        kind = args["error_kind"]
        with db.transaction(self.conn):
            call_id = db.log_call(self.conn, self.run_id, step,
                                  usage=args["usage"], seconds=args["seconds"],
                                  error=f"模型阶段未完成（{kind}）" if kind else None, identity=identity)
        if step == "review":
            self._review_calls += 1
        self.last_error_kind = kind
        return {"call_id": call_id}

    def finish(self) -> tuple[dict, list[dict], bool]:
        """Require the final draft to match the latest accepted review sequence."""
        if self.failure:
            raise RuntimeError(self.failure["message"])
        problems = self.problems
        if self.reviewed_seq is None and not problems and self.stage == "review" and self._review_calls > 0:
            # Pi may reject tool arguments locally, before review_decide reaches the worker.
            problems = self.ledger.pending() + [{"where": "review", "type": "review_format", "problem": "复核未提交有效的整轮决议"}]
        missing = "研究未提交稿件或终稿缺少独立复核"
        if self.draft is None:
            raise ValueError(missing)
        reviewed = self.draft_seq > 0 and self.reviewed_seq == self.draft_seq
        if not reviewed and not problems:
            raise ValueError(missing)
        db.save_material(self.conn, self.run_id, self.material.snapshot())
        return self.draft, problems, reviewed

    def _call(self, name, args):
        if name == "record_call":
            return _receipt(self._record_call(args))
        if name == "review_decide":
            return _receipt(self._review(args))
        if name == "revise_draft":
            return self._revise(args)
        if name == "submit_draft":
            return _receipt(self._submit(args["draft"], args.get("rebuttals")))
        try:
            value, failed = self.evidence.call(name, args, self.stage)
            return _receipt(value, error=failed)
        finally:
            self._material_blocks.clear()

    async def _abort(self, category, exc) -> NoReturn:
        self.failure = {"category": category, "stage": self.stage, "message": str(exc)}
        self._fatal_error = exc
        self._scope.cancel()
        await anyio.sleep_forever()

    def _build_server(self):
        catalog = {tool.name: tool for tool in CONTROL_TOOLS}
        catalog.update({s["name"]: types.Tool(name=s["name"], description=s["description"], input_schema=s["parameters"])
                        for s in TOOLS})
        resource = types.Resource(uri=CONTEXT_URI, name="run_context", mime_type="application/json")

        async def list_tools(ctx, params):
            return types.ListToolsResult(tools=list(catalog.values()))

        async def call_tool(ctx, params):
            name, args = params.name, params.arguments or {}
            if name not in catalog:
                raise MCPError(types.INVALID_PARAMS, f"工具 {name} 不可用；请用 tools/list 查询本次工具集")
            try:
                if name in VALIDATORS and (message := _schema_error(VALIDATORS[name], args)):
                    if name == "record_call":
                        raise ValueError("调用审计字段无效：" + message.partition(": ")[0])
                    if name == "review_decide":
                        raise ReviewFormatError(message)
                    return _receipt({"error": message}, error=True)
                return self._call(name, args)
            except ReviewFormatError as exc:
                if self.stage == "review" and self.reviewed_seq is None:
                    self.problems = self.ledger.pending() + [{"where": "review", "type": "review_format", "problem": str(exc)}]
                return _receipt({"error": str(exc)}, error=True)
            except EvidenceError as exc:
                await self._abort("source_input", exc)
            except Exception:
                log.exception("run %s failed in %s", self.run_id, name)
                await self._abort("pipeline_error", RuntimeError("研究服务执行失败，请核对阶段记录"))

        async def list_resources(ctx, params):
            return types.ListResourcesResult(resources=[resource])

        async def read_resource(ctx, params):
            if str(params.uri) != CONTEXT_URI:
                raise MCPError(types.INVALID_PARAMS, "当前 run 的上下文位于 " + CONTEXT_URI)
            try:
                value = self._context()
            except EvidenceError as exc:
                await self._abort("source_input", exc)
            self._stage(self.stage)
            return types.ReadResourceResult(contents=[types.TextResourceContents(
                uri=resource.uri, mime_type=resource.mime_type, text=json.dumps(value, ensure_ascii=False))])

        server = Server("a-share-research", on_list_tools=list_tools, on_call_tool=call_tool,
                        on_list_resources=list_resources, on_read_resource=read_resource)

        async def model_error(ctx, params):
            self.last_error_kind = params.kind
            return types.EmptyResult()

        server.add_request_handler("research/model_error", ModelError, model_error)
        return server

    async def serve(self, read_stream, write_stream):
        """Serve MCP until EOF or a fatal run error; the latter also remains on failure for the worker."""
        try:
            with anyio.CancelScope() as self._scope:
                await self._server.run(read_stream, write_stream, self._server.create_initialization_options())
            if self.failure:
                raise self._fatal_error
        except EvidenceError as exc:
            self.failure = {"category": "source_input", "stage": self.stage, "message": str(exc)}
            self.conn.execute(
                "UPDATE runs SET identity=json_set(coalesce(identity, '{}'), '$.failure', json(?)) WHERE id=?",
                (json.dumps(self.failure, ensure_ascii=False), self.run_id))
            raise
        finally:
            self.evidence.flush()


def _is_only_broken_pipe(exc: BaseException) -> bool:
    if isinstance(exc, BrokenPipeError):
        return True
    if isinstance(exc, BaseExceptionGroup):
        return all(_is_only_broken_pipe(item) for item in exc.exceptions)
    return False


async def serve_stdio(session: ResearchSession, child_stdout: BinaryIO, child_stdin: BinaryIO, *,
                      terminate: Callable[[], None]):
    """Serve a Popen child's binary pipes. EOF from the child ends the session."""
    failure = None
    completed = False
    try:
        with (io.TextIOWrapper(child_stdout, encoding="utf-8") as rd,
              io.TextIOWrapper(child_stdin, encoding="utf-8", line_buffering=True) as wr):
            async with stdio_server(stdin=anyio.wrap_file(rd), stdout=anyio.wrap_file(wr)) as streams:
                try:
                    await session.serve(*streams)
                    completed = True
                except anyio.get_cancelled_exc_class():
                    # A failed pipe task cancels the session; its group carries the actual error.
                    raise
                except BaseException as exc:
                    failure = exc
                    # Release the SDK's blocking pipe reader on failure or worker deadline.
                    terminate()
    except (BrokenPipeError, ExceptionGroup) as exc:
        if not (completed and failure is None and _is_only_broken_pipe(exc)):
            raise
    finally:
        # Killing the peer can also break an SDK shutdown write. Preserve the run's actual cause.
        if failure is not None:
            raise failure from None
