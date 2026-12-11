"""Typed tool discovery and dispatch shared by in-process and HTTP callers."""
from __future__ import annotations

import base64
import binascii
import re
from contextlib import nullcontext
from datetime import date, datetime
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Annotated, Callable, Literal, NotRequired, TypedDict

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, create_model, with_config

from a_share_research import api_keys, batches, db, overview, reading, research_queries, scans, service
from a_share_research.account import cycle_models, cycle_store, evidence, ledger, nav, position_store
from a_share_research.account.positions import Text
from a_share_research.core.market_data import ProviderTransportError
from a_share_research.policy import account_view, registry as policies, service as policy_service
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


class MethodQuery(Arguments):
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


class MethodCard(Arguments):
    card: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')


class PriceRequest(Company):
    request_id: str = Field(min_length=1, max_length=128)


class RunRetry(Arguments):
    run_id: int = Field(gt=0)


class ResearchSearch(Arguments):
    q: str = Field(max_length=100)
    code: str | None = Field(default=None, pattern=r'^[0-9]{6}$')
    section: Literal['risks', 'checkpoints', 'answer', 'business', 'financial', 'stance', 'prior_status'] | None = None
    history: bool = False
    whole_library: bool = Field(default=False, description='true 时不按查询中的公司名收窄，检索全库')
    page: int = Field(default=1, ge=1, le=10000)


class CompanyLookup(Arguments):
    q: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20)]


class CompanyReports(Company):
    include_holdings: bool = Field(default=False, description='true 时同时列出知仓研究报告')
    page: int = Field(default=1, ge=1, le=1000)


class BatchRequest(Arguments):
    request_id: str = Field(min_length=1, max_length=128)


class BatchRead(Arguments):
    batch_id: int = Field(gt=0)
    compact: bool = True


class AnnualBatch(Arguments):
    year: str = Field(pattern=r'^[0-9]{4}$')


class AnnualBatchStatus(AnnualBatch):
    compact: bool = True


class ResearchStatus(Arguments):
    run_id: int | None = Field(default=None, gt=0, description='与 request_id 二选一')
    request_id: str | None = Field(default=None, min_length=1, max_length=128, description='与 run_id 二选一')
    compact: bool = True


class ReportFeedback(service.FeedbackRequest):
    report_id: int = Field(gt=0)


class ScanRequest(Arguments):
    request_id: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$')


class ScanView(Arguments):
    compact: bool = True


class ScanRead(ScanView):
    scan_id: int = Field(gt=0)


class SubscriptionCodes(Arguments):
    codes: list[str]


class ScheduleRun(Arguments):
    job: Literal['stop_alert', 'daily_brief', 'advisor_scan', 'advisor_weekly', 'capital_decide',
                 'annual_submit', 'annual_status', 'judgment_scoring']
    slot: str = Field(min_length=1, max_length=16)


class ScheduleAck(Arguments):
    run_id: int = Field(gt=0)


class PolicyGuide(Arguments):
    path: str | None = None


class PolicyEvaluation(Arguments):
    evaluation_id: int = Field(gt=0)


class PolicyMonitor(Arguments):
    request_id: str = Field(min_length=1, max_length=128)
    expected_activation_id: int = Field(gt=0)


class PolicyPositionSize(PolicyMonitor):
    monitor_evaluation_id: int = Field(gt=0)
    proposal: policy_service.PositionProposal


class PolicyPortfolioScenario(PolicyMonitor):
    monitor_evaluation_id: int = Field(gt=0)
    proposal: policy_service.ScenarioProposal


class Account(Arguments):
    account_id: str | None = Field(default=None, min_length=1, max_length=80)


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


class CycleAnalysis(Account):
    cycle_id: Text


class CycleAnalysisInitialize(CycleAnalysis):
    initialize: cycle_models.CycleBaselineInitRequest


class CycleAnalysisUpdate(CycleAnalysis):
    update: cycle_models.CycleAnalysisUpdateRequest


class CycleAnalysisHistory(CycleAnalysis):
    after_version: int = Field(default=-1, ge=-1)
    limit: int = Field(default=100, ge=1, le=1000)


