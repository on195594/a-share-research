"""Typed tool discovery and dispatch shared by in-process and HTTP callers."""
from __future__ import annotations

import base64
import binascii
import re
from contextlib import contextmanager, nullcontext
from datetime import date, datetime
from decimal import Decimal
from dataclasses import dataclass
from functools import cache, partial
from pathlib import Path
from typing import Annotated, Callable, Literal, NotRequired, TypedDict, is_typeddict

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, create_model, model_validator, with_config
from pydantic.json_schema import GenerateJsonSchema

from a_share_research import (
    api_keys, batches, capital_decide, capital_recommendations, cycle_review, db, overview, portfolio_analysis, reading,
    research_queries, scans, service, stop_acknowledgements,
)
from a_share_research.account import cycle_models, cycle_store, evidence, ledger, nav, position_store, reconciliation
from a_share_research.account.positions import Text
from a_share_research.core import trading_costs
from a_share_research.core.market_data import MarketDataError, ProviderTransportError
from a_share_research.industry import industry_cache_path
from a_share_research.market import redact_error
from a_share_research.policy import account_view, registry as policies, service as policy_service
from a_share_research.prompts import load_texts, schema_for, tool_wording
from a_share_research.tools import scheduling
from a_share_research.tools import Context, ToolError, domain_error, validation_message


class UnknownTool(ToolError):
    """Dispatch failed to find a tool, before any lookup of business data."""


class Arguments(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Company(Arguments):
    code: str = Field(pattern=r'^[0-9]{6}$')


class Report(Arguments):
    report_id: int = Field(gt=0)
    compact: bool = True


class CapitalRecommendation(Arguments):
    recommendation_id: int | None = Field(default=None, gt=0)
    compact: bool = True


class CapitalScores(Arguments):
    recommendation_id: int | None = Field(default=None, gt=0)
    compact: bool = True


class CapitalCorrection(Arguments):
    recommendation_id: int = Field(gt=0)
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    proposal: capital_decide.ProposalInput


class CapitalDecisionRespond(Arguments):
    recommendation_id: int = Field(gt=0)
    response: capital_recommendations.ResponseChoice
    note: str | None = Field(default=None, max_length=capital_recommendations.MAX_RESPONSE_NOTE)


class ResearchSearch(Arguments):
    q: str = Field(max_length=100)
    code: str | None = Field(default=None, pattern=r'^[0-9]{6}$')
    section: Literal['memo', 'risks', 'checkpoints', 'answer', 'business', 'financial', 'stance', 'prior_status'] | None = None
    history: bool = False
    whole_library: bool = False
    page: int = Field(default=1, ge=1, le=10000)


class CompanyLookup(Arguments):
    q: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20)]


class CompanyReports(Company):
    include_holdings: bool = False
    page: int = Field(default=1, ge=1, le=1000)


class BatchRequest(Arguments):
    request_id: str = Field(min_length=1, max_length=128, description=service.REQUEST_ID)


class BatchRead(Arguments):
    batch_id: int = Field(gt=0)
    compact: bool = True


class AnnualBatch(Arguments):
    year: str = Field(pattern=r'^[0-9]{4}$')


class AnnualBatchStatus(AnnualBatch):
    compact: bool = True


class ResearchStatus(Arguments):
    run_id: int | None = Field(default=None, gt=0)
    request_id: str | None = Field(default=None, min_length=1, max_length=128)
    compact: bool = True


class ScanRequest(Arguments):
    request_id: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$', description=service.REQUEST_ID)


class ScanView(Arguments):
    compact: bool = True


class ScanRead(ScanView):
    scan_id: int = Field(gt=0)


class ScheduleRun(Arguments):
    job: Literal['stop_alert', 'ledger_check', 'closing', 'advisor_weekly', 'annual_submit', 'annual_status']
    slot: str = Field(min_length=1, max_length=16)


class ScheduleAck(Arguments):
    run_id: int = Field(gt=0)


class PolicyGuide(Arguments):
    path: str | None = None


class PolicyEvaluation(Arguments):
    evaluation_id: int = Field(gt=0)


class PolicyMonitor(Arguments):
    request_id: str = Field(min_length=1, max_length=128, description=service.REQUEST_ID)
    expected_activation_id: int = Field(gt=0)


class PolicyPositionSize(PolicyMonitor):
    monitor_evaluation_id: int = Field(gt=0)
    proposal: policy_service.PositionProposal


class PolicyPortfolioScenario(PolicyMonitor):
    monitor_evaluation_id: int = Field(gt=0)
    proposal: policy_service.ScenarioProposal


class Account(Arguments):
    account_id: str | None = Field(default=None, min_length=1, max_length=80)

    @property
    def bound_id(self) -> str:
        assert self.account_id is not None  # invoke resolves the binding before dispatch.
        return self.account_id


class PortfolioAnalysis(Arguments):
    request_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)] | None = Field(
        default=None, description=service.REQUEST_ID)
    task_id: int | None = Field(default=None, gt=0, le=2**63 - 1)
    latest: bool = False
    question: str | None = Field(default=None, max_length=portfolio_analysis.MAX_QUESTION)

    @model_validator(mode='after')
    def _one_selector(self):
        if (self.request_id is not None) + (self.task_id is not None) + self.latest != 1:
            raise ValueError('请只提供 request_id、task_id 或 latest=true 其中一个')
        if self.question is not None and self.request_id is None:
            raise ValueError('question 只能随 request_id 发起新分析时提供')
        return self


class AccountSubmit(Account):
    batch: ledger.Batch


