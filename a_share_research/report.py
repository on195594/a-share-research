"""Stored report bodies and public projections. Model content is checked before publication."""
import re
import sqlite3
from collections.abc import Mapping
from datetime import date
from typing import Annotated, Literal, NotRequired, Required, TypedDict, cast

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, with_config

from a_share_research import facts, gate
from a_share_research.core import stock_codes

SCHEMA_VERSION = 3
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
                    "blind_second_check", "capital_followup", "feedback"]


class _Run(BaseModel, extra="forbid", strict=True, frozen=True):
    intent: RunIntent

    def db_fields(self) -> dict:
        payload = self.model_dump(mode="json", exclude={"intent"}, exclude_defaults=True)
        return {"intent": self.intent, "payload": payload}


class _QuestionWithHoldings(_Run):
    question: str = ""
    holdings_context: bool = False
    holdings_snapshot: dict | None = None
    parent_report_id: int | None = None


class _CompanyRun(_QuestionWithHoldings):
    company_query: str | None = None


class UserQuestionRun(_CompanyRun):
    intent: Literal["user_question"] = "user_question"


class ContinuationRun(_CompanyRun):
    intent: Literal["continuation"] = "continuation"


class EventReviewRun(_Run):
    intent: Literal["event_review"] = "event_review"
    events: list[PublicDisclosureEvent]


class BatchScreenRun(_Run):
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


class DiscoveryScreenRun(_Run):
    intent: Literal["discovery_screen"] = "discovery_screen"
    events: list[PublicDisclosureEvent] = Field(default_factory=list)
    trigger: DiscoveryTrigger | None = None


class BlindSecondCheckRun(_Run):
    intent: Literal["blind_second_check"] = "blind_second_check"


class CapitalFollowupRun(_Run):
    intent: Literal["capital_followup"] = "capital_followup"
    question: str = ""


RunRequest = Annotated[
    UserQuestionRun | ContinuationRun | EventReviewRun | BatchScreenRun | DiscoveryScreenRun
    | BlindSecondCheckRun | CapitalFollowupRun,
    Field(discriminator="intent"),
]
_RUN_ADAPTER = TypeAdapter(RunRequest)


def stored_run_request(intent: RunIntent, payload: dict) -> RunRequest:
    """Restore a frozen request using its relational intent, including pre-v32 receipts."""
    fields = {k: v for k, v in payload.items() if v is not None and k != "independent"}
    if intent in ("blind_second_check", "batch_screen", "discovery_screen", "event_review"):
        fields.pop("question", None)  # Old server-rendered questions are outside the blind write contract.
    if intent == "blind_second_check":
        fields.pop("company_query", None)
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
    read_pages: list[int]
    disposition: NotRequired[Disposition]


class SavedSource(TypedDict):
    document: Document
    pages: NotRequired[list[int]]
    read_pages: NotRequired[list[int]]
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


class SavedPrior(TypedDict):
    report_id: int
    period: str
    question_added: NotRequired[bool]


class Model(TypedDict):
    provider: str | None
    model: str | None
    reasoning: str
    max_tokens: NotRequired[int]


class SavedJudgment(TypedDict):
    contract: int
    profile_sha256: NotRequired[str]
    surface_sha256: NotRequired[str]
    author: NotRequired[Model]
    reviewer: NotRequired[Model]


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


class Trigger(TypedDict):
    metric: str
    period: str
    op: str
    value: int | float


class Stance(TypedDict):
    action: str
    text: str
    cites: list[dict]
    trigger: NotRequired[Trigger]
    add_trigger: NotRequired[Trigger]


class StanceCalc(TypedDict):
    action: str
    price: NotRequired[int | float]
    valid_until: NotRequired[str]
    trigger: NotRequired[Trigger]
    add_trigger: NotRequired[Trigger]


class WeightedReturn(TypedDict):
    rule: str
    probabilities: dict[str, int | float]
    annual_return: int | float
    support_below: int | float | None
    stretched_above: NotRequired[int | float | None]
    zone: str | None


class Scenario(TypedDict):
    annual_return: int | float
    dividends: NotRequired[int | float]
    exit_cap: NotRequired[int | float]


class Zones(TypedDict):
    support_below: int | float | None
    stretched_above: int | float | None
    inverted: bool