class EvidenceMetadata(Arguments):
    filename: str | None = Field(default=None, min_length=1, max_length=200)
    label: str | None = Field(default=None, min_length=1, max_length=80)


class EvidenceUpload(EvidenceMetadata):
    content_base64: str = Field(max_length=28 * 1024 * 1024)


class RecentEvidence(Arguments):
    limit: int = Field(default=10, ge=1, le=100)


class Payload(BaseModel):
    data: dict


_OPEN = ConfigDict(extra='allow')


def _payload(name: str, data: type) -> type[Payload]:
    return create_model(name, __base__=Payload, __config__=ConfigDict(from_attributes=True), data=(data, ...))


@with_config(_OPEN)
class CompanyOverviewItem(TypedDict):
    code: str
    name: str | None
    path: str
    evidence_path: str
    held: bool
    position: dict | None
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
class PortfolioOverviewData(TypedDict):
    account: dict | None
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
class AccountEvidenceRecentData(TypedDict):
    evidence: list[dict]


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
class ResearchCardsData(TypedDict):
    version: str
    cards: list[dict]
    missing: list[dict]
    holdings_available: NotRequired[bool]


@with_config(_OPEN)
class CapitalScoresData(TypedDict):
    rows: list[dict]
    totals: dict[str, dict]
    weighted_mean_pct: dict[str, dict[str, float]]
    horizons: list[int | str]
    selection: list[dict]
    owner_activity: dict | None


@with_config(_OPEN)
class CapitalTaskStatus(TypedDict):
    close_day: str | None
    status: str
    error: str | None


@with_config(_OPEN)
class CapitalRecommendationItem(TypedDict):
    id: int
    close_day: str
    created_at: str
    decision: str
    keep_reason: str | None
    changes: list[dict]
    simulation: dict | None
    holdings: list[dict]
    cash_after: float | str
    total_stop_risk_pct: float | str
    policy_notice: str | None
    comparison: dict | None
    alternatives: list[dict]
    unknowns: list[str]
    trade_notice: str | None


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
    price: NotRequired[dict | None]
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
class ResearchMethodsData(TypedDict):
    cards: list[dict]
    gaps: list[str]


@with_config(_OPEN)
class ResearchMethodData(TypedDict):
    card: dict | None
    path: str
    gaps: list[str]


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


@with_config(_OPEN)
class CompanyReportsData(TypedDict):
    code: str
    reports: list[dict]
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
    pending_reviews: list[dict]
    pending_more: bool
    queried_at: str


@with_config(_OPEN)
class ResearchPriceData(TypedDict):
    code: str
    price: dict | None
    path: str
    queried_at: str
    gaps: list[str]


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
    subscriptions: NotRequired[list[dict]]
    scan_scope: NotRequired[list[dict]]
    coverage: NotRequired[list[dict]]
    events: NotRequired[list[dict]]
    checkpoints: NotRequired[list[dict]]
    backlog: NotRequired[list[dict]]
    open_events: NotRequired[list[dict]]
    review_failures: NotRequired[list[dict]]


@with_config(_OPEN)
class SubscriptionsData(TypedDict):
    version: str
    subscriptions: list[dict]
    status: str
    as_of: str
    path: str
    gaps: list[dict]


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