class AccountEvents(Account):
    after_id: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1, le=1000)


class AccountReceipt(Account):
    receipt_id: int = Field(gt=0)


class AccountObserve(Account):
    observation: ledger.Observation
    evidence_hash: str


class AccountNav(Account):
    start: Annotated[date, Field(strict=False)] | None = None
    end: Annotated[date, Field(strict=False)] | None = None
    day: Annotated[date, Field(strict=False)] | None = None


class AccountStopAcknowledge(Account):
    action: Literal['acknowledge', 'withdraw'] = 'acknowledge'
    code: str = Field(pattern=r'^[0-9]{6}$')
    reason: str | None = Field(default=None, max_length=stop_acknowledgements.MAX_REASON)
    review_on: Annotated[date, Field(strict=False)] | None = None
    recheck_price: Annotated[Decimal, Field(strict=False, gt=0)] | None = None

    @model_validator(mode='after')
    def _validate_action(self):
        if self.action == 'acknowledge':
            if not (self.reason or '').strip():
                raise ValueError('登记第一档止损观察须填写理由')
            if self.review_on is None:
                raise ValueError('登记第一档止损观察须填写复核日 review_on')
        elif self.review_on is not None or self.recheck_price is not None:
            raise ValueError('撤销登记时不得填写 review_on 或 recheck_price')
        return self


class CycleAnalysis(Account):
    cycle_id: Text


class CycleAnalysisInitialize(CycleAnalysis):
    initialize: cycle_models.CycleBaselineInitRequest


class CycleAnalysisUpdate(CycleAnalysis):
    update: cycle_models.CycleAnalysisUpdateRequest


class CycleAnalysisHistory(CycleAnalysis):
    after_version: int = Field(default=-1, ge=-1)
    limit: int = Field(default=100, ge=1, le=1000)


class CycleReviewRead(Account):
    cycle_id: Text | None = None


class CycleReviewSave(CycleAnalysis):
    expected_version: int = Field(ge=0)
    review: cycle_review.Review


class EvidenceUpload(Arguments):
    content_base64: str = Field(max_length=28 * 1024 * 1024)


class Payload(BaseModel):
    data: dict


_OPEN = ConfigDict(extra='allow')


@cache
def _payload(data: type) -> type[Payload]:
    name = f"{data.__name__.removesuffix('Data')}Payload"
    return create_model(name, __base__=Payload, __config__=ConfigDict(from_attributes=True), data=(data, ...))


@with_config(_OPEN)
class CycleReviewData(TypedDict):
    """The list of closed cycles, or one cycle's dossier when cycle_id was given."""
    basis: str
    gaps: list[str]
    cycles: NotRequired[list[dict]]


@with_config(_OPEN)
class CompanyOverviewItem(TypedDict):
    code: str
    name: str | None
    path: str
    evidence_path: str
    held: bool
    position: dict | None
    valuation: dict | None
    research: dict | None
    holdings_research: dict | None
    announcements: list[dict]
    policy: dict | None
    gaps: list[str]


@with_config(_OPEN)
class CompanyOverviewData(CompanyOverviewItem):
    account: dict | None
    account_gaps: list[str]


@with_config(_OPEN)
class PortfolioAnalysisLineData(TypedDict):
    code: str
    shares: int
    cost: str | None
    price: str | None
    quote_at: str | None
    source: str
    value: str | None
    floating: str | None
    contribution: str | None
    weight_pct: str | None
    contribution_pp: str | None


@with_config(_OPEN)
class PortfolioAnalysisFactsData(TypedDict):
    posted_at: str
    unposted: bool
    captured_at: str
    session: str
    lines: list[PortfolioAnalysisLineData]
    cash: str
    assets: str | None
    cash_pct: str | None
    gain: str | None
    account_income: str | None
    gaps: list[str]
    quoted: int
    held: int
    first_quote: str | None
    last_quote: str | None


@with_config(_OPEN)
class PortfolioAnalysisData(TypedDict):
    task_id: int
    status: str
    model: str | None
    path: str
    question: str | None
    created_at: str
    completed_at: str | None
    stale: bool
    error: str | None
    facts: PortfolioAnalysisFactsData | None
    body: str | None


@with_config(_OPEN)
class PortfolioOverviewData(TypedDict):
    account: dict | None
    figures: dict | None
    policy: dict | None
    attention: dict[str, list[dict]] | None
    gaps: list[str]
    holdings: list[CompanyOverviewItem] | None


@with_config(_OPEN)
class NavDay(TypedDict):
    date: str
    total_assets: str
    flow: str
    nav: str
    benchmark: str


@with_config(_OPEN)
class AccountNavData(TypedDict):
    account_id: str
    method: str
    benchmark: str
    basis: str
    opened_at: str
    as_of: str
    periods: list[dict]
    gaps: list[str]
    closes_behind: int
    pending_days: list[str]
    day: dict
    days: list[NavDay]


@with_config(_OPEN)
class PolicyCurrentData(TypedDict):
    activation: dict | None
    manifest: dict | None
    installed: bool


@with_config(_OPEN)
class PolicyGuideData(TypedDict):
    identity: str
    code_commit: str
    paths: NotRequired[list[str]]
    path: NotRequired[str]
    content: NotRequired[str]


@with_config(_OPEN)
class PolicyEvaluationData(TypedDict):
    id: int
    identity: str
    activation_id: int | None
    created_at: str
    created_by: int
    request_id: str
    mode: str
    input: dict
    result: dict
    capture_context: dict


