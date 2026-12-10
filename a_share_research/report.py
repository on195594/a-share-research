"""Stored report bodies and public projections; model content remains checking's responsibility.

Legacy snapshots and captured excerpts may omit identity fields. Version 2 writes
require their identity and judgment binding; loading never validates or rewrites them.
"""
import json
import re
from typing import Literal, NotRequired, Required, TypedDict

from pydantic import ConfigDict, TypeAdapter

from a_share_research.core import stock_codes

SCHEMA_VERSION = 2
VERDICTS = ("值得继续研究", "需要谨慎", "暂不值得")  # best first; a report takes exactly one


class Document(TypedDict, total=False):
    code: str
    name: str
    title: str
    period: str
    announced: str
    url: str
    sha256: str
    retrieved_at: str


class Source(TypedDict):
    document: Document
    pages: list[int]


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


class Report(TypedDict, total=False):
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
    producer: Producer  # Program: external author provenance, absent on historical worker reports.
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
    relative: dict  # Historical model field: retired 2026-11-02; preserved on read.


class CurrentReport(Report):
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
    'verdict', 'summary', 'relative', 'valuation', 'valuation_calc', 'stance', 'stance_calc',
    'answer', 'open_questions', 'prior', 'prior_status', 'risks', 'business', 'financial',
    'methods', 'checkpoints', 'judgment', 'producer',
)
FAILED_FIELDS = ('facts', 'facts_reviewed', 'problems', 'producer')
CARD_FIELDS = ('verdict', 'summary', 'risks', 'checkpoints', 'relative', 'valuation_calc',
               'stance', 'stance_calc', 'open_questions')

_ADAPTER = TypeAdapter(Report)
_CURRENT_ADAPTER = TypeAdapter(CurrentReport)


def validate(body: dict) -> None:
    """Reject undeclared fields and malformed structures, with Pydantic field paths."""
    (_CURRENT_ADAPTER if body.get('schema_version') == SCHEMA_VERSION else _ADAPTER).validate_python(body)


def load(text: str) -> Report:
    """Read without changing historical values or fabricating missing metadata."""
    body = json.loads(text)
    body.setdefault('schema_version', 1)
    return body


PERIOD = re.compile(r'(\d{4})\s*年?\s*(前三季度|第?三季度?|半年度|上半年|第?一季度?|年度|全年)')
# Sections whose cited sources show a disclosure actually entered the reasoning.
CITED_SECTIONS = ('answer', 'risks', 'business', 'financial', 'checkpoints', 'prior_status')
RESOLVED = ('included', 'superseded')
REVIEW_LABELS = {
    'included': '已纳入研究（不等于风险排除）',
    'superseded': '已由其后同期定期报告核对（不等于风险排除）',
    'open': '研究引用了该公告，但复核留有待核问题',
    'unable': '研究读取后写明无法判断',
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
    return {key: event[key] for key in ('id', 'code', 'title', 'announced', 'url', 'kind')}


def _citing(body: dict, keys: set[str]) -> list[tuple[str, dict]]:
    """Locate report items whose quote citations reference the selected documents."""
    return [(f'{section}[{index}]', item) for section in CITED_SECTIONS
            for index, item in enumerate(body.get(section) or [])
            # Table cites carry `ref`; only quote cites point at a document (default D0).
            if isinstance(item, dict) and any(isinstance(cite, dict) and 'ref' not in cite and cite.get('source', 'D0') in keys
                                              for cite in item.get('cites') or [])]


def _settled(body: dict, refs: list[tuple[str, dict]]) -> str:
    """Classify cited items using their review questions and uncertainty statements."""
    # Review questions point at an item (`risks[2]`) or a whole section (`risks`).
    open_where = {q.get('where') for q in body.get('open_questions') or [] if isinstance(q, dict)}
    unsettled = {ref for ref, _ in refs if ref in open_where or ref.split('[')[0] in open_where}
    if any(ref not in unsettled and item.get('status') != '无法判断' and '无法判断' not in str(item.get('text', ''))
           for ref, item in refs):
        return 'included'
    return 'open' if unsettled else 'unable'


def _issuer(code) -> str | None:
    """Six-digit company key of a stored code, or None when it is missing or malformed."""
    try:
        return stock_codes.normalize_key(code)
    except ValueError:
        return None


def event_evidence(body: dict, event: dict) -> dict:
    """How one published report used an announcement, judged only from its read sources and citations.

    A newer report or a passed review alone proves nothing: the announcement must have been read
    and cited by a settled item. A forecast also counts once a later periodic report covering its
    period was read and cited, since the official statements replace the estimate; that report must
    name the forecast's issuer, so a peer's statements read for comparison never replace it.
    """
    documents = {'D0': body.get('document') or {}} | {
        key: (source or {}).get('document') or {} for key, source in (body.get('sources') or {}).items()}
    keys = {key for key, doc in documents.items() if doc.get('url') == event['url']}
    refs = _citing(body, keys)
    state = _settled(body, refs) if refs else 'read_uncited' if keys else 'not_read'
    issuer = _issuer(event.get('code'))
    if (state not in RESOLVED and event['kind'] == 'forecast' and issuer is not None
            and (period := period_of(event['title']))):
        # A missing or unparsable issuer code proves nothing about whose statements these are.
        later = {key for key, doc in documents.items() if key not in keys and doc.get('period')
                 and _issuer(doc.get('code')) == issuer
                 and doc['period'] >= period and (doc.get('announced') or '') >= event['announced']}
        covered = _citing(body, later)
        if covered and _settled(body, covered) == 'included':
            keys, refs, state = later, covered, 'superseded'
    return {'state': state, 'label': REVIEW_LABELS[state], 'sources': sorted(keys), 'items': [ref for ref, _ in refs]}
