"""Run-local MCP tools over the worker's workspace, evidence session, frozen submission and review."""
import hashlib
import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Annotated, Literal, NamedTuple, get_args

import anyio
from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match
from jsonschema.protocols import Validator
from mcp import types
from mcp.server import Server
from mcp.shared.exceptions import MCPError
from pydantic import BaseModel, Field, PositiveInt, ValidationError, field_validator

from a_share_research import agenda, db, forecasts, memo, report, revisions, stance, valuation
from a_share_research.checking import check
from a_share_research.core.json_schema import strict_tool_schema, validation_message
from a_share_research.evidence import EvidenceError, citation_errors
from a_share_research.gate import canonical
from a_share_research.material import METRICS, Material
from a_share_research.model_profile import ActiveProfile, load_active
from a_share_research.prompts import load_texts, render_prompt, schema_for, tool_wording, wording_version
from a_share_research.research_tools import EVIDENCE_TOOLS, PEER_LEVEL, TREND_LEVEL, EvidenceSession, OperandArgs
from a_share_research.reviewing import ReviewFormatError
from a_share_research import runner_mcp
from a_share_research.valuation import Priced
from a_share_research.workspace import AUTHOR_WRITABLE, INITIAL_EVIDENCE, Submission, Workspace, disclosure_dir, disclosure_page, evidence_sha256, load_document

log = logging.getLogger(__name__)
CONTEXT_URI = "research://run/context"


class ModelError(types.RequestParams):
    kind: runner_mcp.ErrorKind


class Input(BaseModel, extra="forbid", strict=True):
    pass


Text = Annotated[str, Field(min_length=1)]


class NotPriced(Input):
    not_priced: Literal[True]
    next_evidence: valuation.NextEvidence

    @field_validator("not_priced", mode="before")
    @classmethod
    def boolean_marker(cls, value):
        # Literal[True] alone also accepts the JSON number 1.
        if type(value) is not bool:
            raise ValueError("not_priced 须为布尔值")
        return value


class Trigger(Input):
    metric: Text
    period: Text
    op: stance.Operator
    value: float


class StanceValues(Input):
    action: stance.Action
    add_trigger: Trigger | None = None


class Forecast(Input):
    checkpoint: PositiveInt
    metric: Text
    period: Text
    low: float
    high: float
    confidence: forecasts.Confidence


class PriorStatus(Input):
    ref: Text
    status: Literal[agenda.RiskStatus, agenda.CheckpointStatus]
    text: Text


class Disposition(Input):
    id: Text
    disposition: report.Disposition


class Decision(Input):
    """decision.json: the machine values only; every sentence lives in report.md."""
    verdict: report.Verdict
    valuation: Priced | NotPriced
    stance: StanceValues
    forecasts: list[Forecast] = []
    prior_status: list[PriorStatus] | None = None
    sources: list[Disposition] | None = None
    gaps: list[str] = []


class Response(Input):
    issue: Text
    reply: Text


class SubmitInput(Input):
    responses: list[Response] | None = None


class ReviewIssue(Input):
    text: Text
    evidence: str


class ReviewInput(Input):
    agree: bool
    critique: Text
    issues: list[ReviewIssue]


# The classifier only points the reviewer at sentences to check. It has no authority to return a draft: on fresh reports
# (2026-12-18) all six sentences it was most sure about were correct. Batches of 16 blur the per-sentence answer.
# Matching numbers do not excuse a sentence: run 393 paired a correct revenue share with the change of another metric.
DOUBT_AT, ABSENT_AT = 0.4, 0.5
UNCITED_AT = 0.5
SUPPORT_VERDICTS = ("consistent", "contradicted", "absent")
SUPPORT_CRITERIA = load_texts("research/classify_support_claim.criteria.json", *SUPPORT_VERDICTS)
UNCITED_CRITERIA = load_texts("research/classify_support_uncited.criteria.json", "true", "false")
DOUBT_REASONS = ("unverified", "contradicted", "absent", "uncited")
DOUBT_TEXTS = load_texts("research/review_doubts.reasons.json", *DOUBT_REASONS)
CLASSIFY_BATCH = 4
# Review rejections the author may answer; the next blocking review ends the run as failed.
MAX_REVIEW_REJECTIONS = 2
ISSUE_CATEGORIES = ("fact", "basis", "calculation", "omission", "judgment", "gap")
ISSUE_CRITERIA = load_texts("research/classify_issue_category.criteria.json", *ISSUE_CATEGORIES)
BLOCKING_CATEGORIES = {"fact", "basis", "calculation"}
# An error is often split between these three, so their sum decides, not the top category. A missed error ships while a
# false return costs one revision, so the line sits below even odds. scripts/issue_eval.py measures it on labelled issues.
ERROR_AT = 0.4