@with_config(_OPEN)
class CycleRevisionData(TypedDict):
    account_id: str
    cycle_id: str
    company_key: str | None
    version: int
    source: str
    actor_key_id: int | None
    recorded_at: str
    request_hash: str
    evidence_hashes: list[str]
    snapshot: dict


@with_config(_OPEN)
class CycleHistoryData(TypedDict):
    revisions: list[CycleRevisionData]
    next_after_version: int


@with_config(_OPEN)
class AccountPositionsData(TypedDict):
    account_id: str
    version: int
    cash_flow_scope: str
    projection: dict


@with_config(_OPEN)
class AccountCurrentData(TypedDict):
    codes: list[str]
    source: dict | None
    policy_gaps: list[str]


@with_config(_OPEN)
class AccountStateData(TypedDict):
    account_id: str
    version: int
    account_scope: str
    is_bound: bool
    projection: dict
    tolerance: str
    cost_basis_configured: bool


@with_config(_OPEN)
class AccountEventsData(TypedDict):
    events: list[dict]
    next_after_id: int


@with_config(_OPEN)
class AccountReceiptData(TypedDict):
    receipt_id: int
    account_id: str
    status: str
    version: int
    request_hash: str
    key_id: int
    evidence_hashes: list[str]
    before: NotRequired[dict]
    after: NotRequired[dict]
    added: NotRequired[int]
    duplicates: NotRequired[int]
    voided: NotRequired[int]
    problems: NotRequired[list[dict]]


@with_config(_OPEN)
class ResearchSearchData(TypedDict):
    version: str
    page: int
    more: bool
    companies: list[dict]
    items: list[dict]
    queried_at: str
    status: str
    gaps: list[str]
    path: NotRequired[str]


@with_config(_OPEN)
class CapitalScoresData(TypedDict):
    rows: list[dict]
    totals: dict[str, dict]
    weighted_mean_pct: dict[str, dict[str, float]]
    horizons: list[int | str]
    selection: NotRequired[list[dict]]
    omitted_rows: NotRequired[int]
    owner_activity: dict | None
    execution_counts: NotRequired[dict[str, int]]
    execution_totals: NotRequired[dict[str, dict]]


@with_config(_OPEN)
class CapitalTaskStatus(TypedDict):
    close_day: str | None
    status: str
    error: str | None


class CapitalApplicability(TypedDict):
    status: Literal['current', 'superseded', 'expired', 'ledger_changed', 'policy_changed', 'policy_unavailable']
    reason: str | None


class CapitalOwnerResponse(TypedDict):
    id: int
    recommendation_id: int
    response: capital_recommendations.ResponseChoice
    label: str
    note: str | None
    created_at: str


@with_config(_OPEN)
class CapitalRecommendationItem(TypedDict):
    id: int
    close_day: str
    created_at: str
    decision: str
    keep_reason: str | None
    changes: list[dict]
    simulation: NotRequired[dict | None]
    holdings: NotRequired[list[dict]]
    review_items: NotRequired[list[dict]]
    citable_evidence: NotRequired[list[dict]]
    previous_decision: NotRequired[dict]
    review_responses: NotRequired[dict[str, str]]
    cash_after: float | str
    total_stop_risk_pct: float | str
    policy_notice: str | None
    worst_case: dict | None
    comparison: NotRequired[dict | None]
    alternatives: NotRequired[list[dict]]
    unknowns: NotRequired[list[str]]
    trade_notice: str | None
    applicability: CapitalApplicability
    versus_previous: NotRequired[dict | None]
    superseded_by: int | None
    correction: dict | None
    owner_response: NotRequired[CapitalOwnerResponse | None]


@with_config(_OPEN)
class CapitalRecommendationData(TypedDict):
    recommendation: CapitalRecommendationItem | None
    task: CapitalTaskStatus | None


@with_config(_OPEN)
class ResearchStatusData(TypedDict):
    version: str
    id: int
    kind: str
    code: str | None
    name: str | None
    status: str
    step: str | None
    error: str | None
    created_at: str
    finished_at: str | None
    report_id: int | None
    path: str
    gaps: NotRequired[list[str]]
    budget: NotRequired[dict]
    diagnostics: NotRequired[dict]
    input_mode: NotRequired[str]
    queue_ahead: NotRequired[int]
    queue_blockers: NotRequired[dict[str, int]]


@with_config(_OPEN)
class ResearchCardData(TypedDict):
    version: str
    code: str
    name: str
    report_id: int
    period: str | None
    created_at: str
    completed_at: str | None
    status: str
    current: dict
    pending_events: list[dict]
    checks: list[dict]
    check_failure: dict | None
    risks: list[str]
    checkpoints: list[dict]
    valuation_calc: dict | None
    open_questions: list


@with_config(_OPEN)
class ResearchReportData(TypedDict):
    version: str
    id: int
    run_id: int
    code: str
    name: str
    created_at: str
    status: str
    passed: bool
    error: str | None
    purpose: str
    question: str
    report: dict
    evidence: dict
    followups: list[dict]
    model_calls: NotRequired[list[dict | None]]
    input_mode: NotRequired[str]
    view: NotRequired[str]
    continuation: NotRequired[dict | None]
    revisions: NotRequired[dict]


@with_config(_OPEN)
class CompanyReportItem(TypedDict):
    id: int
    path: str


@with_config(_OPEN)
class CompanyReportsData(TypedDict):
    code: str
    reports: list[CompanyReportItem]
    page: int
    more: bool
    path: str
    gaps: list[str]