@with_config(extra="allow")
class ValuationCalc(TypedDict, total=False):
    rule: str
    as_of: str
    close: int | float
    market_cap: int | float
    implied: dict
    zone: str | None
    zones: Zones
    scenarios: dict[str, Scenario]
    consensus: dict
    v2: WeightedReturn | None
    not_priced: bool
    error: str


@with_config(extra="allow")
class Valuation(TypedDict, total=False):
    not_priced: dict
    rationale: list[dict]
    scenarios: dict[str, dict]
    basis: str
    years: list[int]
    payout_pct: int | float


class Operand(TypedDict):
    value: str
    unit: str
    ref: NotRequired[str]
    period: NotRequired[str]
    value_field: NotRequired[str]


class Calculation(TypedDict):
    operation: str
    formula: str
    inputs: list[Operand]
    normalized_inputs: NotRequired[list[Operand]]


class RowSource(TypedDict, total=False):
    provider: str
    code: str
    name: str


@with_config(extra="allow")
class TableRow(TypedDict):
    id: str
    label: str
    unit: str
    values: dict[str, str]
    unavailable: NotRequired[dict[str, str | None]]
    exact_values: NotRequired[dict[str, str]]
    source: NotRequired[RowSource]
    calculation: NotRequired[Calculation]


class Item(TypedDict):
    text: str
    cites: NotRequired[list[dict]]
    forecast: NotRequired[dict]


class MemoParagraph(TypedDict):
    section: str
    heading: NotRequired[str]
    ordinal: NotRequired[int]
    text: str
    cites: list[dict]
    question_ids: NotRequired[list[str]]


class PriorStatus(Item):
    ref: str
    status: str


class YearOverYear(TypedDict):
    value: str | None


class SeriesCell(TypedDict):
    display: str | None
    unreconciled: NotRequired[dict[str, str] | bool]
    yoy: NotRequired[YearOverYear | None]


class SeriesRow(TypedDict):
    id: str
    values: dict[str, SeriesCell]


class SeriesGroup(TypedDict):
    periods: list[str]
    rows: list[SeriesRow]


@with_config(extra="allow")
class Series(TypedDict):
    annual: SeriesGroup
    quarterly: SeriesGroup
    balance: SeriesGroup
    ttm: SeriesGroup
    cumulative: NotRequired[SeriesGroup]


class ReportFields(TypedDict, total=False):
    document: Document  # Program: primary disclosure identity.
    pages: list[int]  # Program: pages acquired from the primary disclosure.
    market_date: str  # Program: frozen market date.
    calls: int  # Program: model call count.
    review_audit: dict  # Program: review rounds bound to the submitted files.
    stop_reasons: list[StopReason]  # Program: acquisition stop records.
    question: str  # Program: frozen user research question.
    gaps: list  # Model and program: unresolved evidence gaps; item types are checking's job, so a
    # malformed model list still reaches a failed report instead of aborting the write.
    tool_calls: int  # Program: evidence tool call count.
    announcement_searches: list[dict]  # Program: announcement search coverage.
    methods_used: list[dict]  # Program: retrieved research methods.
    replay_of: int | None  # Optional legacy replay source task; omitted on new reports.
    verdict: str  # Model: checked conclusion.
    summary: str  # Model: checked summary.
    memo: str  # Model: the frozen research memo the checked entries were parsed from.
    evidence_index: list[MemoParagraph]  # Paragraph order defines memo[n]; source IDs join to sources.
    valuation: Valuation  # Model: valuation assumptions or reason for not pricing.
    answer: list[Item]  # Model: response to the user's question.
    events: list[dict]  # Program: frozen scan announcements and, once published, how each was read and cited.
    failure: Failure  # Program: failed report stage and category.
    facts: dict  # Program: verified model facts retained after failure.
    facts_reviewed: bool  # Program: whether retained facts received independent review.
    problems: list[dict]  # Program: checking and independent review problems.