_SUBMISSION_WORDING = tool_wording("research/tools/submission.fields.json", {
    "submit": (SubmitInput, ("responses",)),
    "response": (Response, ("issue", "reply")),
    "review": (ReviewInput, ("agree", "critique", "issues")),
    "issue": (ReviewIssue, ("text", "evidence")),
})
SUBMIT_SCHEMA = strict_tool_schema(SubmitInput, omit_optional_nulls=True, schema_generator=schema_for(
    _SUBMISSION_WORDING["submit"], _SUBMISSION_WORDING["response"]))
REVIEW_SCHEMA = strict_tool_schema(ReviewInput, schema_generator=schema_for(
    _SUBMISSION_WORDING["review"], _SUBMISSION_WORDING["issue"]))
CLASSIFY_RESULT_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["results"],
    "properties": {"results": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["answers", "stop_reason", "usage", "seconds", "identity"],
        "properties": {"answers": {"type": ["object", "null"]}, "stop_reason": {"type": "string"},
                       "error": {"type": ["string", "null"]}, "usage": {"type": ["object", "null"]},
                       "seconds": {"type": "number", "minimum": 0}, "identity": {"type": "object"}}}}},
}

_DESCRIPTIONS = load_texts("research/tools/descriptions.json", *EVIDENCE_TOOLS, "submit", "review_submit")
_FIELDS = tool_wording("research/tools/evidence.fields.json", {
    "industry_trend": (EVIDENCE_TOOLS["industry_trend"], ("level",)),
    "peers": (EVIDENCE_TOOLS["peers"], ("level",)),
    "valuation": (Priced, tuple(Priced.model_fields)),
    "scenario": (valuation.Scenario, tuple(valuation.Scenario.model_fields)),
    "calculate": (EVIDENCE_TOOLS["calculate"], tuple(EVIDENCE_TOOLS["calculate"].model_fields)),
    "operand": (OperandArgs, tuple(OperandArgs.model_fields)),
}, templates={
    "industry_trend.level": {"level": TREND_LEVEL},
    "peers.level": {"level": PEER_LEVEL},
})
_EVIDENCE_WORDING = {
    "industry_trend": schema_for(_FIELDS["industry_trend"]),
    "peers": schema_for(_FIELDS["peers"]),
    "valuation": schema_for(_FIELDS["valuation"], _FIELDS["scenario"]),
    "calculate": schema_for(_FIELDS["calculate"], _FIELDS["operand"]),
}
TOOL_SCHEMAS = {
    name: strict_tool_schema(model, schema_generator=_EVIDENCE_WORDING[name])
    if name in _EVIDENCE_WORDING else strict_tool_schema(model)
    for name, model in EVIDENCE_TOOLS.items()
}
CONTROL_TOOLS = [
    types.Tool(name="submit", input_schema=SUBMIT_SCHEMA, description=_DESCRIPTIONS["submit"]),
    types.Tool(name="review_submit", input_schema=REVIEW_SCHEMA, description=_DESCRIPTIONS["review_submit"]),
    types.Tool(name="classify_result", input_schema=CLASSIFY_RESULT_SCHEMA,
               description="runner-only：交回决策模型结果；仅供 runner 使用。"),
    runner_mcp.tool("record_read", "runner-only：上报作者打开的工作区文件。", {
        "path": {"type": "string", "minLength": 1}}),
    runner_mcp.record_call_tool(("author", "review")),
]
STAGE_TOOLS = {
    "author": {"evidence": sorted(EVIDENCE_TOOLS), "submit": "submit"},
    "review": {"evidence": ["calculate"], "submit": "review_submit"},
}
VALIDATORS = {item.name: Draft202012Validator(item.input_schema) for item in CONTROL_TOOLS}


def wording_identity() -> dict[str, str]:
    """What the author and reviewer were told, split so a trial can vary instructions or tools alone."""
    stages = {name for stage in STAGE_TOOLS.values() for name in (*stage["evidence"], stage["submit"])}
    tools = {name: [_DESCRIPTIONS[name], schema] for name, schema in
             (TOOL_SCHEMAS | {item.name: item.input_schema for item in CONTROL_TOOLS}).items() if name in stages}
    return {"instruction_sha256": wording_version("research", tools=False),
            "tools_sha256": hashlib.sha256(canonical(tools).encode()).hexdigest()}