@with_config(_OPEN)
class CompanyLookupData(TypedDict):
    company: dict | None
    choices: list[dict]
    gaps: list[str]


@with_config(_OPEN)
class ResearchQueueData(TypedDict):
    active: list[dict]
    queried_at: str


@with_config(_OPEN)
class ScanReadData(TypedDict):
    version: str
    id: int
    status: str
    requested_at: str
    started_at: str | None
    finished_at: str | None
    error: str | None
    event_count: NotRequired[int]
    notification_count: NotRequired[int]
    gaps: NotRequired[list[dict]]
    path: NotRequired[str]
    summary: NotRequired[dict]
    events: NotRequired[list[dict]]
    notify: NotRequired[list[dict]]


@with_config(_OPEN)
class ScanReceiptData(ScanReadData):
    request_id: str
    scan_id: int


@with_config(_OPEN)
class RunReceiptData(TypedDict):
    run_id: int
    request_id: str
    path: str


@with_config(_OPEN)
class ScanWeeklyData(TypedDict):
    version: str
    since: str
    as_of: str
    status_distribution: dict[str, int]
    zone_distribution: dict[str, int]
    checkpoint_count: int
    forecast_count: int
    failures: list[dict]
    last_scan: dict | None
    coverage_gaps: list[dict]
    scan_id: NotRequired[int | None]
    status: NotRequired[str]
    event_count: NotRequired[int]
    backlog_count: NotRequired[int]
    review_failure_count: NotRequired[int]
    path: NotRequired[str]
    scan_scope: NotRequired[list[dict]]
    coverage: NotRequired[list[dict]]
    events: NotRequired[list[dict]]
    checkpoints: NotRequired[list[dict]]
    backlog: NotRequired[list[dict]]
    open_events: NotRequired[list[dict]]
    review_failures: NotRequired[list[dict]]


@with_config(_OPEN)
class BatchGroupSummary(TypedDict):
    codes: list[str]
    seats: int


@with_config(_OPEN)
class BatchSummaryData(TypedDict):
    batch_id: int
    status: str
    status_text: str
    error: str | None
    created_at: str
    as_of: str | None
    frozen_at: str | None
    path: str
    groups: dict[str, BatchGroupSummary]
    h1_meta: dict | None
    year: NotRequired[str]
    month: NotRequired[str]


@with_config(_OPEN)
class BatchListData(TypedDict):
    batches: list[BatchSummaryData]
    queried_at: str


@with_config(_OPEN)
class BatchData(BatchSummaryData):
    returns: dict | None
    batch: NotRequired[dict]


@with_config(_OPEN)
class AnnualBatchData(TypedDict):
    year: str
    batch_id: int | None
    status: str
    status_text: str
    path: str
    queried_at: str
    gaps: list[str]
    created_at: NotRequired[str]
    frozen_at: NotRequired[str | None]
    as_of: NotRequired[str | None]
    batch: NotRequired[dict]


class TradeRows(BaseModel):
    rows: list[dict]


_ARGUMENT_WORDING = tool_wording("external/tools/arguments.fields.json", {
    "research_report": (Report, ("compact",)),
    "research_search": (ResearchSearch, ("section", "history", "whole_library")),
    "research_reports": (CompanyReports, ("include_holdings",)),
    "research_request": (service.ResearchRequest, ("question", "independent")),
    "research_status": (ResearchStatus, ("run_id", "request_id")),
    "account_portfolio_analysis": (PortfolioAnalysis, ("request_id", "task_id", "latest", "question")),
    "account_stop_acknowledge": (AccountStopAcknowledge, ("action", "review_on", "recheck_price")),
    "capital_decision_respond": (CapitalDecisionRespond, ("response", "note")),
    "capital_recommendation": (CapitalRecommendation, ("compact",)),
    "capital_scores": (CapitalScores, ("compact", "recommendation_id")),
    "cycle_baseline": (cycle_models.CycleBaselineInitRequest, (None,)),
    "event": (ledger.Event, (None, "tax")),
}, templates={
    "event": dict(commission=(reconciliation.COMMISSION_CAP * 1000).normalize(),
                  minimum=reconciliation.MINIMUM_COMMISSION, venue=(reconciliation.VENUE_FEES * 1000).normalize()),
    "event.tax": dict(cut=trading_costs.STAMP_TAX_CUT.date().isoformat(),
                      rate=(Decimal(str(trading_costs.STAMP_TAX_RATE)) * 1000).normalize(),
                      previous=(trading_costs.STAMP_TAX_RATE_BEFORE_CUT * 1000).normalize()),
})
_NESTED_ROLES = {"account_cycle_analysis_initialize": "cycle_baseline", "account_submit": "event"}


@dataclass(frozen=True)
class Tool[Args: BaseModel]:
    name: str
    arguments: type[Args]
    result: type[BaseModel]
    handler: Callable[[Context, Args], BaseModel]

    access: Literal['read', 'write'] = 'read'
    collects: bool = False
    destructive: bool = False
    idempotent: bool = True

    def writes(self, arguments: dict | None) -> bool:
        # Discovery must advertise write capability, but task/latest reads are physically read-only.
        if self.arguments is PortfolioAnalysis:
            return bool(arguments and arguments.get('request_id') is not None
                        and arguments.get('task_id') is None and not arguments.get('latest'))
        return self.access == 'write'

    def describe(self) -> dict:
        role = _NESTED_ROLES.get(self.name, self.name)
        generator = (capital_decide.PROPOSAL_SCHEMA if self.arguments is CapitalCorrection else
                     schema_for(_ARGUMENT_WORDING[role]) if role in _ARGUMENT_WORDING else GenerateJsonSchema)
        return dict(name=self.name, version=1, description=_DESCRIPTIONS[self.name],
                    input_schema=self.arguments.model_json_schema(schema_generator=generator),
                    output_schema=self.result.model_json_schema(),
                    access=self.access, collects=self.collects, idempotent=self.idempotent,
                    errors=['invalid_arguments', 'forbidden', 'not_found', 'conflict', 'unavailable', 'timeout'])