CompanyOverviewPayload = _payload('CompanyOverviewPayload', CompanyOverviewData)
PortfolioOverviewPayload = _payload('PortfolioOverviewPayload', PortfolioOverviewData)
AccountNavPayload = _payload('AccountNavPayload', AccountNavData)
PolicyCurrentPayload = _payload('PolicyCurrentPayload', PolicyCurrentData)
PolicyGuidePayload = _payload('PolicyGuidePayload', PolicyGuideData)
PolicyEvaluationPayload = _payload('PolicyEvaluationPayload', PolicyEvaluationData)
CycleRevisionPayload = _payload('CycleRevisionPayload', CycleRevisionData)
CycleHistoryPayload = _payload('CycleHistoryPayload', CycleHistoryData)
AccountPositionsPayload = _payload('AccountPositionsPayload', AccountPositionsData)
AccountCurrentPayload = _payload('AccountCurrentPayload', AccountCurrentData)
AccountEvidenceRecentPayload = _payload('AccountEvidenceRecentPayload', AccountEvidenceRecentData)
AccountStatePayload = _payload('AccountStatePayload', AccountStateData)
AccountEventsPayload = _payload('AccountEventsPayload', AccountEventsData)
AccountReceiptPayload = _payload('AccountReceiptPayload', AccountReceiptData)
ResearchSearchPayload = _payload('ResearchSearchPayload', ResearchSearchData)
ResearchCardsPayload = _payload('ResearchCardsPayload', ResearchCardsData)
CapitalScoresPayload = _payload('CapitalScoresPayload', CapitalScoresData)
CapitalRecommendationPayload = _payload('CapitalRecommendationPayload', CapitalRecommendationData)
ResearchStatusPayload = _payload('ResearchStatusPayload', ResearchStatusData)
ResearchCardPayload = _payload('ResearchCardPayload', ResearchCardData)
ResearchMethodsPayload = _payload('ResearchMethodsPayload', ResearchMethodsData)
ResearchMethodPayload = _payload('ResearchMethodPayload', ResearchMethodData)
ResearchReportPayload = _payload('ResearchReportPayload', ResearchReportData)
CompanyReportsPayload = _payload('CompanyReportsPayload', CompanyReportsData)
CompanyLookupPayload = _payload('CompanyLookupPayload', CompanyLookupData)
ResearchQueuePayload = _payload('ResearchQueuePayload', ResearchQueueData)
ResearchPricePayload = _payload('ResearchPricePayload', ResearchPriceData)
ScanReadPayload = _payload('ScanReadPayload', ScanReadData)
ScanWeeklyPayload = _payload('ScanWeeklyPayload', ScanWeeklyData)
SubscriptionsPayload = _payload('SubscriptionsPayload', SubscriptionsData)
BatchListPayload = _payload('BatchListPayload', BatchListData)
BatchPayload = _payload('BatchPayload', BatchData)
AnnualBatchPayload = _payload('AnnualBatchPayload', AnnualBatchData)


