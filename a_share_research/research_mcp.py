"""Run-local MCP tools over the worker's evidence, draft and review ledger."""
import argparse
import hashlib
import io
import json
import logging
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from typing import BinaryIO, Literal, NoReturn

import anyio
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError, best_match
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import MCPError

from a_share_research import agenda, db, forecasts, report, stance, valuation
from a_share_research.checking import check
from a_share_research.drafts import REPAIR_SECTIONS, RepairFormatError, indexed_draft, merge_repair_patch, program_valuation
from a_share_research.evidence import EvidenceError
from a_share_research.material import Material, replay_material
from a_share_research.model_profile import ActiveProfile, load_active
from a_share_research.prompts import output_schema, render_prompt, schema_facts
from a_share_research.research_tools import TOOLS, TOOL_VALIDATORS, EvidenceSession
from a_share_research.reviewing import ReviewFormatError, ReviewLedger, digest

log = logging.getLogger(__name__)
CONTEXT_URI = "research://run/context"
ERROR_KINDS = ("timeout", "provider_error", "pi_runtime", "incomplete:length", "incomplete", "empty_output", "invalid_output")


class AcquisitionStop(types.RequestParams):
    reason: Literal["time_limit", "tool_limit", "no_new_evidence", "round_limit", "fetch_limit", "model_limit"]


class ModelError(types.RequestParams):
    kind: Literal[*ERROR_KINDS]


def _object_schema(fields, *, required=None):
    return {"type": "object", "properties": fields, "required": list(fields if required is None else required),
            "additionalProperties": False}


def _array_schema(items):
    return {"type": "array", "items": items}


def _tool(name, description, fields):
    return types.Tool(name=name, description=description, input_schema=_object_schema(fields))


def record_call_tool(stages):
    return _tool("record_call", "runner-only：记录一次实际模型请求；仅供 runner 使用。", {
        "step": {"enum": list(stages)},
        "messages": {"type": "array"}, "tools": {"type": "array"},
        "response": {"type": ["object", "string", "null"]}, "usage": {"type": ["object", "null"]},
        "seconds": {"type": "number", "minimum": 0}, "error_kind": {"enum": [None, *ERROR_KINDS]},
        "identity": {"type": "object"}, "stop_reason": {"type": ["string", "null"]}})


_TEXT = {"type": "string", "minLength": 1}
CITE_SCHEMA = {"oneOf": [
    _object_schema({"source": _TEXT, "page": {"type": "integer", "minimum": 1}, "quote": _TEXT,
                    "source_code": _TEXT, "source_period": _TEXT}, required=("source", "page", "quote")),
    _object_schema({"ref": _TEXT, "period": _TEXT}, required=("ref",)),
]}
_CITES = _array_schema(CITE_SCHEMA)
_CLAIM_FIELDS = {"text": _TEXT, "cites": _CITES}
CLAIM_ITEM_SCHEMA = _object_schema(_CLAIM_FIELDS)
_SCENARIO_SCHEMA = _object_schema({
    "profit": _array_schema({"type": "number"}) | {"minItems": 3, "maxItems": 3},
    "exit_pe": {"type": "number", "exclusiveMinimum": 0, "maximum": valuation.MAX_EXIT_PE},
    "probability": {"type": "integer", "minimum": 5, "maximum": 90},
})
VALUATION_SCHEMA = {"oneOf": [
    _object_schema({
        "basis": {"enum": ["net_profit", "core_profit"]},
        "years": _array_schema({"type": "integer"}) | {"minItems": 3, "maxItems": 3},
        "scenarios": _object_schema(dict.fromkeys(valuation.SCENARIOS, _SCENARIO_SCHEMA)),
        "payout_pct": {"type": "number", "minimum": 0, "maximum": 100},
        "rationale": _array_schema(CLAIM_ITEM_SCHEMA) | {"minItems": 1},
    }),
    _object_schema({"not_priced": CLAIM_ITEM_SCHEMA, "next_evidence": _TEXT}),
]}
STANCE_SCHEMA = _object_schema({
    "action": {"enum": list(stance.ACTIONS)}, **_CLAIM_FIELDS,
    "add_trigger": _object_schema({"metric": _TEXT, "period": _TEXT, "op": {"enum": list(stance.OPERATORS)},
                                   "value": {"type": "number"}}),
}, required=("action", "text", "cites"))
_CHECKPOINT_ITEM_SCHEMA = _object_schema({
    **_CLAIM_FIELDS,
    "forecast": _object_schema({"metric": _TEXT, "period": _TEXT, "low": {"type": "number"}, "high": {"type": "number"},
                                "confidence": {"type": "integer", "enum": list(forecasts.CONFIDENCE)}}),
}, required=_CLAIM_FIELDS)
_PRIOR_ITEM_SCHEMA = _object_schema({
    "ref": _TEXT, "status": {"enum": list(dict.fromkeys((*agenda.RISK_STATUSES, *agenda.CHECKPOINT_STATUSES)))},
    **_CLAIM_FIELDS,
}, required=("ref", "status", "text"))