def _request_scan(ctx: Context, args: ScanRequest) -> Payload:
    requester = service.requester(ctx.connection, ctx.principal)
    scan_id = scans.submit_request(ctx.connection, requester, args.request_id)
    receipt = scans.view(ctx.connection, scan_id, compact=True)
    return Payload(data=receipt | {'request_id': args.request_id, 'scan_id': scan_id})


def _research_status(ctx: Context, args: ResearchStatus) -> Payload:
    requester = service.requester(ctx.connection, ctx.principal) if args.request_id is not None else None
    view = service.research_status(ctx.connection, requester=requester, **args.model_dump())
    return Payload(data=view | service.run_link(view['id']))


def _research_report(ctx: Context, args: Report) -> Payload:
    view = service.report_view(ctx.connection, args.report_id, compact=args.compact)
    view['followups'] = [dict(row) | service.run_link(row['id'])
                         for row in reading.followups(ctx.connection, view['code'], args.report_id)]
    return Payload(data=view)


def _request_research(ctx: Context, args: service.ResearchRequest) -> Payload:
    requester = service.requester(ctx.connection, ctx.principal)
    receipt = service.request_research(ctx.connection, requester, **args.model_dump())
    summary = service.run_summary(ctx.connection, receipt['run_id'])
    return Payload(data=summary | receipt | {'request_id': args.request_id})


def _research_queue(ctx: Context, args: Arguments) -> Payload:
    active = [dict(row) | service.run_link(row['id']) for row in reading.active_runs(ctx.connection)]
    return Payload(data=dict(active=active, queried_at=db.now()))


REPORTS_PAGE = 50


def _company_reports(ctx: Context, args: CompanyReports) -> Payload:
    rows = [row for row in reading.stock_reports(ctx.connection, args.code)
            if args.include_holdings or row['input_mode'] == 'blind']
    start = (args.page - 1) * REPORTS_PAGE
    reports = [{key: row[key] for key in row.keys() if key != 'operating_series'} | {'path': f"/reports/{row['id']}"}
               for row in rows[start:start + REPORTS_PAGE]]
    return Payload(data=dict(code=args.code, reports=reports, page=args.page, more=len(rows) > start + REPORTS_PAGE,
                             path=f'/stock/{args.code}', gaps=[] if rows else ['该公司尚无研究报告']))


def _batch_list(ctx: Context, args: Arguments) -> Payload:
    items = [_batch_summary(batches.load(row)) for row in reading.batch_list(ctx.connection)]
    return Payload(data=dict(batches=items, queried_at=db.now()))


def _batch_summary(batch: dict) -> dict:
    created = datetime.fromisoformat(batch['created_at']).astimezone(db.SHANGHAI)
    summary = dict(batch_id=batch['id'], status=batch['status'], status_text=batches.STATUS_LABELS.get(batch['status'], batch['status']),
                   error=(batch['error'] or '')[:240] or None,
                   created_at=batch['created_at'], as_of=batch['as_of'], frozen_at=batch['frozen_at'],
                   path=f"/batches/{batch['id']}")
    period = {'year': created.strftime('%Y')} if batch['rule']['version'] == batches.ANNUAL_VERSION else {'month': created.strftime('%Y-%m')}
    groups = {name: {'codes': group['codes'], 'seats': group['seats']} for name, group in batch['groups'].items()}
    return summary | period | dict(groups=groups, h1_meta=batch['h1_meta'])


def _batch(ctx: Context, args: BatchRead) -> Payload:
    row = reading.batch(ctx.connection, args.batch_id)
    if row is None:
        raise ToolError('not_found', '批次不存在；可用 research_batch_list 查看全部批次', 404)
    batch = batches.load(row)
    data = _batch_summary(batch) | {'returns': batches.returns(batch) if batch['entry'] else None}
    if not args.compact:
        data['batch'] = {key: value for key, value in batch.items() if key != 'request_id'}
    return Payload(data=data)


def _request_batch(ctx: Context, args: BatchRequest) -> Payload:
    batch_id = service.request_batch(ctx.connection, service.requester(ctx.connection, ctx.principal),
                                     args.request_id, principal=ctx.principal)
    return _batch(ctx, BatchRead(batch_id=batch_id))


def _capital_view(read, ctx: Context, args: Arguments) -> Payload:
    conn = ctx.connection
    with nullcontext() if conn.in_transaction else db.transaction(conn, immediate=False):
        return Payload(data=read(conn, overview.bound_scope(conn), **dict(args)))


def _company_lookup(ctx: Context, args: CompanyLookup) -> Payload:
    from a_share_research import companies
    try:
        company, choices = companies.resolve(args.q)
    except ProviderTransportError:
        raise ToolError('unavailable', '暂时无法连接巨潮资讯，请稍后重试', 503) from None
    identity = lambda row: {'code': row['code'], 'name': row['zwjc'].replace(' ', '')}
    return Payload(data=dict(company=identity(company) if company else None, choices=[identity(c) for c in choices],
                             gaps=[] if company or choices else ['没有找到这家公司，请输入 6 位代码或简称']))