class _StoredFields(ReportFields, total=False):
    table: list[TableRow]  # Program: registered evidence rows and calculations.
    risks: list[Item]  # Model: risk and counterevidence entries.
    checkpoints: list[Item]  # Model: evidence checkpoints and forecasts.
    open_questions: list[OpenQuestion]  # Program: unresolved review questions allowed at publication.
    prior_status: list[PriorStatus]  # Model: treatment of prior research questions.
    parent_report_id: int | None  # Program: continuation parent, when present.
    stance: Stance  # Model: investment stance and triggers.
    stance_calc: StanceCalc  # Program: frozen stance scoring inputs.
    valuation_calc: ValuationCalc | None  # Program: verified valuation and frozen scoring inputs; legacy captures may store null.
    series: Series  # Program: historical financial series.


class _HistoricalFields(TypedDict, total=False):
    business: list[Item]
    financial: list[Item]
    methods: list[dict]
    schema_version: Required[int]
    code: str  # Program: company code.
    name: str  # Program: company name.
    period: str  # Program: latest covered period.
    judgment: SavedJudgment  # Program: frozen judgment contract and configured model identities.
    relative: dict  # Retired in 2026-11. Preserve the original display.
    producer: Producer
    review_binding: ReviewBinding  # Legacy review-to-evidence digest binding; omitted on new reports.
    material_sha256: str  # Legacy material digest; omitted on new reports.


@with_config(extra="allow", allow_inf_nan=False, hide_input_in_errors=True)
class StoredReport(_StoredFields, _HistoricalFields, total=False):
    prior: SavedPrior
    sources: dict[str, SavedSource]


class Report(ReportFields, _HistoricalFields):
    """Read model. Keep the exact sparse payload for evidence and public responses."""
    stored: StoredReport
    table: list[TableRow]
    sources: dict[str, SavedSource]
    risks: list[Item]
    checkpoints: list[Item]
    open_questions: list[OpenQuestion]
    prior_status: list[PriorStatus]
    prior: SavedPrior | None
    parent_report_id: int | None
    stance: Stance | None
    stance_calc: StanceCalc | None
    valuation_calc: ValuationCalc | None
    series: Series


@with_config(extra="forbid", allow_inf_nan=False, hide_input_in_errors=True)
class CurrentReport(_StoredFields):
    schema_version: Literal[3]
    code: str
    name: str
    period: str
    judgment: Judgment
    prior: NotRequired[Prior]
    sources: NotRequired[dict[str, Source]]


PUBLISHED_REQUIRED_FIELDS = ('verdict', 'summary', 'memo', 'evidence_index', 'risks', 'checkpoints', 'valuation', 'stance')
PUBLISHED_FIELDS = (*PUBLISHED_REQUIRED_FIELDS, 'answer', 'prior_status')
COMPACT_FIELDS = (
    'schema_version', 'verdict', 'summary', 'valuation', 'valuation_calc', 'stance', 'stance_calc',
    'answer', 'open_questions', 'prior', 'prior_status', 'risks', 'business', 'financial',
    'methods', 'checkpoints', 'judgment',
)
FAILED_FIELDS = ('facts', 'facts_reviewed', 'problems')
CARD_FIELDS = ('verdict', 'summary', 'risks', 'checkpoints', 'valuation_calc',
               'stance', 'stance_calc', 'open_questions')

_CURRENT_ADAPTER = TypeAdapter(CurrentReport)
_STORED_ADAPTER = TypeAdapter(StoredReport)


def validate(body: Mapping[str, object]) -> None:
    """Check the original Python types before JSON encoding can coerce them."""
    _CURRENT_ADAPTER.validate_python(body, strict=True)