_REPLACEABLE_FIELDS = {
    "verdict": {"enum": list(report.VERDICTS)}, "summary": _TEXT, "gaps": _array_schema({"type": "string"}),
    "valuation": VALUATION_SCHEMA, "stance": STANCE_SCHEMA,
}
DRAFT_SCHEMA = _object_schema({
    **_REPLACEABLE_FIELDS, **dict.fromkeys(REPAIR_SECTIONS, _array_schema(CLAIM_ITEM_SCHEMA)),
    "checkpoints": _array_schema(_CHECKPOINT_ITEM_SCHEMA), "prior_status": _array_schema(_PRIOR_ITEM_SCHEMA),
}, required=(*report.PUBLISHED_REQUIRED_FIELDS, "gaps"))

# A regular entry has the same shape as a checkpoint without a forecast.
PATCH_ITEM_SCHEMA = {"oneOf": [_CHECKPOINT_ITEM_SCHEMA, _PRIOR_ITEM_SCHEMA]}
PATCH_SCHEMA = _object_schema({
    **_REPLACEABLE_FIELDS,
    "ops": _array_schema({"oneOf": [
        _object_schema({"op": {"const": "delete"}, "where": _TEXT}),
        _object_schema({"op": {"enum": ["replace", "add"]}, "where": _TEXT, "value": PATCH_ITEM_SCHEMA}),
    ]}),
    "rebuttals": _array_schema(_object_schema({"id": _TEXT, "reason": _TEXT, "evidence": _CITES | {"minItems": 1}})),
}, required=())

_DECISION_FIELDS = {"id": _TEXT, "reason": _TEXT, "targets": _array_schema(_TEXT), "evidence": _CITES}
CONTROL_TOOLS = [
    _tool("submit_draft", "提交完整研究稿，由程序核查并绑定本次材料。", {"draft": DRAFT_SCHEMA}),
    _tool("review_decide", "提交绑定本轮草稿与材料的完整复核决议。", {
        "version": {"type": "integer", "const": 1}, "draft_sha256": _TEXT, "material_sha256": _TEXT,
        "issues": _array_schema(_object_schema({"type": {"enum": ["omission", "claim", "question"]}, "where": _TEXT,
                                                "problem": _TEXT, "importance": _TEXT, "evidence": _CITES})),
        "resolutions": _array_schema(_object_schema(
            {**_DECISION_FIELDS, "status": {"enum": ["resolved", "unresolved", "dismissed"]}},
            required=("id", "status", "reason"))),
        "risk_resolutions": _array_schema(_object_schema(
            {**_DECISION_FIELDS, "status": {"enum": ["retained", "merged", "dismissed"]}},
            required=("id", "status", "reason", "evidence"))),
    }),
    _tool("submit_patch", "按原稿索引提交原子补丁，可含 ops/verdict/summary/gaps/valuation/stance/rebuttals。", {
        "patch": PATCH_SCHEMA}),
    record_call_tool(("explore", "compose", "review", "repair")),
]
VALIDATORS = {tool.name: Draft202012Validator(tool.input_schema) for tool in CONTROL_TOOLS} | TOOL_VALIDATORS
_DRAFT_VALIDATOR = Draft202012Validator(DRAFT_SCHEMA)
_ONE_OF_HINTS = (
    (CITE_SCHEMA, "原文引文须含 source、page、quote，表格引文须含 ref（可选 period），二者不可混用且不可为 null"),
    (VALUATION_SCHEMA, "三情景须含 basis、years、scenarios、payout_pct、rationale 五项，或只含 not_priced 与 next_evidence，二者不可混用且不可为 null"),
    (PATCH_SCHEMA["properties"]["ops"]["items"], "delete 仅含 op、where；replace/add 须含 op、where、value"),
    (PATCH_ITEM_SCHEMA, "常规/检查点条目须含 text 与 cites（checkpoints 可选 forecast），prior_status 条目须含 ref、status、text"),
)