class TradeRows(BaseModel):
    rows: list[dict]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    arguments: type[BaseModel]
    result: type[BaseModel]
    handler: Callable[[Context, BaseModel], BaseModel]

    access: Literal['read', 'write'] = 'read'
    collects: bool = False
    destructive: bool = False
    idempotent: bool = True

    def describe(self) -> dict:
        return dict(name=self.name, version=1, description=self.description,
                    input_schema=self.arguments.model_json_schema(), output_schema=self.result.model_json_schema(),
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


def _queue_run(submit, ctx: Context, args: BaseModel) -> Payload:
    receipt = submit(ctx.connection, service.requester(ctx.connection, ctx.principal), **args.model_dump())
    summary = service.run_summary(ctx.connection, receipt['run_id'])
    return Payload(data=summary | receipt | {'request_id': args.request_id})


def _price(ctx: Context, args: Company) -> Payload:
    price = reading.latest_price(ctx.connection, args.code)
    if price is not None:
        del price['ladder']  # Page layout for the chart, derived from `levels`.
    return Payload(data=dict(code=args.code, price=price, path=f'/stock/{args.code}#price', queried_at=db.now(),
                             gaps=[] if price else ['尚无价格参考，可用 research_price_request 发起']))


def _retry(ctx: Context, args: RunRetry) -> Payload:
    run_id = service.retry_run(ctx.connection, args.run_id)
    return Payload(data=service.run_summary(ctx.connection, run_id) | service.run_link(run_id)
                   | {'retry_of': args.run_id})


def _research_queue(ctx: Context, args: Arguments) -> Payload:
    pending, more = reading.pending_reviews(ctx.connection)
    listed = {row['id'] for row in pending}
    active = [dict(row) | service.run_link(row['id']) for row in reading.active_runs(ctx.connection)
              if row['id'] not in listed]
    reviews = [row | {'path': f"/reports/{row['parent_id']}{row['anchor']}", 'run_path': f"/runs/{row['id']}"}
               for row in pending]
    return Payload(data=dict(active=active, pending_reviews=reviews, pending_more=more, queried_at=db.now()))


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
    record = cycle_store.current(ctx.connection, args.account_id, args.cycle_id)
    if record is None:
        raise ToolError('not_found', '尚无此持仓周期的分析记录', 404)
    return Payload(data=record)


def _cycle_update(ctx: Context, args: CycleAnalysisUpdate) -> Payload:
    with db.transaction(ctx.connection):
        ledger.authorize(ctx.connection, ctx.principal)
        if account_view.bound_account_id(ctx.connection) != args.account_id:
            raise ToolError('conflict', '账户绑定已变化', 409)
        return Payload(data=cycle_store.update(ctx.connection, args.account_id, args.cycle_id, args.update,
                                               actor_key_id=ctx.principal.key_id))


def _evidence_directory(ctx: Context) -> Path:
    return ctx.database.resolve().parent / 'account-evidence'


def _account_nav(ctx: Context, args: AccountNav) -> Payload:
    from a_share_research.market import CloseHistory

    history = CloseHistory()
    return Payload(data=nav.daily(
        ctx.connection, ctx.principal, args.account_id, today=nav.latest_close_day(datetime.now(db.SHANGHAI)),
        start=args.start, end=args.end, fetch_trading_days=history.trading_days, fetch_index=history.index,
        fetch_closes=history.closes, fetch_suspended=history.suspended))


def _store_evidence(ctx: Context, args: EvidenceUpload) -> Payload:
    try:
        content = base64.b64decode(args.content_base64, validate=True)
    except (ValueError, binascii.Error):
        raise ToolError('invalid_arguments', '凭证须为有效base64内容', 422) from None
    sha = evidence.store(_evidence_directory(ctx), content)
    evidence.record_upload(ctx.connection, sha, ctx.principal.key_id, args.filename, args.label)
    return Payload(data={'sha256': sha})


def _recent_evidence(ctx: Context, args: RecentEvidence) -> Payload:
    try:
        items = evidence.recent_uploads(ctx.connection, _evidence_directory(ctx), args.limit)
    except evidence.EvidenceError as exc:
        raise ToolError('unavailable', '账户证据暂不可用，请核对证据目录与文件权限', 503) from exc
    return Payload(data={'evidence': items})


def _research_coverage(ctx: Context, args: Arguments) -> TradeRows:
    conn = ctx.connection
    with nullcontext() if conn.in_transaction else db.transaction(conn, immediate=False):
        ledger.authorize(conn, ctx.principal)
        account_id = account_view.bound_account_id(conn)
        return TradeRows(rows=ledger.research_available_at_trade(conn, account_id))


def _method_catalog() -> tuple[list[dict], list[str]]:
    from a_share_research.research_tools import method_cards, method_cards_dir

    root = method_cards_dir()
    if not root.is_dir():
        return [], ['方法卡目录未挂载，请检查 METHOD_CARDS_DIR']
    catalog = method_cards(root)
    return catalog, [] if catalog else ['方法卡目录没有可用卡片，请检查已审核卡的 stable 状态']


def _research_methods(ctx: Context, args: MethodQuery) -> Payload:
    from a_share_research.research_tools import research_methods

    catalog, gaps = _method_catalog()
    if not catalog:
        return Payload(data=dict(cards=[], gaps=gaps))
    return Payload(data=dict(cards=research_methods(ctx.connection, args.query, catalog=catalog), gaps=[]))


def _research_method(ctx: Context, args: MethodCard) -> Payload:
    catalog, gaps = _method_catalog()
    card = next((item for item in catalog if item['card'] == args.card), None)
    if card is None and not gaps:
        raise ToolError('not_found', '没有找到这张方法卡；可用 research_methods 按关键词检索', 404)
    return Payload(data=dict(card=card, path=f'/methods/{args.card}', gaps=gaps))


def _ledger_view(read, ctx: Context, args: Arguments) -> Payload:
    ledger.authorize(ctx.connection, ctx.principal)
    return Payload(data=read(ctx.connection, **dict(args)))


_TOOLS = (
    Tool('schedule_run', '按上海时段受理或查回定时任务；扫描运行中可按原时段轮询',
         ScheduleRun, Payload, partial(_schedule, scheduling.run), access='write', collects=True),
    Tool('schedule_ack', '打印正文后确认本凭据的定时运行；重复确认返回原记录',
         ScheduleAck, Payload, partial(_schedule, scheduling.ack), access='write'),
    Tool('research_company_overview', '读取公司研究、公告复核、本次持仓周期与已保存的监控判断',
         Company, CompanyOverviewPayload, partial(_ledger_view, overview.company_overview)),
    Tool('account_portfolio_overview', '读取已核实持仓的研究、在仓论点、监控判断与待补资料',
         Arguments, PortfolioOverviewPayload, partial(_ledger_view, overview.portfolio_overview)),
    Tool('account_nav', '按绑定账本与收盘价逐日计算单位净值，对照 H00906 全收益给出开户以来、近1月、今年以来及可选区间的收益与超额',
         AccountNav, AccountNavPayload, _account_nav, collects=True),
    Tool('policy_holdings_check', '采集并保存持仓检查与流动性延迟复核证据，保留市场数据缺口',
         PolicyMonitor, Payload, partial(_policy_evaluation, policy_service.evaluate_holdings_check), access='write', collects=True),
    Tool('policy_portfolio_scenario', '基于已保存监控评估，按指定卖出股数和费用试算并保存静态风险情景',
         PolicyPortfolioScenario, Payload, partial(_policy_evaluation, policy_service.portfolio_scenario), access='write'),
    Tool('policy_position_size', '基于已保存监控评估，按拟买入条件试算并保存风险预算定仓',
         PolicyPositionSize, Payload, partial(_policy_evaluation, policy_service.position_size), access='write'),
    Tool('policy_monitor', '从已核对的绑定账本采集行情，按生效政策保存评估与原始输入；来源与时点随回执返回',
         PolicyMonitor, Payload, partial(_policy_evaluation, policy_service.evaluate_monitor), access='write', collects=True),
    Tool('policy_current', '读取生效政策身份、参数与实装状态',
         Arguments, PolicyCurrentPayload, partial(_authorized_read, policies.current)),
    Tool('policy_guide', '列出或读取当前运行镜像内的政策指南文档',
         PolicyGuide, PolicyGuidePayload,
         lambda c,a: Payload(data=policies.guide(c.connection,c.principal,a.path))),
    Tool('policy_evaluation', '读取已保存的政策重放输入、结果与身份',
         PolicyEvaluation, PolicyEvaluationPayload, partial(_authorized_read, policies.evaluation)),
    Tool('account_cycle_analysis_initialize', '以证据和生效政策初始化在仓周期的政策基线', CycleAnalysisInitialize, Payload,
         lambda c,a: Payload(data=policy_service.initialize_cycle_baseline(c.connection,c.principal,a.account_id,a.cycle_id,a.initialize)),
         access='write'),
    Tool('account_cycle_analysis_current', '读取指定账户与周期的最新分析状态', CycleAnalysis, CycleRevisionPayload,
         _cycle_current),
    Tool('account_cycle_analysis_history', '读取指定账户周期的不可变分析历史，保留已作废周期', CycleAnalysisHistory, CycleHistoryPayload,
         lambda c,a: Payload(data=cycle_store.history(c.connection,a.account_id,a.cycle_id,after_version=a.after_version,limit=a.limit))),
    Tool('account_cycle_analysis_update', '追加指定账户周期的论点、L3、预警与Tier状态', CycleAnalysisUpdate, Payload,
         _cycle_update, access='write'),
    Tool('account_positions', '读取新账本成本和周期投影；现金流仅自期初累计', Account, AccountPositionsPayload,
         partial(_authorized_read, position_store.state)),
    Tool('account_current', '读取绑定账本的在仓公司代码与来源',
         Arguments, AccountCurrentPayload, partial(_authorized_read, account_view.current)),
    Tool('account_evidence', '上传截图或交割单，可带文件名和标签；每次记录上传并返回内容 SHA-256',
         EvidenceUpload, Payload, _store_evidence, access='write', idempotent=False),
    Tool('account_evidence_recent', '按上传时间倒序列出凭证的 SHA-256、上传时间、文件名、标签、来源和字节数，同一哈希只列最近一次',
         RecentEvidence, AccountEvidenceRecentPayload, _recent_evidence),
    Tool('account_state', '查询账户账本版本、股数与现金余额', Account, AccountStatePayload,
         partial(_authorized_read, ledger.state)),
    Tool('account_submit', '完整对账后追加账户流水与回执，支持作废并提交更正流水', AccountSubmit, Payload,
         lambda c,a: Payload(data=ledger.submit(c.connection, c.principal, a.account_id, a.batch,
             _evidence_directory(c))),
         access='write', destructive=True),
    Tool('account_events', '分页读取原事件与作废状态，按事件编号更正', AccountEvents, AccountEventsPayload,
         partial(_authorized_read, ledger.events)),
    Tool('account_receipt', '查阅对账回执', AccountReceipt, AccountReceiptPayload,
         partial(_authorized_read, ledger.receipt)),
    Tool('account_observe', '按凭证记录账户资产观察快照', AccountObserve, Payload,
         lambda c,a: Payload(data=ledger.observe(c.connection,c.principal,a.account_id,a.observation,
                                                _evidence_directory(c),a.evidence_hash)), access='write'),
    Tool('research_search', '按公司或内容检索已有报告，返回匹配段落摘要和链接', ResearchSearch, ResearchSearchPayload,
         lambda c, a: Payload(data=service.research_search(c.connection, **a.model_dump()))),
    Tool('research_cards', '读取论点卡', Arguments, ResearchCardsPayload,
         lambda c, a: Payload(data=service.company_cards(c.connection))),
    Tool('capital_decision_request', '为绑定资金范围的最近收盘日发起资金决定；重复发起返回同一任务和状态，快照后账本有新入账时追加按最新账本重算的新任务',
         Arguments, Payload,
         lambda c, a: Payload(data=service.request_capital_decision(c.connection, c.principal)),
         access='write', collects=True),
    Tool('capital_scores', '读取开户以来各资金决定的模拟记分明细与按期限累计的宿主及 AI 合计',
         Arguments, CapitalScoresPayload, partial(_capital_view, overview.capital_scores)),
    Tool('capital_recommendation', '查询绑定账户范围的收盘资金建议与宿主裁决，省略建议编号取最新一条',
         CapitalRecommendation, CapitalRecommendationPayload, partial(_capital_view, overview.capital_recommendation)),
    Tool('research_request', '提交单股研究，立即返回任务编号、状态和进度页；holdings_context=true 时受理即冻结目标公司持仓快照；independent=true 仅用于为缺独立二检或首卡未覆盖重大披露的候选发起无自定义问题的开仓盲研二检',
         service.ResearchRequest, Payload, partial(_queue_run, service.request_research), access='write', collects=True),
    Tool('research_status', '按任务编号或原凭据的请求编号查询研究状态，compact=false 展开诊断与预算',
         ResearchStatus, ResearchStatusPayload, _research_status),
    Tool('research_feedback', '按报告段落提交纠错，返回核查任务编号、状态和进度页',
         ReportFeedback, Payload, partial(_queue_run, service.request_feedback), access='write'),
    Tool('research_card', '读取指定公司论点卡', Company, ResearchCardPayload,
         lambda c, a: Payload(data=service.company_card(c.connection, a.code))),
    Tool('research_methods', '按空格分隔的关键词检索最多五张已审核方法卡，返回标题、含适用条件的正文与来源链接',
         MethodQuery, ResearchMethodsPayload, _research_methods),
    Tool('research_report', '读取报告及证据', Report, ResearchReportPayload, _research_report),
    Tool('research_reports', '分页列出指定公司的研究报告编号、期间、复核结果与结论，新报告在前；默认只列盲研究',
         CompanyReports, CompanyReportsPayload, _company_reports),
    Tool('research_company_lookup', '按六位代码或简称片段在巨潮目录中查找公司，重名时返回候选',
         CompanyLookup, CompanyLookupPayload, _company_lookup, collects=True),
    Tool('research_method', '按卡片编号读取一张已审核方法卡全文与来源', MethodCard, ResearchMethodPayload, _research_method),
    Tool('research_queue', '读取排队、运行中与近期未重试的失败任务，以及未闭环的报告纠错核查',
         Arguments, ResearchQueuePayload, _research_queue),
    Tool('research_retry', '按原输入重试已失败的研究、纠错核查或价格参考；同一失败任务重复调用返回同一新任务',
         RunRetry, Payload, _retry, access='write', destructive=True),
    Tool('research_price_request', '为已研究过的公司提交价格参考任务，返回任务编号与进度页；按 research_status 查询',
         PriceRequest, Payload, partial(_queue_run, service.request_price), access='write'),
    Tool('research_price', '读取指定公司最新价格参考的价位、依据收盘日、有效期与是否过期',
         Company, ResearchPricePayload, _price),
    Tool('research_scan_request', '按原凭据与请求编号提交或找回扫描，采集由 worker 执行',
         ScanRequest, Payload, _request_scan, access='write'),
    Tool('research_scan_read', '读取扫描状态、事件数和缺口，compact=false 展开事件及通知',
         ScanRead, ScanReadPayload, lambda c, a: Payload(data=scans.view(c.connection, a.scan_id, compact=a.compact))),
    Tool('research_scan_weekly', '读取近七日扫描分布和覆盖缺口，compact=false 展开周报',
         ScanView, ScanWeeklyPayload, lambda c, a: Payload(data=scans.weekly(c.connection, compact=a.compact))),
    Tool('research_subscriptions', '读取显式订阅及最近收盘时点', Arguments, SubscriptionsPayload,
         lambda c, a: Payload(data=scans.subscription_view(scans.subscriptions(c.connection)))),
    Tool('research_subscriptions_replace', '按公司代码完整替换外部订阅，提交空列表清空外部订阅',
         SubscriptionCodes, Payload, lambda c, a: Payload(data=scans.subscription_view(
             scans.replace_subscriptions(c.connection, a.codes,
                                         authorize=lambda conn: authorize_tool(replace(c, connection=conn),
                                                                               TOOLS['research_subscriptions_replace'])))),
         access='write', collects=True, destructive=True),
    Tool('research_batch_annual_request', '上海当年 4 月 30 日后的第三个交易日至 11 月底受理年度初筛，已有未失败批次时返回原编号和状态',
         AnnualBatch, Payload, lambda c, a: _annual_batch(c, a.year, submit=True), access='write', collects=True),
    Tool('research_batch_list', '按编号倒序列出初筛批次、状态、基准日与冻结名单',
         Arguments, BatchListPayload, _batch_list),
    Tool('research_batch', '按批次编号读取状态、名单与区间收益，compact=false 展开冻结候选、选择与行情记录',
         BatchRead, BatchPayload, _batch),
    Tool('research_batch_request', '在年度初筛受理窗口内手动建批，失败后可重开，同号重放返回原批次',
         BatchRequest, Payload, _request_batch, access='write', collects=True),
    Tool('research_batch_annual_status', '按年度查询机械初筛批次状态，可展开冻结的候选和机械组合名单',
         AnnualBatchStatus, AnnualBatchPayload, lambda c, a: _annual_batch(c, a.year, compact=a.compact)),
    Tool('account_research_coverage', '分开读取成交明确采用的报告与成交时可查的报告',
         Arguments, TradeRows, _research_coverage),
)
TOOLS = {tool.name: tool for tool in _TOOLS}
assert len(TOOLS) == len(_TOOLS), 'Duplicate tool names in registry'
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