def _annual_batch(ctx: Context, year: str, *, submit: bool = False, compact: bool = True) -> Payload:
    data = service.annual_batch(ctx.connection, year, submit=submit, principal=ctx.principal)
    batch = data['batch']
    if compact:
        del data['batch']
    data['queried_at'] = db.now()
    if batch is None:
        return Payload(data=data | {'batch_id': None, 'status': 'absent', 'status_text': '尚无批次', 'path': '/batches',
                                    'gaps': ['该年度尚无批次']})
    gaps = [batch['error'][:240]] if batch['error'] else []
    gaps.extend(batch['research_gaps'])
    data.update(batch_id=batch['id'], status=batch['status'], status_text=batches.STATUS_LABELS.get(batch['status'], batch['status']),
                path=f"/batches/{batch['id']}", gaps=gaps, created_at=batch['created_at'],
                frozen_at=batch['frozen_at'], as_of=batch['as_of'])
    return Payload(data=data)


def _schedule(operation, ctx: Context, args: Arguments) -> Payload:
    return Payload(data=operation(ctx, **dict(args)))


def _policy_evaluation(evaluate, ctx: Context, args: PolicyMonitor) -> Payload:
    # Keep nested proposals as validated models when passing them to the policy service.
    return Payload(data=evaluate(ctx.connection, ctx.principal, ctx.database, **dict(args)))


def _authorized_read(read, ctx: Context, args: Arguments) -> Payload:
    return Payload(data=read(ctx.connection, ctx.principal, **dict(args)))


def _cycle_current(ctx: Context, args: CycleAnalysis) -> Payload:
    record = cycle_store.current(ctx.connection, args.bound_id, args.cycle_id)
    if record is None:
        raise ToolError('not_found', '尚无此持仓周期的分析记录', 404)
    return Payload(data=record)


@contextmanager
def _bound_write(ctx: Context, account_id: str):
    """One transaction in which the grant is still live and the account is still the bound one."""
    with db.transaction(ctx.connection):
        ledger.authorize(ctx.connection, ctx.principal)
        if account_view.bound_account_id(ctx.connection) != account_id:
            raise ToolError('conflict', '账户绑定已变化', 409)
        yield


def _cycle_update(ctx: Context, args: CycleAnalysisUpdate) -> Payload:
    with _bound_write(ctx, args.bound_id):
        return Payload(data=cycle_store.update(ctx.connection, args.bound_id, args.cycle_id, args.update,
                                               actor_key_id=ctx.principal.key_id))


def _cycle_review(ctx: Context, args: CycleReviewRead) -> Payload:
    from a_share_research.market import CloseHistory

    today = datetime.now(db.SHANGHAI).date()
    if args.cycle_id is None:
        return Payload(data=cycle_review.overview(ctx.connection, args.bound_id, CloseHistory(), today=today))
    return Payload(data=cycle_review.dossier(ctx.connection, args.bound_id, args.cycle_id, CloseHistory(), today=today))


def _cycle_review_save(ctx: Context, args: CycleReviewSave) -> Payload:
    with _bound_write(ctx, args.bound_id):
        return Payload(data=cycle_review.save(ctx.connection, args.bound_id, args.cycle_id, args.review,
                                              expected_version=args.expected_version,
                                              actor_key_id=ctx.principal.key_id))


def _stop_acknowledge(ctx: Context, args: AccountStopAcknowledge) -> Payload:
    if args.action == 'withdraw':
        data = stop_acknowledgements.withdraw(
            ctx.connection, ctx.principal, code=args.code, reason=args.reason, account_id=args.bound_id)
    else:
        assert args.reason is not None and args.review_on is not None
        data = stop_acknowledgements.acknowledge(
            ctx.connection, ctx.principal, code=args.code, reason=args.reason,
            review_on=args.review_on, recheck_price=args.recheck_price, account_id=args.bound_id)
    return Payload(data=data)


def _capital_respond(ctx: Context, args: CapitalDecisionRespond) -> Payload:
    with db.transaction(ctx.connection):
        policies.authorize(ctx.connection, ctx.principal)
        scope = overview.bound_scope(ctx.connection)
        return Payload(data=capital_recommendations.record_response(
            ctx.connection, scope, args.recommendation_id, args.response, args.note,
            created_by=ctx.principal.key_id))


def _evidence_directory(ctx: Context) -> Path:
    return ctx.database.resolve().parent / 'account-evidence'


def _account_nav(ctx: Context, args: AccountNav) -> Payload:
    from a_share_research.market import CloseHistory

    history = CloseHistory()
    return Payload(data=nav.daily(
        ctx.connection, ctx.principal, args.bound_id, today=nav.latest_close_day(datetime.now(db.SHANGHAI)),
        start=args.start, end=args.end, day=args.day, fetch_trading_days=history.trading_days, fetch_index=history.index,
        fetch_closes=history.closes, fetch_suspended=history.suspended))


def _store_evidence(ctx: Context, args: EvidenceUpload) -> Payload:
    try:
        content = base64.b64decode(args.content_base64, validate=True)
    except (ValueError, binascii.Error):
        raise ToolError('invalid_arguments', '凭证须为有效base64内容', 422) from None
    return Payload(data={'sha256': evidence.store(_evidence_directory(ctx), content)})