def _one_of_detail(problem: ValidationError) -> ValidationError | None:
    # A foreign key or a different op rules out that branch's advice about missing fields.
    excluded = {e.schema_path[0] for e in problem.context
                if (not e.path and e.validator == "additionalProperties")
                or (list(e.path) == ["op"] and e.validator in ("const", "enum"))}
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
    """The system prompt holds the stage's instructions and the user prompt this run's inputs, so the provider
    can cache the instructions across calls."""
    return {"system_prompt": render_prompt(f"{stage}_system.j2"), "prompt": render_prompt(f"{stage}.j2", **facts)}


def explore_prompt(material: Material, *, material_block: str) -> dict[str, str]:
    latest = max(material.extra["catalog"].items(), key=lambda item: item[1].get("period", ""), default=None)
    cards = [m["title"] for m in material.extra.get("method_catalog", []) if "card" in m]
    return _prompts("explore", latest=latest if latest and latest[1].get("period", "") > material.doc.period else None,
                    cards=cards, material_block=material_block,
                    **schema_facts(material))


def compose_prompt(material: Material, *, material_block: str) -> dict[str, str]:
    return _prompts("compose", material_block=material_block,
                    **schema_facts(material))


def review_prompt(material: Material, report: dict, binding: dict, *,
                  material_block: str, valuation: str) -> dict[str, str]:
    return _prompts("review", binding=json.dumps(binding, ensure_ascii=False),
                    report=json.dumps(report, ensure_ascii=False, indent=1),
                    program_valuation=valuation,
                    material_block=material_block,
                    # Only the reviewer judges absence claims; the author already saw each tool result.
                    searches=material.extra.get("announcement_searches") or [])


def repair_prompt(report: dict, problems: list[dict], *, acquire: bool,
                  material_block: str, valuation: str) -> dict[str, str]:
    return _prompts("repair", acquire=acquire, problems=json.dumps(problems, ensure_ascii=False, indent=1),
                    indexed_report=json.dumps(indexed_draft(report), ensure_ascii=False, indent=1),
                    program_valuation=valuation,
                    material_block=material_block)


