"""Stored report bodies and public projections; model content remains checking's responsibility.

Legacy snapshots and captured excerpts may omit identity fields. Version 2 writes
require their identity and judgment binding; loading never validates or rewrites them.
"""
import json
import re
from datetime import date
from typing import Annotated, Literal, NotRequired, Required, TypedDict

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from a_share_research.core import stock_codes

SCHEMA_VERSION = 2
VERDICTS = ("值得继续研究", "需要谨慎", "暂不值得")  # best first; a report takes exactly one


class PublicDisclosureEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: int
    code: str
    title: str
    announced: str
    url: str
    kind: str


RunIntent = Literal["user_question", "continuation", "event_review", "batch_screen", "discovery_screen",
                    "blind_second_check", "capital_followup", "feedback", "price", "diagnostic"]


class _QuestionWithHoldings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    question: str = ""
    holdings_context: bool = False
    holdings_snapshot: dict | None = None


class UserQuestionRun(_QuestionWithHoldings):
    model_config = ConfigDict(extra="forbid", strict=True)
    intent: Literal["user_question"] = "user_question"
    parent_report_id: int | None = None
    company_query: str | None = None


class ContinuationRun(_QuestionWithHoldings):
    model_config = ConfigDict(extra="forbid", strict=True)
    intent: Literal["continuation"] = "continuation"
    parent_report_id: int | None = None
    company_query: str | None = None