def _schema_error(validator: Validator, args: dict) -> str | None:
    problem = best_match(validator.iter_errors(args))
    return None if problem is None else f"{problem.json_path}: {problem.message}"


def _budget_view(model_calls: int | None, run_seconds: int | None) -> dict | None:
    if model_calls is None or run_seconds is None:
        return None
    duration = f"{run_seconds // 60} 分钟" if run_seconds % 60 == 0 else f"{run_seconds} 秒"
    return {"model_calls": model_calls, "run_duration": duration}


def _holdings_status(material: Material) -> str | None:
    snapshot = material.extra.get("holdings_snapshot")
    return snapshot["status"] if snapshot else None


def _author_fields(material: Material) -> dict:
    """Only the author sees this request's agenda and the program's valuation constraints."""
    prior = material.extra.get("prior")
    base = forecasts.base_period(material.table)
    request = material.request
    return dict(question=bool(material.question), prior=bool(prior), events=bool(material.extra.get("events")),
                discovery=request.trigger if isinstance(request, report.DiscoveryScreenRun) else None,
                years=valuation.years(material.table), next_period=forecasts.next_period(base) if base else None,
                hurdle_pct=f"{float(valuation.HURDLE_RATE) * 100:g}",
                verdicts=report.VERDICTS)


def author_prompt(material: Material, *, model_calls: int | None = None, run_seconds: int | None = None,
                  last_rejection: dict | None = None) -> dict[str, str]:
    labels = {key: label for key, label, *_ in METRICS}
    latest = max(material.extra.get("catalog", {}).items(), key=lambda item: item[1].get("period", ""), default=None)
    cards = [m["title"] for m in material.extra.get("method_catalog", []) if "card" in m]
    if latest and latest[1].get("period", "") <= material.doc.period:
        latest = None
    return {"system_prompt": render_prompt("research/author_system.j2", headings=memo.HEADINGS),
            "prompt": render_prompt("research/author.j2", latest=latest, cards=cards, holdings=_holdings_status(material),
                                    headings=memo.HEADINGS, bases={key: labels[key] for key in valuation.PROFIT_BASES},
                                    scenarios=valuation.SCENARIOS, no_evidence=sorted(agenda.NO_EVIDENCE),
                                    dispositions=get_args(report.Disposition), operators=stance.OPERATORS,
                                    budget=_budget_view(model_calls, run_seconds),
                                    actions=stance.ACTIONS, confidence=forecasts.CONFIDENCE,
                                    min_forecasts=forecasts.MIN_FORECASTS, risk_statuses=agenda.RISK_STATUSES,
                                    checkpoint_statuses=agenda.CHECKPOINT_STATUSES,
                                    last_rejection=last_rejection, **_author_fields(material))}


def review_prompt(material: Material, submission: Submission, *, draft: dict, doubts: list[dict],
                  previous: list[dict] | None = None, responses: list[dict] | None = None) -> dict[str, str]:
    """The first round gives the whole frozen memo; later rounds in the same session add the prior issues."""
    template = "research/review.j2" if previous is None else "research/review_followup.j2"
    summary = valuation.program_summary(draft.get("valuation"), material.table, material.market_date)
    return {"system_prompt": render_prompt("research/review_system.j2"),
            "prompt": render_prompt(template, memo=submission.memo, decision=submission.decision,
                                    summary=summary, revisions=_draft_revisions(draft, summary, material), doubts=doubts, reasons=DOUBT_TEXTS, previous=previous or [],
                                    responses=responses or [], holdings=_holdings_status(material),
                                    searches=material.extra.get("announcement_searches") or [])}


def _draft_revisions(draft: dict, summary: dict | None, material: Material) -> revisions.Revisions | None:
    if not (prior := material.extra.get("prior")):
        return None
    return revisions.compare(prior, revisions.terms(draft, (summary or {}).get("hurdle_price")), material.table)


def _batches(questions: dict[str, dict], state: dict[str, dict]) -> list[dict]:
    """Classifier requests of at most CLASSIFY_BATCH questions, each with only its own state keys."""
    keys = list(questions)
    return [{"context": {
        "state": {name: {k: v for k, v in part.items() if k in chunk} for name, part in state.items()},
        "questions": {k: questions[k] for k in chunk}}}
        for chunk in (keys[i:i + CLASSIFY_BATCH] for i in range(0, len(keys), CLASSIFY_BATCH))]