def _evaluate_posting(ctx: Context, receipt_id: int) -> dict:
    """Bring stops and reminders up to a posting. It is already durable, so a failed capture is only reported."""
    try:
        activation = policies.read_activation(ctx.connection)
        if activation is None:
            raise policies.PolicyError('生效政策尚未启用')
        saved = policy_service.evaluate_monitor(ctx.connection, ctx.principal, ctx.database,
                                                f"posting:{receipt_id}:{activation['id']}", activation['id'])
    except (policies.PolicyError, ledger.LedgerError, MarketDataError, ProviderTransportError) as exc:
        return dict(evaluation_id=None, error=redact_error(exc))
    return dict(evaluation_id=saved['id'], error=None)


def _account_submit(ctx: Context, args: AccountSubmit) -> Payload:
    result = ledger.submit(ctx.connection, ctx.principal, args.bound_id, args.batch, _evidence_directory(ctx))
    if result['status'] == 'posted':
        result |= policy_service.register_new_baselines(
            ctx.connection, ctx.principal, args.bound_id, result['receipt_id'],
            industry_cache_path(ctx.database.resolve().parent))
        result['monitor'] = _evaluate_posting(ctx, result['receipt_id'])
    return Payload(data=result)


def _research_coverage(ctx: Context, args: Arguments) -> TradeRows:
    conn = ctx.connection
    with nullcontext() if conn.in_transaction else db.transaction(conn, immediate=False):
        ledger.authorize(conn, ctx.principal)
        account_id = account_view.bound_account_id(conn)
        return TradeRows(rows=overview.research_available_at_trade(conn, account_id))


def _ledger_view(read, ctx: Context, args: Arguments) -> Payload:
    ledger.authorize(ctx.connection, ctx.principal)
    return Payload(data=read(ctx.connection, **dict(args)))


def _tool[Args: BaseModel](name: str, arguments: type[Args], result: type,
                           handler: Callable[[Context, Args], BaseModel], **kwargs) -> Tool[Args]:
    model = _payload(result) if is_typeddict(result) else result
    if not issubclass(model, BaseModel):
        raise TypeError(f'{name}: expected a Pydantic model or TypedDict result')
    return Tool(name, arguments, model, handler, **kwargs)