def _table_series(table: list[TableRow]) -> Series:
    """Reuse the saved cumulative amounts and ratios. Never infer quarterly flows."""
    rows = {r["id"][2:]: r for r in table if r["id"].startswith("T.")}
    periods = sorted({p for r in rows.values() for p in r["values"]})
    ratios = {"revenue": "revenue_yoy", "net_profit": "profit_yoy", "core_profit": "core_profit_yoy"}
    annual = [p for p in periods if p.endswith("-12-31")]
    flows: list[SeriesRow] = []
    balances: list[SeriesRow] = []
    for key, row in rows.items():
        if row["unit"] != "亿元":
            continue
        comparison = rows.get(ratios.get(key, ""))
        cells: dict[str, SeriesCell] = {}
        for period, value in row["values"].items():
            cells[period] = {"display": value, "yoy": {"value": comparison["values"].get(period)} if comparison else None}
        for period in row.get("unavailable", {}):
            cells.setdefault(period, {"display": None})["unreconciled"] = True
        if key in ("cash", "interest_debt", "receivables", "inventory", "contract_liab", "goodwill",
                   "equity_parent", "rd_capitalized"):
            balances.append({"id": key, "values": cells})
        else:
            flows.append({"id": key, "values": cells})
    annual_rows: list[SeriesRow] = [
        {"id": row["id"], "values": {p: cell for p, cell in row["values"].items() if p in annual}}
        for row in flows
    ]
    return {"annual": {"periods": annual, "rows": annual_rows},
            "cumulative": {"periods": periods, "rows": flows},
            "balance": {"periods": periods, "rows": balances},
            "quarterly": {"periods": [], "rows": []}, "ttm": {"periods": [], "rows": []}}


def coverage(period: str, table: list[TableRow]) -> str:
    """Financial coverage: the later of the base document's period and the newest T.* table period."""
    return max(period, *(p for row in table if row["id"].startswith("T.") for p in row["values"]), "")


def load_report_body(text: str, conn: sqlite3.Connection | None = None, *, fields: tuple[str, ...] = (), only: tuple[str, ...] = ()) -> Report:
    """Decode a report or an ordered SQL projection (fields).

    Saved table and series are references; reading either needs conn, and without it raises FactError.

    Use only to inspect selected keys of a complete JSON object for backup.
    Read stored to distinguish missing fields from defaults.
    """
    raw = gate.loads_strict(text)
    if fields:
        # json_extract with multiple paths returns null for absent fields.
        if not isinstance(raw, list):
            raise ValueError("Expected a JSON array from json_extract")
        raw = {k: v for k, v in zip(("schema_version", *fields), raw, strict=True) if v is not None}
    if isinstance(raw, dict):
        if only:
            # Backup scans verify the complete JSON but only interpret document references.
            raw = {k: raw[k] for k in ("schema_version", *only) if k in raw}
        raw = facts.unpack_report(conn, raw)
        raw.setdefault("schema_version", 1)
        if raw["schema_version"] == 1:
            # A null manifest in a pre-schema excerpt means the identity was unrecorded.
            for key in ("document", "sources", "table"):
                if raw.get(key) is None:
                    raw.pop(key, None)
            if isinstance(raw.get("sources"), dict):
                for source in raw["sources"].values():
                    if isinstance(source, dict) and source.get("document") is None:
                        source["document"] = {}
    # Validate without re-serializing: nested provider metadata, field order and numeric
    # representation must survive the round trip, including retired identity fields.
    _STORED_ADAPTER.validate_python(raw, strict=True)
    stored = cast(StoredReport, raw)
    table = stored.get("table", [])
    series = stored.get("series")
    if series is None:
        series = _table_series(table if not fields or "series" in fields else [])
    return {**stored, "stored": stored, "table": table, "sources": stored.get("sources", {}),
            "risks": stored.get("risks", []), "checkpoints": stored.get("checkpoints", []),
            "open_questions": stored.get("open_questions", []), "prior_status": stored.get("prior_status", []),
            "prior": stored.get("prior"), "parent_report_id": stored.get("parent_report_id"),
            "stance": stored.get("stance"), "stance_calc": stored.get("stance_calc"),
            "valuation_calc": stored.get("valuation_calc"), "series": series}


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
    if "evidence_index" in body:
        return [(f"memo[{i}]", item) for i, item in enumerate(body["evidence_index"])
                if any(c.get("source") in keys and c.get("quote") for c in item["cites"])]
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
    unsettled = {ref for ref, item in refs if item.get('question_ids') or ref in open_where or ref.split('[')[0] in open_where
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
    read = (any(sources[k].get('read_pages') for k in keys if k in sources) if 'evidence_index' in body
            else any((sources.get(k) or {}).get('pages') for k in keys))
    if disposition == 'immaterial':
        state = 'immaterial' if read else 'not_read'
    elif disposition == 'unable':
        state = 'unable'
    elif refs:
        state = _settled(body, refs, included=disposition == 'included')
    else:
        state = 'read_uncited' if read or (keys and 'evidence_index' not in body) else 'not_read'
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