class EventReviewRun(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    intent: Literal["event_review"] = "event_review"
    events: list[PublicDisclosureEvent]


class BatchScreenRun(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    intent: Literal["batch_screen"] = "batch_screen"


class WindfallThresholds(BaseModel):
    model_config = ConfigDict(extra="forbid")
    min_growth: float
    max_pe: int | float


class DiscoveryTrigger(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Literal["periodic", "forecast", "express"]
    announced: date
    period: date
    yoy: float
    acceleration: float
    dynamic_pe: float
    windfall: WindfallThresholds | None = None
    one_off: bool = False


class DiscoveryScreenRun(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    intent: Literal["discovery_screen"] = "discovery_screen"
    events: list[PublicDisclosureEvent] = Field(default_factory=list)
    trigger: DiscoveryTrigger | None = None


class BlindSecondCheckRun(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    intent: Literal["blind_second_check"] = "blind_second_check"


class CapitalFollowupRun(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    intent: Literal["capital_followup"] = "capital_followup"
    question: str = ""


class FeedbackRun(_QuestionWithHoldings):
    model_config = ConfigDict(extra="forbid", strict=True)
    intent: Literal["feedback"] = "feedback"
    feedback: dict
    parent_report_id: int | None = None


class PriceRun(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    intent: Literal["price"] = "price"


class DiagnosticRun(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    intent: Literal["diagnostic"] = "diagnostic"


RunRequest = Annotated[
    UserQuestionRun | ContinuationRun | EventReviewRun | BatchScreenRun | DiscoveryScreenRun
    | BlindSecondCheckRun | CapitalFollowupRun | FeedbackRun | PriceRun | DiagnosticRun,
    Field(discriminator="intent"),
]
_RUN_ADAPTER = TypeAdapter(RunRequest)


def request_payload(run_request: RunRequest) -> dict:
    return run_request.model_dump(mode="json", exclude={"intent"}, exclude_defaults=True)


def stored_run_request(intent: RunIntent, payload: dict) -> RunRequest:
    """Restore a frozen request using its relational intent, including pre-v32 receipts."""
    fields = {k: v for k, v in payload.items() if v is not None and k != "independent"}
    if intent in ("blind_second_check", "batch_screen", "discovery_screen", "event_review"):
        fields.pop("question", None)  # Old server-rendered questions are outside the blind write contract.
    if intent == "blind_second_check":
        fields.pop("company_query", None)
    elif intent == "diagnostic":
        for key in ("question", "source", "parent_report_id", "feedback"):
            fields.pop(key, None)  # Retired K7 receipts; stored bytes stay unchanged.
    return _RUN_ADAPTER.validate_python(fields | {"intent": intent})


class Document(TypedDict, total=False):
    code: str
    name: str
    title: str
    period: str
    announced: str
    url: str
    sha256: str
    retrieved_at: str


Disposition = Literal['included', 'immaterial', 'unable']


class SourceDoc(BaseModel):
    model_config = ConfigDict(extra='forbid')

    id: str = Field(min_length=1)
    url: str = Field(min_length=1)
    disposition: Disposition | None = None


class Source(TypedDict):
    document: Document
    pages: list[int]
    disposition: NotRequired[Disposition]


class ReviewBinding(TypedDict):
    draft_sha256: str
    material_sha256: str
    completed: bool
    pending_issue_ids: list[str]


class Failure(TypedDict):
    stage: str
    category: str


class Prior(TypedDict):
    report_id: int
    period: str
    question_added: bool


class Model(TypedDict):
    provider: str | None
    model: str | None
    reasoning: str
    max_tokens: NotRequired[int]


class Judgment(TypedDict):
    contract: int
    profile_sha256: str
    author: Model
    reviewer: Model


class Producer(TypedDict):
    kind: Literal['external']
    key_id: int
    submission_id: int
    account_aware: bool


class StopReason(TypedDict):
    stage: str
    category: str
    reason: str


class OpenQuestion(TypedDict):
    id: str
    type: NotRequired[str]  # `omission` or `question`; reports before contract 20 shipped questions only.
    where: str
    problem: str


class _ReportFields(TypedDict, total=False):
    __pydantic_config__ = ConfigDict(extra='forbid')

    schema_version: Required[int]  # Program: stored body schema; absent historical versions load as 1.
    code: str  # Program: company code.
    name: str  # Program: company name.
    period: str  # Program: latest covered period.
    document: Document  # Program: primary disclosure identity.
    pages: list[int]  # Program: pages acquired from the primary disclosure.
    table: list[dict]  # Program: registered evidence rows and calculations.
    market_date: str  # Program: frozen market date.
    calls: int  # Program: model call count.
    review_audit: dict  # Program: independently checked review ledger.
    review_binding: ReviewBinding  # Program: review-to-evidence digest binding.
    stop_reasons: list[StopReason]  # Program: acquisition stop records.
    question: str  # Program: frozen user research question.
    parent_report_id: int | None  # Program: continuation parent, when present.
    sources: dict[str, Source]  # Program: acquired source documents and page indices.
    gaps: list  # Model and program: unresolved evidence gaps; item types are checking's job, so a
    # malformed model list still reaches a failed report instead of aborting the write.
    tool_calls: int  # Program: evidence tool call count.
    announcement_searches: list[dict]  # Program: announcement search coverage.
    methods_used: list[dict]  # Program: retrieved research methods.
    replay_of: int | None  # Program: replay source task, when present.
    material_sha256: str  # Program: frozen material digest.
    judgment: Judgment  # Program: frozen judgment contract and configured model identities.
    verdict: str  # Model: checked conclusion.
    summary: str  # Model: checked summary.
    risks: list[dict]  # Model: risk and counterevidence entries.
    business: list[dict]  # Model: business analysis entries.
    financial: list[dict]  # Model: financial analysis entries.
    checkpoints: list[dict]  # Model: evidence checkpoints and forecasts.
    valuation: dict  # Model: valuation assumptions or reason for not pricing.
    stance: dict  # Model: investment stance and triggers.
    prior_status: list[dict]  # Model: treatment of prior research questions.
    answer: list[dict]  # Model: response to the user's question.
    methods: list[dict]  # Model: correction-derived method entries.
    valuation_calc: dict | None  # Program: verified valuation and frozen scoring inputs; legacy captures may store null.
    stance_calc: dict  # Program: frozen stance scoring inputs.
    open_questions: list[OpenQuestion]  # Program: unresolved review questions allowed at publication.
    series: dict  # Program: historical financial series.
    prior: Prior  # Program: prior formal report reference.
    events: list[dict]  # Program: frozen scan announcements and, once published, how each was read and cited.
    failure: Failure  # Program: failed report stage and category.
    facts: dict  # Program: verified model facts retained after failure.
    facts_reviewed: bool  # Program: whether retained facts received independent review.
    problems: list[dict]  # Program: checking and independent review problems.


class Report(_ReportFields, total=False):
    relative: dict  # Historical model field: retired 2026-11-02; preserved on read.
    producer: Producer  # Historical external author provenance.


class CurrentReport(_ReportFields):
    schema_version: Literal[2]
    code: str
    name: str
    period: str
    judgment: Judgment


PUBLISHED_REQUIRED_FIELDS = ('verdict', 'summary', 'risks', 'business', 'financial')
PUBLISHED_FIELDS = (
    *PUBLISHED_REQUIRED_FIELDS,
    'checkpoints', 'valuation', 'stance', 'prior_status',
)
COMPACT_FIELDS = (
    'verdict', 'summary', 'valuation', 'valuation_calc', 'stance', 'stance_calc',
    'answer', 'open_questions', 'prior', 'prior_status', 'risks', 'business', 'financial',
    'methods', 'checkpoints', 'judgment',
)
FAILED_FIELDS = ('facts', 'facts_reviewed', 'problems')
CARD_FIELDS = ('verdict', 'summary', 'risks', 'checkpoints', 'valuation_calc',
               'stance', 'stance_calc', 'open_questions')

_CURRENT_ADAPTER = TypeAdapter(CurrentReport)


def validate(body: dict) -> None:
    """Reject undeclared fields and malformed structures, with Pydantic field paths."""
    _CURRENT_ADAPTER.validate_python(body)


def load(text: str) -> Report:
    """Read without changing historical values or fabricating missing metadata."""
    body = json.loads(text)
    body.setdefault('schema_version', 1)
    return body


PERIOD = re.compile(r'(\d{4})\s*年?\s*(前三季度|第?三季度?|半年度|上半年|第?一季度?|年度|全年)')
# Sections whose cited sources show a disclosure actually entered the reasoning.
CITED_SECTIONS = ('answer', 'risks', 'business', 'financial', 'checkpoints', 'prior_status')
RESOLVED = ('included', 'immaterial', 'superseded')
REVIEW_LABELS = {
    'included': '已纳入研究（不等于风险排除）',
    'immaterial': '已核查与核心判断无关（不等于风险排除）',
    'superseded': '已由其后同期定期报告核对（不等于风险排除）',
    'open': '研究引用了该公告，但复核留有待核问题',
    'unable': '本次研究无法判断该公告的影响',
    'read_uncited': '研究读取了该公告但未引用',
    'not_read': '研究未读取该公告',
    'awaiting_research': '等待研究（每日最多 5 家）',
    'researching': '研究进行中',
    'research_failed': '研究失败，可重试',
}


def period_of(title: str) -> str | None:
    """Financial period a periodic report or forecast title names; None when the title gives none."""
    match = PERIOD.search(title or '')
    if match is None:
        return None
    word = match[2]
    end = '09-30' if '三季' in word else '06-30' if '半' in word else '03-31' if '一季' in word else '12-31'
    return f'{match[1]}-{end}'


def event_context(event: dict) -> dict:
    """Public identity frozen into a research request; no scan verdicts or account data."""
    return {key: event[key] for key in PublicDisclosureEvent.model_fields}


def citing_items(body: dict, keys: set[str], *, explicit: bool) -> list[tuple[str, dict]]:
    """Locate report items whose quote citations reference the selected documents."""
    sections = {name: body.get(name) for name in CITED_SECTIONS}
    singles = {}
    if explicit:
        value = body.get('valuation') or {}
        sections['methods'] = body.get('methods')
        singles['stance'] = body.get('stance')
        if isinstance(value, dict):
            sections['valuation.rationale'] = value.get('rationale')
            singles['valuation.not_priced'] = value.get('not_priced')
    items = [(f'{name}[{i}]', item) for name, entries in sections.items() if isinstance(entries, list)
             for i, item in enumerate(entries)]
    items.extend(singles.items())
    # Table cites carry `ref`; only quote cites point at a document (default D0).
    return [(ref, item) for ref, item in items if isinstance(item, dict) and isinstance(item.get('cites'), list)
            and any(isinstance(c, dict) and 'ref' not in c and c.get('quote')
                    and isinstance(c.get('source', 'D0'), str) and c.get('source', 'D0') in keys for c in item['cites'])]


def _settled(body: dict, refs: list[tuple[str, dict]], *, included: bool = False) -> str:
    """Classify citations using review locations and the structured prior-agenda status."""
    # Review questions point at an item (`risks[2]`) or a whole section (`risks`).
    open_where = {q.get('where') for q in body.get('open_questions') or [] if isinstance(q, dict)}
    unsettled = {ref for ref, _ in refs if ref in open_where or ref.split('[')[0] in open_where
                 or ref.split('.')[0] in open_where}
    if included:
        return 'open' if unsettled else 'included'
    if any(ref not in unsettled and item.get('status') != '无法判断' for ref, item in refs):
        return 'included'
    return 'open' if unsettled else 'unable'


def _issuer(code) -> str | None:
    """Six-digit company key of a stored code, or None when it is missing or malformed."""
    try:
        return stock_codes.normalize_key(code)
    except ValueError:
        return None


def event_evidence(body: dict, event: dict) -> dict:
    """Resolve an explicit disposition, or infer coverage from citations and the forecast issuer/period."""
    sources = body.get('sources') or {}
    documents = {'D0': body.get('document') or {}} | {
        key: (source or {}).get('document') or {} for key, source in sources.items()}
    keys = {key for key, doc in documents.items() if doc.get('url') == event['url']}
    disposition = next((d for key in keys if (d := (sources.get(key) or {}).get('disposition'))), None)
    refs = citing_items(body, keys, explicit=disposition is not None)
    if disposition == 'immaterial':
        state = 'immaterial' if any((sources.get(k) or {}).get('pages') for k in keys) else 'not_read'
    elif disposition == 'unable':
        state = 'unable'
    elif refs:
        state = _settled(body, refs, included=disposition == 'included')
    else:
        state = 'read_uncited' if keys else 'not_read'
    issuer = _issuer(event.get('code'))
    if (disposition is None and state not in RESOLVED and event['kind'] == 'forecast' and issuer is not None
            and (period := period_of(event['title']))):
        # A missing or unparsable issuer code proves nothing about whose statements these are.
        later = {key for key, doc in documents.items() if key not in keys and doc.get('period')
                 and _issuer(doc.get('code')) == issuer
                 and doc['period'] >= period and (doc.get('announced') or '') >= event['announced']}
        covered = citing_items(body, later, explicit=False)
        if covered and _settled(body, covered) == 'included':
            keys, refs, state = later, covered, 'superseded'
    return {'state': state, 'label': REVIEW_LABELS[state], 'sources': sorted(keys), 'items': [ref for ref, _ in refs]}