_TOOLS = (
    _tool('schedule_run', ScheduleRun, Payload, partial(_schedule, scheduling.run), access='write', collects=True),
    _tool('schedule_ack', ScheduleAck, Payload, partial(_schedule, scheduling.ack), access='write'),
    _tool('research_company_overview', Company, CompanyOverviewData, partial(_ledger_view, overview.company_overview)),
    _tool('account_portfolio_analysis', PortfolioAnalysis, PortfolioAnalysisData, lambda c, a: Payload(
              data=(portfolio_analysis.latest_required(c.connection, c.principal) if a.latest
                    else portfolio_analysis.request(c.connection, c.principal,
                                                    request_id=a.request_id, task_id=a.task_id, question=a.question))),
          access='write'),
    _tool('account_portfolio_overview', Arguments, PortfolioOverviewData, partial(_ledger_view, overview.portfolio_overview)),
    _tool('account_nav', AccountNav, AccountNavData, _account_nav, collects=True),
    _tool('policy_holdings_check', PolicyMonitor, Payload, partial(_policy_evaluation, policy_service.evaluate_holdings_check), access='write', collects=True),
    _tool('policy_portfolio_scenario', PolicyPortfolioScenario, Payload, partial(_policy_evaluation, policy_service.portfolio_scenario), access='write'),
    _tool('policy_position_size', PolicyPositionSize, Payload, partial(_policy_evaluation, policy_service.position_size), access='write'),
    _tool('policy_monitor', PolicyMonitor, Payload, partial(_policy_evaluation, policy_service.evaluate_monitor), access='write', collects=True),
    _tool('policy_current', Arguments, PolicyCurrentData, partial(_authorized_read, policies.current)),
    _tool('policy_guide', PolicyGuide, PolicyGuideData,
          lambda c,a: Payload(data=policies.guide(c.connection,c.principal,a.path))),
    _tool('policy_evaluation', PolicyEvaluation, PolicyEvaluationData, partial(_authorized_read, policies.evaluation)),
    _tool('account_cycle_analysis_initialize', CycleAnalysisInitialize, Payload,
          lambda c, a: Payload(data=policy_service.initialize_cycle_baseline(
              c.connection, c.principal, a.bound_id, a.cycle_id, a.initialize)),
          access='write'),
    _tool('account_cycle_analysis_current', CycleAnalysis, CycleRevisionData,
          _cycle_current),
    _tool('account_cycle_analysis_history', CycleAnalysisHistory, CycleHistoryData,
          lambda c, a: Payload(data=cycle_store.history(
              c.connection, a.bound_id, a.cycle_id, after_version=a.after_version, limit=a.limit))),
    _tool('account_cycle_analysis_update', CycleAnalysisUpdate, Payload,
          _cycle_update, access='write'),
    _tool('account_cycle_review', CycleReviewRead, CycleReviewData, _cycle_review, collects=True),
    _tool('account_cycle_review_save', CycleReviewSave, Payload, _cycle_review_save, access='write'),
    _tool('account_positions', Account, AccountPositionsData,
          partial(_authorized_read, position_store.state)),
    _tool('account_current', Arguments, AccountCurrentData, partial(_authorized_read, account_view.current)),
    _tool('account_evidence', EvidenceUpload, Payload, _store_evidence, access='write'),
    _tool('account_state', Account, AccountStateData,
          partial(_authorized_read, ledger.state)),
    _tool('account_submit', AccountSubmit, Payload, _account_submit, access='write', collects=True, destructive=True),
    _tool('account_events', AccountEvents, AccountEventsData,
          partial(_authorized_read, ledger.events)),
    _tool('account_receipt', AccountReceipt, AccountReceiptData,
          partial(_authorized_read, ledger.receipt)),
    _tool('account_observe', AccountObserve, Payload,
          lambda c, a: Payload(data=ledger.observe(c.connection, c.principal, a.bound_id, a.observation,
                                                  _evidence_directory(c), a.evidence_hash)), access='write'),
    _tool('account_stop_acknowledge', AccountStopAcknowledge, Payload, _stop_acknowledge,
          access='write', idempotent=True),
    _tool('research_search', ResearchSearch, ResearchSearchData,
          lambda c, a: Payload(data=service.research_search(c.connection, **a.model_dump()))),
    _tool('capital_decision_request', Arguments, Payload,
          lambda c, a: Payload(data=service.request_capital_decision(c.connection, c.principal)),
          access='write', collects=True),
    _tool('capital_decision_correct', CapitalCorrection, Payload,
          lambda c, a: Payload(data=capital_decide.correct(
              c.connection, c.principal, a.recommendation_id, a.reason, a.proposal.model_dump(exclude_unset=True))),
          access='write', collects=True),
    _tool('capital_decision_respond', CapitalDecisionRespond, Payload, _capital_respond,
          access='write', idempotent=True),
    _tool('capital_scores', CapitalScores, CapitalScoresData, partial(_capital_view, overview.capital_scores)),
    _tool('capital_recommendation', CapitalRecommendation, CapitalRecommendationData, partial(_capital_view, overview.capital_recommendation)),
    _tool('research_request', service.ResearchRequest, RunReceiptData, _request_research, access='write', collects=True),
    _tool('research_status', ResearchStatus, ResearchStatusData, _research_status),
    _tool('research_card', Company, ResearchCardData,
          lambda c, a: Payload(data=research_queries.company_card(c.connection, a.code))),
    _tool('research_report', Report, ResearchReportData, _research_report),
    _tool('research_reports', CompanyReports, CompanyReportsData, _company_reports),
    _tool('research_company_lookup', CompanyLookup, CompanyLookupData, _company_lookup, collects=True),
    _tool('research_queue', Arguments, ResearchQueueData, _research_queue),
    _tool('research_scan_request', ScanRequest, ScanReceiptData, _request_scan, access='write'),
    _tool('research_scan_read', ScanRead, ScanReadData, lambda c, a: Payload(data=scans.view(c.connection, a.scan_id, compact=a.compact))),
    _tool('research_scan_weekly', ScanView, ScanWeeklyData, lambda c, a: Payload(data=scans.weekly(c.connection, compact=a.compact))),
    _tool('research_batch_annual_request', AnnualBatch, AnnualBatchData, lambda c, a: _annual_batch(c, a.year, submit=True), access='write', collects=True),
    _tool('research_batch_list', Arguments, BatchListData, _batch_list),
    _tool('research_batch', BatchRead, BatchData, _batch),
    _tool('research_batch_request', BatchRequest, BatchData, _request_batch, access='write', collects=True),
    _tool('research_batch_annual_status', AnnualBatchStatus, AnnualBatchData, lambda c, a: _annual_batch(c, a.year, compact=a.compact)),
    _tool('account_research_coverage', Arguments, TradeRows, _research_coverage),
)
TOOLS = {tool.name: tool for tool in _TOOLS}
assert len(TOOLS) == len(_TOOLS), 'Duplicate tool names in registry'
_DESCRIPTIONS = load_texts('external/tools/descriptions.json', *TOOLS)
for _name in TOOLS:
    assert re.fullmatch(r'[a-z][a-z0-9_]*', _name), f'Invalid tool name: {_name!r}'


def visible_tools() -> list[Tool]:
    return list(TOOLS.values())


def authorize_tool(ctx: Context, tool: Tool | None) -> Tool:
    if tool is None:
        raise UnknownTool('not_found', '工具不存在', 404)
    # Recheck the grant on the connection that will perform the operation.
    if not api_keys.is_active(ctx.connection, ctx.principal.key_id):
        raise ToolError('forbidden', '凭据无效或已撤销', 403)
    return tool


def invoke(ctx: Context, name: str, arguments: dict) -> dict:
    """Reject scope/shape errors before invoking a handler; never upgrades caller privileges."""
    tool = authorize_tool(ctx, TOOLS.get(name))
    try:
        parsed = tool.arguments.model_validate(arguments)
    except ValidationError as exc:
        raise ToolError('invalid_arguments', validation_message(exc.errors(include_input=False)), 422) from None
    try:
        if isinstance(parsed, Account):
            ledger.authorize(ctx.connection, ctx.principal)
            account_id = account_view.bound_account_id(ctx.connection)
            if parsed.account_id is not None and parsed.account_id != account_id:
                raise ToolError('conflict', 'account_id 与当前绑定账户不一致，请核对账户或省略此字段', 409)
            parsed.account_id = account_id
        return tool.result.model_validate(tool.handler(ctx, parsed)).model_dump(mode='json')
    except (research_queries.RequestError, ledger.LedgerError, policies.PolicyError) as exc:
        raise domain_error(exc) from None
    except evidence.EvidenceError as exc:
        raise ToolError('invalid_arguments', str(exc), 422) from None
    except ProviderTransportError:
        raise ToolError('unavailable', '上游服务暂不可用，请稍后用原请求重试', 503) from None