class ResearchSession:
    """One worker run. A standalone session uses a frozen snapshot and only an in-memory ledger."""

    def __init__(self, conn: sqlite3.Connection, run_id: int, material: Material, ledger: ReviewLedger, *,
                 replay_sha256: str | None = None, effective_model_call_limit: int | None = None,
                 deadline: float | None = None, profile_sha256: str | None = None,
                 active_profile: ActiveProfile | None = None,
                 standalone: bool = False):
        self.conn, self.run_id, self.material, self.ledger = conn, run_id, material, ledger
        self.replay_sha256 = replay_sha256
        if standalone and replay_sha256 is None:
            raise ValueError("独立会话需要来源 run 的冻结材料哈希")
        self.standalone = standalone
        self.active_profile = load_active() if active_profile is None else active_profile
        self.effective_model_call_limit = effective_model_call_limit
        self.deadline = deadline
        self.profile_sha256 = self.active_profile.sha256 if profile_sha256 is None else profile_sha256
        self.evidence = None if self.replay_sha256 is not None else EvidenceSession(conn, run_id, material)
        self.stage = "compose" if self.evidence is None else "explore"
        self.draft: dict | None = None
        self.problems: list[dict] = []
        self.reviewed_binding: tuple[str, str] | None = None
        self.failure: dict | None = None
        self.last_error_kind: str | None = None
        self._chains: dict[str, tuple[int, str]] = {}
        self._material_block: str | None = None
        self._server = self._build_server()

    def flush(self):
        if self.evidence is not None:
            self.evidence.flush()

    def material_block(self):
        # Evidence tools can change tables, sources, methods and gaps; traces alone
        # are not part of the prompt. Invalidate after each tool execution.
        if self._material_block is None:
            self._material_block = self.material.prompt_block()
        return self._material_block

    def _stage(self, stage):
        self.flush()
        self.stage = stage
        if not self.standalone:
            db.update_run(self.conn, self.run_id, step=stage)

    def _context(self):
        return {"run_id": self.run_id, "mode": "replay" if self.evidence is None else "run",
                "material_block": self.material_block(), "question": self.material.extra.get("question", ""),
                **(compose_prompt(self.material, material_block=self.material_block()) if self.evidence is None
                   else explore_prompt(self.material, material_block=self.material_block())),
                "output_schema": output_schema(self.material), "profile_sha256": self.profile_sha256,
                "effective_model_call_limit": self.effective_model_call_limit,
                "remaining_ms": max(0, int((self.deadline - time.monotonic()) * 1000)) if self.deadline is not None else None}

    def _repair_input(self):
        self.ledger.protect_risks(self.draft)
        self._stage("repair")
        self._chains.pop("repair", None)
        return {"status": "repair", **repair_prompt(
            self.draft, self.problems, acquire=self.evidence is not None,
            material_block=self.material_block(), valuation=program_valuation(self.draft, self.material))}

    def _submit(self, draft):
        self.draft = draft
        self.reviewed_binding = None
        self.problems = check(draft, self.material)
        if self.problems:
            self.problems.extend(self.ledger.pending())
            if any(p.get("type") == "source_input" for p in self.problems):
                self._stage("check")
                return {"status": "failed", "problems": self.problems}
            return self._repair_input()
        self._stage("review")
        self._chains.pop("review", None)
        binding = self.ledger.request(draft, self.material.snapshot()["sha256"])
        return {"status": "review", **review_prompt(
            self.material, draft, binding, material_block=self.material_block(),
            valuation=program_valuation(draft, self.material))}

    def _review(self, args):
        if self.stage != "review" or self.draft is None or self.reviewed_binding is not None:
            raise ReviewFormatError("请先提交一份通过机械核查、等待复核的报告")
        sha = self.material.snapshot()["sha256"]
        self.problems = self.ledger.accept(args, self.draft, self.material.source_registry(), self.material.table, sha)
        self.reviewed_binding = (args["draft_sha256"], sha)
        return self._repair_input() if self.problems else {"status": "complete", "problems": []}

    def _record_call(self, args):
        step = args["step"]
        prompt = json.dumps({"messages": args["messages"], "tools": args["tools"]}, ensure_ascii=False)
        identity = args["identity"] | {"stop_reason": args["stop_reason"],
                                       "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest()}
        response, kind = args["response"], args["error_kind"]
        if kind:
            response = None
        elif isinstance(response, dict):
            response = json.dumps(response, ensure_ascii=False)
        with db.transaction(self.conn):
            call_id = db.log_call(self.conn, self.run_id, step, prompt,
                                  response=response, usage=args["usage"], seconds=args["seconds"],
                                  error=f"模型阶段未完成（{kind}）" if kind else None, identity=identity,
                                  base=self._chains.get(step), block=self.material_block())
        self._chains[step] = (call_id, prompt)
        self.last_error_kind = kind
        return {"call_id": call_id}

    def _verify_replay(self):
        if self.replay_sha256 is not None and self.material.snapshot()["sha256"] != self.replay_sha256:
            raise EvidenceError("重放结束时材料哈希与冻结快照不一致")

    def result(self) -> dict:
        """Return the final draft for the worker's existing delivery gate, including failed reports."""
        self.flush()
        self._verify_replay()
        if self.failure:
            raise RuntimeError(self.failure["message"])
        reviewed = self.reviewed_binding is not None and self.reviewed_binding == (
            digest(self.draft), self.material.snapshot()["sha256"])
        problems = self.problems
        if self.reviewed_binding is None and not problems and self.stage == "review" and "review" in self._chains:
            # Pi may reject tool arguments locally, before review_decide reaches the worker.
            problems = self.ledger.pending() + [{"where": "review", "type": "review_format", "problem": "复核未提交有效的整轮决议"}]
        if self.draft is None or not reviewed and not problems:
            raise ValueError("研究未提交稿件或终稿缺少绑定本次材料的独立复核")
        return {"draft": self.draft, "problems": problems, "reviewed": reviewed}

    def _call(self, name, args):
        if name == "record_call":
            return _receipt(self._record_call(args))
        if name == "review_decide":
            return _receipt(self._review(args))
        if name == "submit_draft":
            return _receipt(self._submit(args["draft"]))
        if name == "submit_patch":
            if self.draft is None or self.stage != "repair":
                raise RepairFormatError("须先提交原稿并取得待修补问题")
            merged = merge_repair_patch(self.draft, args["patch"], self.problems, self.material)
            draft_fields = {k: v for k, v in merged.items() if k != "repair_rebuttals"}
            if message := _schema_error(_DRAFT_VALIDATOR, draft_fields):
                raise RepairFormatError("合并后的草稿格式无效：" + message)
            return _receipt(self._submit(merged))
        try:
            value, failed = self.evidence.call(name, args, self.stage, validated=True)
            return _receipt(value, error=failed)
        finally:
            self._material_block = None

    async def _abort(self, category, exc) -> NoReturn:
        self.failure = {"category": category, "stage": self.stage, "message": str(exc)}
        self._fatal_error = exc
        self._scope.cancel()
        await anyio.sleep_forever()

    def _build_server(self):
        catalog = {tool.name: tool for tool in CONTROL_TOOLS if tool.name != "record_call" or not self.standalone}
        evidence_tools = {s["name"]: types.Tool(name=s["name"], description=s["description"], input_schema=s["parameters"])
                          for s in TOOLS} if self.evidence is not None else {}
        catalog.update(evidence_tools)
        resource = types.Resource(uri=CONTEXT_URI, name="run_context", mime_type="application/json")

        async def list_tools(ctx, params):
            return types.ListToolsResult(tools=list(catalog.values()))

        async def call_tool(ctx, params):
            name, args = params.name, params.arguments or {}
            if name not in catalog:
                raise MCPError(types.INVALID_PARAMS, f"工具 {name} 不可用；请用 tools/list 查询本次工具集")
            try:
                if message := _schema_error(VALIDATORS[name], args):
                    if name == "record_call":
                        raise ValueError("调用审计字段无效：" + message.partition(": ")[0])
                    if name == "review_decide":
                        raise ReviewFormatError(message)
                    return _receipt({"result": {"error": message}, "evidence_delta": 0, "charged": False}
                                    if name in evidence_tools else {"error": message}, error=True)
                return self._call(name, args)
            except ReviewFormatError as exc:
                if self.stage == "review" and self.reviewed_binding is None:
                    self.problems = self.ledger.pending() + [{"where": "review", "type": "review_format", "problem": str(exc)}]
                return _receipt({"error": str(exc)}, error=True)
            except RepairFormatError as exc:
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
        if self.evidence is not None:
            async def stop(ctx, params):
                if self.stage not in ("explore", "repair"):
                    raise MCPError(types.INVALID_PARAMS, "当前阶段未在取证")
                self.evidence.stop(params.reason, self.stage)
                return types.EmptyResult()

            server.add_request_handler("research/acquisition_stop", AcquisitionStop, stop)
        if not self.standalone:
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
            self._verify_replay()
        except EvidenceError as exc:
            self.failure = {"category": "source_input", "stage": self.stage, "message": str(exc)}
            if not self.standalone:
                self.conn.execute(
                    "UPDATE runs SET identity=json_set(coalesce(identity, '{}'), '$.failure', json(?)) WHERE id=?",
                    (json.dumps(self.failure, ensure_ascii=False), self.run_id))
            raise
        finally:
            self.flush()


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


def main():
    parser = argparse.ArgumentParser(description="在内存中用冻结研究材料试稿、复核，历史库只读。")
    parser.add_argument("--run-id", "--replay", dest="run_id", type=int, required=True, metavar="N")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)

    async def run():
        uri = (db.DATA / "app.db").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            material = replay_material(conn, args.run_id)
            sha = conn.execute("SELECT json_extract(material, '$.sha256') FROM runs WHERE id=?", (args.run_id,)).fetchone()[0]
            session = ResearchSession(conn, args.run_id, material, ReviewLedger(), replay_sha256=sha, standalone=True)
            async with stdio_server() as streams:
                await session.serve(*streams)

    anyio.run(run)


if __name__ == "__main__":
    main()