def _support_questions(entries: dict[str, memo.Entry], uncited: dict[str, memo.Entry], material: Material) -> list[dict]:
    questions = {k: {"type": "choice", "criteria": SUPPORT_CRITERIA,
                     "instructions": render_prompt("research/classify_support_claim.j2", key=k).rstrip("\n")} for k in entries}
    questions |= {k: {"type": "bool",
                      "instructions": render_prompt("research/classify_support_uncited.j2", key=k).rstrip("\n"),
                      "criteria": UNCITED_CRITERIA} for k in uncited}
    return _batches(questions, {
        "claims": {k: e.text for k, e in entries.items()},
        "evidence": {k: memo.evidence_text(e.cites, material) for k, e in entries.items()},
        "sentences": {k: e.text for k, e in uncited.items()}})


def _probability(value) -> bool:
    return type(value) in (int, float) and 0 <= value <= 1


def _support_answered(answers: dict, cited: dict, uncited: dict) -> bool:
    return all(isinstance(a := answers.get(k), dict) and isinstance(p := a.get("probabilities"), dict)
               and all(_probability(p.get(v)) for v in SUPPORT_VERDICTS) for k in cited) and all(
        isinstance(a := answers.get(k), dict) and _probability(a.get("probability")) for k in uncited)


def _issue_questions(issues: list[dict], memo_text: str) -> list[dict]:
    questions = {f"i{i}_category": {"type": "choice", "criteria": ISSUE_CRITERIA,
                                    "instructions": render_prompt("research/classify_issue_category.j2", index=i).rstrip("\n")}
                 for i in range(len(issues))}
    # Each request carries the whole memo: the category depends on what the report actually says.
    return [{"context": {"state": {"report": memo_text, "issues": {
        k.rsplit("_", 1)[0]: issues[int(k[1:].rsplit("_", 1)[0])] for k in chunk}},
        "questions": {k: questions[k] for k in chunk}}}
        for chunk in (list(questions)[i:i + CLASSIFY_BATCH] for i in range(0, len(questions), CLASSIFY_BATCH))]


def _issues_answered(answers: dict, count: int) -> bool:
    return all(isinstance(a := answers.get(f"i{i}_category"), dict) and isinstance(p := a.get("probabilities"), dict)
               and all(_probability(p.get(c)) for c in ISSUE_CATEGORIES) for i in range(count))


def issue_category(answer: dict) -> str:
    """The likeliest category on the side, error or not, that the summed probabilities put the issue on."""
    p = answer["probabilities"]
    error = sum(p[c] for c in BLOCKING_CATEGORIES) >= ERROR_AT
    return max((c for c in ISSUE_CATEGORIES if (c in BLOCKING_CATEGORIES) == error), key=lambda c: p[c])


def _answers(results: list[dict]) -> dict[str, dict] | None:
    """A failed batch invalidates the entire classification."""
    merged = {}
    for result in results:
        if result["stop_reason"] != "stop" or not isinstance(result["answers"], dict):
            return None
        merged |= result["answers"]
    return merged


def _public(problems: list[dict]) -> list[dict]:
    return [{k: v for k, v in p.items() if k in ("id", "where", "problem", "excerpt", "category", "evidence")} for p in problems]


def _public_blocking(blocking: list[dict]) -> list[dict]:
    return [{"id": i["id"], "category": i.get("category"), "problem": i["text"], "evidence": i["evidence"]}
            for i in blocking]


def _valuation_summary(draft: dict, material: Material) -> dict | None:
    summary = valuation.program_summary(draft.get("valuation"), material.table, material.market_date)
    return None if not summary or "error" in summary else summary


class _SupportSentences(NamedTuple):
    """The sentences sent to the classifier, by question key."""
    cited: dict[str, memo.Entry]
    uncited: dict[str, memo.Entry]


type _PendingClassification = tuple[Literal["support"], _SupportSentences] | tuple[Literal["issues"], list[dict]]


class ResearchSession:
    """One worker run over its workspace, evidence session, frozen submission and review."""

    def __init__(self, conn: sqlite3.Connection, run_id: int, material: Material, *,
                 effective_model_call_limit: int | None = None,
                 deadline: float | None = None, active_profile: ActiveProfile | None = None,
                 resume: dict | None = None):
        self.conn, self.run_id, self.material = conn, run_id, material
        self.active_profile = load_active() if active_profile is None else active_profile
        self.effective_model_call_limit = effective_model_call_limit
        self.deadline = deadline
        self.profile_sha256 = self.active_profile.sha256
        self.evidence = EvidenceSession(conn, run_id, material)
        self.workspace = Workspace(run_id)
        files = self.workspace.create(material, frozen_sha=resume['binding']['draft_sha256'] if resume else None)
        if not resume:
            material.extra[INITIAL_EVIDENCE] = evidence_sha256(files)
        self.stage = "author"
        self.submission: Submission | None = None
        self.parsed: memo.Parsed | None = None
        self.draft_seq = 0
        self.reviewed_seq: int | None = None
        self.reviewed_sha256: str | None = None
        self.problems: list[dict] = []
        self.responses: list[dict] = []
        self.doubts: list[dict] = []
        self.blocking: list[dict] | None = None  # the last review's blocking issues, once a review ran
        self.review_rounds: list[dict] = []
        self.review_rejections = 0
        self.classify_paths: list[str] = []
        self._pending: _PendingClassification | None = None
        self.session_dir: Path | None = None  # where the runner keeps both roles' transcripts
        self.failure: dict | None = None
        self.last_error_kind: str | None = None
        self._review_calls = 0
        self._resumed = resume is not None
        if resume:
            # Preserve the revision budget and history, never reuse an interrupted verdict.
            self.draft_seq = resume["binding"]["draft_seq"]
            self.review_rounds = resume["rounds"]
            self.review_rejections = resume["rejections"]
            self.classify_paths = resume["classify_paths"]
            self.blocking = resume["blocking"]
            self.evidence.manifest = dict(resume)
        self._server = self._build_server()

    def _checkpoint(self) -> None:
        if self.deadline is not None:
            self.evidence.flush(manifest=self.review_audit() | {
                "blocking": self.blocking, "expires": time.time() + self.deadline - time.monotonic()})

    def _stage(self, stage: str) -> None:
        self.evidence.flush()
        self.stage = stage
        db.update_run(self.conn, self.run_id, step=stage)

    def _public_rejection(self) -> dict | None:
        if not self._resumed or not self.blocking or not self.review_rounds:
            return None
        # Only a settled blocking round was disclosed. Never fall back to an unfinished critique.
        last = next(r for r in reversed(self.review_rounds)
                    if any(issue["id"] == self.blocking[0]["id"] for issue in r["issues"]))
        return {"critique": last["critique"], "problems": _public_blocking(self.blocking)}

    def _context(self):
        limits = self.active_profile.profile.limits
        calls = limits.model_calls if self.effective_model_call_limit is None else min(
            self.effective_model_call_limit, limits.model_calls)
        rejection = self._public_rejection()
        return {"run_id": self.run_id,
                **author_prompt(self.material, model_calls=calls, run_seconds=limits.run_seconds,
                                last_rejection=rejection),
                "workspace": {"author": str(self.workspace.author), "review": str(self.workspace.review),
                              "author_writable": list(AUTHOR_WRITABLE)},
                "profile_sha256": self.profile_sha256, "stage_tools": STAGE_TOOLS,
                "effective_model_call_limit": self.effective_model_call_limit,
                "remaining_ms": max(0, int((self.deadline - time.monotonic()) * 1000)) if self.deadline is not None else None}

    def _parse_submission(self, submission: Submission) -> memo.Parsed:
        try:
            decision = Decision.model_validate_json(submission.decision or "null").model_dump(exclude_none=True)
        except ValidationError as exc:
            return memo.Parsed({}, problems=[{"where": "decision.json", "problem": validation_message(exc.errors())}])
        try:
            parsed = memo.parse(submission.memo, decision, self.material)
        except EvidenceError as exc:
            return memo.Parsed({}, problems=[{"type": "source_input", "where": "sources", "problem": str(exc)}])
        parsed.problems.extend(check(parsed.draft, self.material))
        for i, response in enumerate(self.responses):
            _, errors = self._review_citations(response["reply"])
            parsed.problems.extend({"where": f"responses[{i}]", "type": "citation_calculation", "problem": error}
                                   for error in errors)
        return parsed

    def _review_input(self) -> tuple[Submission, memo.Parsed]:
        assert self.submission is not None and self.parsed is not None
        return self.submission, self.parsed

    @staticmethod
    def _excerpts(parsed: memo.Parsed) -> list[dict]:
        raws = {e.where: e.raw for e in parsed.entries}
        return [p | ({"excerpt": raws[p["where"]][:160]} if "excerpt" not in p and p.get("where") in raws else {})
                for p in parsed.problems]

    def _submit(self, args: dict) -> dict:
        if self._pending is not None or self.stage != "author" and not (self.stage == "review" and self._reviewed()):
            raise ValueError("核验或复核进行中，不能提交")
        if self.stage == "review":
            self._stage("author")
        self.submission = submission = self.workspace.freeze()
        self.parsed = None
        self.draft_seq += 1
        self.reviewed_seq = self.reviewed_sha256 = None
        self._checkpoint()
        self.responses = [dict(r) for r in args.get("responses") or []]
        self.parsed = parsed = self._parse_submission(submission)
        if parsed.problems:
            self.problems = self._excerpts(parsed)
            if any(p.get("type") == "source_input" for p in parsed.problems):
                self._stage("check")
                return {"status": "failed", "problems": _public(self.problems)}
            return {"status": "rejected", "stage": "check", "problems": _public(self.problems),
                    "program_valuation": _valuation_summary(parsed.draft, self.material)}
        self.problems = []
        cited = {f"c{i}": e for i, e in enumerate(e for e in parsed.entries if e.cites)}
        uncited = {f"u{i}": e for i, e in enumerate(parsed.uncited)}
        if not cited and not uncited:
            return self._start_review(submission, parsed, [])
        self._pending = ("support", _SupportSentences(cited=cited, uncited=uncited))
        return {"status": "classify", "purpose": "support", "requests": _support_questions(cited, uncited, self.material)}

    def _support_result(self, asked: _SupportSentences, answers) -> dict:
        submission, parsed = self._review_input()
        if answers is None or not _support_answered(answers, asked.cited, asked.uncited):
            # No sentence may disappear when classification fails or returns partial answers. The parsed memo also
            # holds figures without a citation, which were never sent to the classifier.
            self.classify_paths.append("support:error_all_doubtful")
            return self._start_review(submission, parsed, [
                {"where": e.where, "sentence": e.text, "reason": "unverified",
                 "evidence": memo.evidence_text(e.cites, self.material)}
                for e in (*parsed.entries, *parsed.uncited)])
        self.classify_paths.append("support:classified")
        doubts = []
        for key, entry in asked.cited.items():
            p = answers[key]["probabilities"]
            if p["contradicted"] < DOUBT_AT and p["absent"] < ABSENT_AT:
                continue
            reason = "contradicted" if p["contradicted"] >= DOUBT_AT else "absent"
            doubts.append({"where": entry.where, "sentence": entry.text, "support": round(p["consistent"], 2),
                           "evidence": memo.evidence_text(entry.cites, self.material), "reason": reason})
        doubts += [{"where": e.where, "sentence": e.text, "reason": "uncited", "evidence": ""}
                   for key, e in asked.uncited.items() if answers[key]["probability"] >= UNCITED_AT]
        return self._start_review(submission, parsed, doubts)

    def _start_review(self, submission: Submission, parsed: memo.Parsed, doubts: list[dict]) -> dict:
        self.doubts = doubts
        self._stage("review")
        self._review_calls = 0
        prompts = review_prompt(self.material, submission, draft=parsed.draft,
                                doubts=doubts, previous=self.blocking, responses=self.responses)
        return {"status": "review", **prompts}

    def _review_citations(self, text: str) -> tuple[list[dict], list[str]]:
        _, cites, errors = memo.parse_marks(text, self.material)
        return cites, errors + citation_errors(cites, self.material.source_registry(), self.material.table)

    def _review(self, args: dict) -> dict:
        if self.stage != "review" or self.submission is None or self.reviewed_seq is not None or self._pending:
            raise ReviewFormatError("当前没有已通过机械核查的待复核稿件")
        issues = []
        for i, issue in enumerate(args["issues"]):
            cites, errors = self._review_citations(issue["evidence"])
            if issue["evidence"].strip() and not cites and not errors:
                errors.append("非空 evidence 缺少有效引用标记")
            if errors:
                raise ReviewFormatError(f"issues[{i}].evidence：" + "；".join(errors))
            issues.append({"id": f"R{len(self.review_rounds) + 1}.{i + 1}", "text": issue["text"],
                           "evidence": issue["evidence"], "cites": cites,
                           "evidence_text": memo.evidence_text(cites, self.material)})
        round_ = {"draft_seq": self.draft_seq, "draft_sha256": self.submission.sha256, "agree": args["agree"],
                  "critique": args["critique"], "issues": issues, "doubts": self.doubts}
        self.review_rounds.append(round_)
        if not issues:
            return self._settle_review([])
        self._pending = ("issues", issues)
        return {"status": "classify", "purpose": "issues", "requests": _issue_questions(
            [{"text": i["text"], "evidence": i["evidence_text"]} for i in issues], self.submission.memo)}

    def _issue_result(self, issues: list[dict], answers) -> dict:
        if answers is not None and not _issues_answered(answers, len(issues)):
            answers = None
        # A reviewer who rejects the report gets the author to answer every issue once, whatever its category. Issues
        # that are not errors never use up the last rejection: one that survives the revision ships as an open question
        # instead of failing the run.
        returned = any(i["blocking"] and "category" in i and i["category"] not in BLOCKING_CATEGORIES
                       for r in self.review_rounds[:-1] for i in r["issues"])
        answer_all = (not self.review_rounds[-1]["agree"] and not returned
                      and self.review_rejections < MAX_REVIEW_REJECTIONS)
        self.classify_paths.append("issues:error_all_blocking" if answers is None else "issues:classified")
        for i, issue in enumerate(issues):
            if answers is None:
                issue["blocking"] = True
                continue
            category = issue_category(answers[f"i{i}_category"])
            issue |= {"category": category, "blocking": category in BLOCKING_CATEGORIES or answer_all}
        return self._settle_review(issues)

    def _settle_review(self, issues: list[dict]) -> dict:
        submission, parsed = self._review_input()
        self.reviewed_seq, self.reviewed_sha256 = self.draft_seq, submission.sha256
        blocking = [i for i in issues if i["blocking"]]
        index = parsed.draft["evidence_index"]
        for issue in issues:
            positions = memo.issue_locations(index, issue["cites"])
            issue["where"] = f"memo[{positions[0]}]" if positions else "missing"
            if not issue["blocking"]:
                for pos in positions:
                    index[pos].setdefault("question_ids", []).append(issue["id"])
        self.problems = [{"id": i["id"], "type": "omission" if i.get("category") in ("omission", "gap") else "question",
                          "where": i["where"], "problem": i["text"], "blocking": False}
                         for i in issues if not i["blocking"]]
        self.blocking = blocking
        if not blocking:
            return {"status": "complete", "problems": []}
        public = _public_blocking(blocking)
        held = [{"id": i["id"], "type": "claim", "where": i["where"], "problem": i["text"], "blocking": True} for i in blocking]
        self.problems = held + self.problems
        self.review_rejections += 1
        self._checkpoint()
        if self.review_rejections > MAX_REVIEW_REJECTIONS:
            self._stage("failed")
            return {"status": "failed", "problems": public}
        self._stage("author")
        return {"status": "rejected", "stage": "review", "problems": public,
                "critique": self.review_rounds[-1]["critique"]}

    def _classify_result(self, args: dict) -> dict:
        if self._pending is None:
            raise ValueError("没有等待决策模型结果的步骤")
        pending = self._pending
        self._pending = None
        # Full answers with what each was about: thresholds can only be recalibrated from what production saw.
        subjects = ({f"i{i}_category": issue["id"] for i, issue in enumerate(pending[1])} if pending[0] == "issues"
                    else {k: e.where for k, e in (pending[1].cited | pending[1].uncited).items()})
        with db.transaction(self.conn):
            for result in args["results"]:
                answered = result["answers"] or {}
                db.log_call(self.conn, self.run_id, "classify", usage=result["usage"], seconds=result["seconds"],
                            error=f"决策模型未完成（{result['stop_reason']}）" if result["stop_reason"] != "stop" else None,
                            identity=result["identity"] | {"stop_reason": result["stop_reason"], "purpose": pending[0],
                                                          "draft_seq": self.draft_seq, "answers": answered,
                                                          "subjects": {k: subjects[k] for k in answered if k in subjects}})
        answers = _answers(args["results"])
        if pending[0] == "support":
            return self._support_result(pending[1], answers)
        return self._issue_result(pending[1], answers)

    def _reviewed(self) -> bool:
        return (self.submission is not None and self.reviewed_seq == self.draft_seq
                and self.reviewed_sha256 == self.submission.sha256)

    def review_audit(self) -> dict:
        binding = {"draft_seq": self.draft_seq, "draft_sha256": self.submission.sha256,
                   "completed": self._reviewed()} if self.submission else None
        return {"version": "memo", "binding": binding, "rounds": self.review_rounds, "classify_paths": self.classify_paths,
                "rejections": self.review_rejections}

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
        """Return the frozen draft only with a review of that exact submission, or with its problems."""
        if self.failure:
            raise RuntimeError(self.failure["message"])
        problems = self.problems
        if self.reviewed_seq is None and not problems and self.stage == "review" and self._review_calls > 0:
            problems = [{"where": "review", "type": "review_format", "problem": "复核未提交有效的整轮决议"}]
        missing = "研究未提交稿件或终稿缺少独立复核"
        if self.submission is None or self.parsed is None:
            raise ValueError(missing)
        reviewed = self._reviewed()
        if not reviewed and not problems:
            raise ValueError(missing)
        self.evidence.flush()
        return self.parsed.draft, problems, reviewed

    def _evidence_call(self, name: str, args: dict) -> types.CallToolResult:
        value, failed = self.evidence.call(name, args, self.stage)
        if name == "read_disclosure" and not failed:
            # A document read on demand joins the workspace whole, like the preloaded ones.
            load_document(self.material, args["source"], self.evidence.toolkit.documents[args["source"]])
            value["result"] = {k: v for k, v in value["result"].items() if k not in ("pages", "unit_hints")} | {
                "workspace": disclosure_dir(args["source"])}
            self.evidence._dirty = True
        self.workspace.sync(self.material)
        return runner_mcp.receipt(value, error=failed)

    def _call(self, name, args):
        if name == "record_read":
            opened = disclosure_page(args["path"])
            if opened is None:
                return runner_mcp.receipt({"ok": True})
            key, page = opened
            if self.stage != "author" or page not in self.material.source_registry().get(key, {}).get("read_pages", ()):
                raise ValueError("披露页不在作者工作区")
            pages = self.material.extra.setdefault("read_pages", {}).setdefault(key, [])
            if page not in pages:
                pages.append(page)
                pages.sort()
                self.evidence._dirty = True
            return runner_mcp.receipt({"ok": True})
        if name == "record_call":
            return runner_mcp.receipt(self._record_call(args))
        if name == "classify_result":
            return runner_mcp.receipt(self._classify_result(args))
        if name == "review_submit":
            return runner_mcp.receipt(self._review(args))
        if name == "submit":
            return runner_mcp.receipt(self._submit(args))
        if (self._pending or self.stage not in STAGE_TOOLS or name not in STAGE_TOOLS[self.stage]["evidence"]
                or self.stage == "review" and self._reviewed()):
            return runner_mcp.receipt({"error": "本阶段不允许调用该工具"}, error=True)
        return self._evidence_call(name, args)

    async def _abort(self, category: str, exc: Exception) -> None:
        self.failure = {"category": category, "stage": self.stage, "message": str(exc)}
        self._fatal_error = exc
        self._scope.cancel()
        await anyio.sleep_forever()

    def _build_server(self):
        catalog = {item.name: item for item in CONTROL_TOOLS}
        catalog.update({name: types.Tool(name=name, description=_DESCRIPTIONS[name], input_schema=schema)
                        for name, schema in TOOL_SCHEMAS.items()})
        resource = types.Resource(uri=CONTEXT_URI, name="run_context", mime_type="application/json")

        async def list_tools(ctx, params):
            return types.ListToolsResult(tools=list(catalog.values()))

        async def call_tool(ctx, params):
            name, args = params.name, params.arguments or {}
            if name not in catalog:
                raise MCPError(types.INVALID_PARAMS, f"工具 {name} 不可用；请用 tools/list 查询本次工具集")
            try:
                if name in VALIDATORS and (message := _schema_error(VALIDATORS[name], args)):
                    if name in ("record_call", "classify_result"):
                        raise ValueError("runner 字段无效：" + message.partition(": ")[0])
                    if name == "review_submit":
                        raise ReviewFormatError(message)
                    return runner_mcp.receipt({"error": message}, error=True)
                return self._call(name, args)
            except ReviewFormatError as exc:
                if self.stage == "review" and self.reviewed_seq is None:
                    self.problems = [{"where": "review", "type": "review_format", "problem": str(exc)}]
                return runner_mcp.receipt({"error": str(exc)}, error=True)
            except EvidenceError as exc:
                return await self._abort("source_input", exc)
            except Exception:
                log.exception("run %s failed in %s", self.run_id, name)
                return await self._abort("pipeline_error", RuntimeError("研究服务执行失败，请核对阶段记录"))

        async def list_resources(ctx, params):
            return types.ListResourcesResult(resources=[resource])

        async def read_resource(ctx, params):
            if str(params.uri) != CONTEXT_URI:
                raise MCPError(types.INVALID_PARAMS, "当前 run 的上下文位于 " + CONTEXT_URI)
            try:
                value = self._context()
            except EvidenceError as exc:
                return await self._abort("source_input", exc)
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
