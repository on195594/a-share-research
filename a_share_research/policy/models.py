"""Typed monitoring results and owner-facing labels for the active policy."""
from collections.abc import Iterable
from datetime import date as CalendarDate, datetime, timedelta
from decimal import Decimal
from typing import Annotated, ClassVar, Literal

from pydantic import Field, StrictBool, StrictInt, field_validator, model_validator

from a_share_research.account.reconciliation import Code, Money, Value
from a_share_research.policy import domain, risk


GapField = Literal[
    'shares', 'framework', 'stop_loss_15', 'stop_loss_20', 'quote', 'previous_close',
    'industry_change_pct', 'stop_risk', 'p3_liquidity_gate', 'tier', 'alert.review_due',
    'l3', 'industry_context', 'portfolio_value', 'account_scope', 'active_holding',
    'account_valuation', 'database',
]
TierGapAction = Literal['reconcile_tier', 'restore_reference_cost']
GapActionCode = Literal[
    'reconcile_holding', 'resolve_quote_conflict', 'refresh_quote', 'retrieve_quote',
    'retrieve_previous_close', 'supply_industry_comparison', 'restore_risk_inputs',
    'complete_p3_review', TierGapAction, 'repair_alert_due', 'supply_active_thesis',
    'complete_l3_contract', 'repair_l3_contract', 'repair_l3_review_date',
    'restore_industry_context', 'provide_portfolio_value', 'confirm_account_scope',
    'reconcile_active_holding', 'restore_account_valuation', 'restore_database',
]
_FIELD_LABEL = {
    'shares': '持仓股数', 'framework': '持仓分析框架', 'stop_loss_15': '第一档止损参考价',
    'stop_loss_20': '第二档止损参考价', 'quote': '个股行情', 'previous_close': '前收盘价',
    'industry_change_pct': '行业涨跌幅', 'stop_risk': '止损参考风险', 'p3_liquidity_gate': 'P3 流动性复核',
    'tier': '分档退出条件', 'alert.review_due': '预警复核日期', 'l3': 'L3 持仓论点条件',
    'industry_context': '行业对照资料', 'portfolio_value': '组合总资产', 'account_scope': '账户范围',
    'active_holding': '当前持仓周期', 'account_valuation': '账户估值', 'database': '状态数据库',
}
_ACTION_LABEL = {
    'supply_industry_comparison': '补充同一交易日的行业涨跌幅', 'resolve_quote_conflict': '核对行情来源之间的差异',
    'refresh_quote': '更新当前行情', 'retrieve_quote': '补充带时间戳的最新行情',
    'retrieve_previous_close': '补充有效的前收盘价', 'restore_risk_inputs': '核对计算止损参考风险所需的数据',
    'reconcile_tier': '核对各档状态和建仓时设置的退出路径', 'restore_reference_cost': '补充分档目标使用的参考成本',
    'repair_alert_due': '核对并更正预警复核日期', 'supply_active_thesis': '补充当前生效的持仓论点',
    'complete_l3_contract': '补全当前论点的 L3 条件', 'provide_portfolio_value': '补充组合总资产',
    'confirm_account_scope': '确认并补充账户范围', 'reconcile_active_holding': '核对当前持仓周期',
    'restore_account_valuation': '核对账户估值所需的数据', 'restore_database': '恢复监控所需的状态数据库',
}
_P3_REASONS = {
    'price_stop2_liquidity_defer': '系统性流动性休克延迟复核', 'quote_or_stop_line_missing': '缺少行情或第二档止损价',
    'review_quote_tradability_missing': '缺少复核行情可交易性信息', 'review_quote_untradeable': '复核时不可交易',
    'market_snapshot_incomplete': '市场流动性快照不完整', 'quote_tradability_missing': '缺少个股可交易性信息',
    'quote_untradeable': '个股当前不可交易',
    'defer_start_invalid': '未解除延迟预警缺少有效起始时间，需核实预警证据',
}
_CACHE_ERRORS = {'CACHE_STALE': '缓存已过期', 'CACHE_MISSING': '缓存缺失', 'unknown': '原因未知'}
_L3_CONTRACTS = {'versioned': '有条件尚待核实', 'legacy': '缺少当前生效的论点版本',
                 'invalid': '论点条件不完整', 'none': '没有持仓论点'}


class DataGap(Value):
    code: Code | None = None
    field: GapField
    action_code: GapActionCode = 'reconcile_holding'
    reason: str | None = None
    condition_id: StrictInt | None = None

    @property
    def dedup_key(self):
        key = (self.code, 'gap', self.field, self.action_code)
        return key + tuple(v for v in (self.reason, self.condition_id) if v is not None)

    def render_zh(self) -> str:
        label = _FIELD_LABEL[self.field]
        if self.action_code == 'reconcile_holding':
            hint = f'核对{label}'
        elif self.action_code == 'complete_p3_review':
            hint = f'完成 P3 流动性复核（{_P3_REASONS.get(self.reason, self.reason)}）'
        elif self.action_code == 'restore_industry_context':
            hint = f'补充同行业对照资料（{_CACHE_ERRORS.get(self.reason, self.reason)}）'
        elif self.condition_id is not None:
            part = '复核日期' if self.action_code == 'repair_l3_review_date' else '约定'
            hint = f'核对 L3 条件 #{self.condition_id} 的{part}'
        else:
            hint = _ACTION_LABEL[self.action_code]
        return f'{label} · {hint}'


class _Signal(Value):
    code: Code
    candidate: Literal['review'] = 'review'
    key_fields: ClassVar[tuple[str, ...]] = ()

    @property
    def dedup_key(self):
        return (self.code, self.reason_code, *(getattr(self, name) for name in self.key_fields))


class PriceStopEscalation(_Signal):
    candidate: Literal['review', 'trade'] = 'review'
    reason_code: Literal['price_stop_1', 'price_stop_2']
    price: Money
    stop_price: Money

    def render_zh(self) -> str:
        level = '第一档' if self.reason_code == 'price_stop_1' else '第二档'
        return f'现价{domain.stop_phrase(level, self.price, self.stop_price)}'


class DailyDropEscalation(_Signal):
    reason_code: Literal['daily_drop'] = 'daily_drop'
    change_pct: Money

    def render_zh(self) -> str:
        return f'当日涨跌 {self.change_pct:.2f}%，已到 -3% 提醒线'


class RelativeUnderperformanceEscalation(_Signal):
    reason_code: Literal['relative_underperformance'] = 'relative_underperformance'
    change_pct: Money

    def render_zh(self) -> str:
        return f'相对行业 {self.change_pct:.2f} 个百分点，已到 -2 个百分点提醒线'


class TierReviewEscalation(_Signal):
    reason_code: Literal['tier_review_due'] = 'tier_review_due'
    gap_action: TierGapAction | None = None

    @property
    def dedup_key(self):
        if self.gap_action:
            return (self.code, 'gap', 'tier', self.gap_action)
        return super().dedup_key

    def render_zh(self) -> str:
        if self.gap_action:
            return DataGap(code=self.code, field='tier', action_code=self.gap_action).render_zh()
        return '现价已达参考成本 1.25 倍，复查估值与仓位'


ValuationMetric = Literal['pe_ttm', 'pb', 'ps_ttm']
_VALUATION_NAMES = {'pe_ttm': 'PE TTM', 'pb': 'PB', 'ps_ttm': 'PS TTM'}


class ValuationExitEscalation(_Signal):
    reason_code: Literal['valuation_exit_review'] = 'valuation_exit_review'
    metric: ValuationMetric
    window_years: StrictInt
    percentile: Money
    sell_line: StrictInt
    market_date: str

    def render_zh(self) -> str:
        extra = '，另须核实收入增速 <15%' if self.metric == 'ps_ttm' else ''
        return (f'{_VALUATION_NAMES[self.metric]} 近 {self.window_years} 年分位 {self.percentile:.2f}%'
                f'（{self.market_date} 收盘），超过卖出线 {self.sell_line}%，复核估值卖出{extra}')


class AlertDueEscalation(_Signal):
    reason_code: Literal['alert_review_due'] = 'alert_review_due'
    alert_reason: str
    # What the owner reads; evaluations saved before it was kept only have the identifier.
    reason: str | None = None
    key_fields = ('alert_reason',)

    def render_zh(self) -> str:
        if self.reason and self.alert_reason != 'price_stop2_liquidity_defer':
            return f'预警已到复核日：{self.reason}'
        label = '第二档止损流动性延迟复核' if self.alert_reason == 'price_stop2_liquidity_defer' else self.alert_reason
        return f'预警「{label}」已到复核日'


class L3Escalation(_Signal):
    candidate: Literal['review', 'trade'] = 'review'
    reason_code: Literal['l3_review_due', 'l3_candidate', 'l3_watch']
    condition_id: StrictInt | None = None
    contract: Literal['versioned', 'legacy', 'invalid', 'none'] | None = None
    as_of: str | None = None
    next_review: str | None = None
    evidence_cadence: str | None = None
    key_fields = ('condition_id', 'contract')

    def render_zh(self) -> str:
        if self.contract:
            return f'L3 持仓论点待核实：{_L3_CONTRACTS[self.contract]}'
        if self.reason_code == 'l3_watch':
            return f'L3 条件 #{self.condition_id} 观察中（资料截至 {self.as_of}，下次复核 {self.next_review}），无新增风险'
        action = '已到复核日' if self.reason_code == 'l3_review_due' else '已触发'
        return f'L3 条件 #{self.condition_id} {action}'


class ThesisReviewEscalation(_Signal):
    reason_code: Literal['research_thesis_review'] = 'research_thesis_review'
    report_id: StrictInt
    events: str

    def render_zh(self) -> str:
        return f'报告 {self.report_id}：{self.events}；区间暂停解读，按日常监控与 L3 资料复核'


def _significant(value: Decimal) -> str:
    """Display six significant digits, preserving the policy's monetary precision."""
    rounded = Decimal(format(value, '.6g')).normalize()
    if rounded and not -4 <= rounded.adjusted() < 6:
        power = rounded.adjusted()
        return f'{rounded.scaleb(-power):f}e{power:+03d}'
    return format(rounded, 'f')


class RiskBudgetEscalation(_Signal):
    reason_code: Literal['risk_budget_exceeded'] = 'risk_budget_exceeded'
    code: Code | None = None
    amount: Money
    ratio_pct: Money
    limit_pct: Money
    principal: Money | None = None
    unrealized_gain: Money | None = None
    denominator: Money | None = None
    denominator_source: str | None = None
    account_scope: str | None = None

    def render_zh(self) -> str:
        scope = '单只' if self.code is not None else '组合'
        ratio = _significant(self.ratio_pct)
        if 'e' not in ratio:
            ratio = _significant(round(Decimal(ratio), 2))
        text = f'{scope}止损参考风险 {_significant(self.amount)} 元，占 {ratio}%，超过上限 {_significant(self.limit_pct)}%'
        if self.principal is not None and self.unrealized_gain is not None:
            text += f'（其中本金风险 {_significant(self.principal)} 元、浮盈风险 {_significant(self.unrealized_gain)} 元）'
        return text


class QuoteGapEscalation(_Signal):
    reason_code: Literal['quote_gap'] = 'quote_gap'
    status: Literal['stale', 'unavailable']

    def render_zh(self) -> str:
        return '行情已过期' if self.status == 'stale' else '缺少行情或时间戳'


class DenominatorMissingEscalation(_Signal):
    reason_code: Literal['denominator_missing'] = 'denominator_missing'
    code: None = None
    portfolio_value_missing: StrictBool = False
    account_scope_missing: StrictBool = False

    def render_zh(self) -> str:
        reasons = []
        if self.portfolio_value_missing:
            reasons.append('缺少组合总资产，无法计算仓位占比和风险预算')
        if self.account_scope_missing:
            reasons.append('账户范围未确认，未执行政策，仓位占比和风险预算不可用')
        return '；'.join(reasons)


class DataConflictEscalation(_Signal):
    reason_code: Literal['data_conflict'] = 'data_conflict'
    source: Literal['quote', 'active_holding']
    key_fields = ('source',)

    def render_zh(self) -> str:
        return '行情来源之间有冲突' if self.source == 'quote' else '同一代码有多条在仓记录'


Escalation = Annotated[
    PriceStopEscalation | DailyDropEscalation | RelativeUnderperformanceEscalation | TierReviewEscalation
    | ValuationExitEscalation | AlertDueEscalation | L3Escalation | ThesisReviewEscalation | RiskBudgetEscalation
    | QuoteGapEscalation | DenominatorMissingEscalation | DataConflictEscalation,
    Field(discriminator='reason_code'),
]


class QuoteCoverage(Value):
    priced: Annotated[StrictInt, Field(ge=0)]
    active: Annotated[StrictInt, Field(ge=0)]
    complete: StrictBool


class MonitorQuote(Value):
    status: Literal['fresh', 'prior_close', 'stale', 'unavailable', 'conflicted']
    price: Money | None = None
    quote_date: str | None = None
    quote_time: str | None = None
    as_of: str | None = None
    source: str | None = None
    previous_close: Money | None = None
    daily_change_pct: Money | None = None
    industry_change_pct: Money | None = None
    industry_source: str | None = None
    industry_as_of: str | None = None
    relative_change_pct: Money | None = None


class ValuationPercentile(Value):
    """Percentile of the latest ratio in its own history. Above the sell line it raises a review; unavailable is silent."""
    status: Literal['ready', 'unavailable']
    metric: ValuationMetric
    window_years: StrictInt
    current: Money | None = None
    percentile: Money | None = None
    samples: StrictInt | None = None
    first_sample_date: str | None = None
    market_date: str | None = None
    reason: str | None = None


class MonitorHoldingRow(Value):
    cycle_id: str
    code: Code
    name: str | None = None
    shares: StrictInt | None
    cost_price: Money | None = None
    reference_cost: Money | None = None
    framework: str | None = None
    framework_confident: StrictBool = False
    valuation_framework: str | None = None
    stop_loss_15: Money | None = None
    stop_loss_20: Money | None = None
    quote: MonitorQuote
    market_value: Money | None = None
    portfolio_weight_pct: Money | None = None
    stop_risk: Money | None = None
    stop_risk_pct: Money | None = None
    stop_risk_unrealized_gain: Money | None = None
    p3_gate: dict
    alerts: list[dict] = Field(default_factory=list)
    l3: dict
    tier: dict
    valuation_percentile: ValuationPercentile | None = None


class Concentration(Value):
    kind: Literal['industry'] = 'industry'
    industry: str
    codes: list[Code]
    stock_value_pct: Money | None
    stop_risk_pct: Money | None
    stop_risk_limit_pct: Money | None


class MonitorAccountSummary(Value):
    portfolio_value: Money | None
    stock_market_value: Money | None = None
    stock_weight_pct: Money | None = None
    total_stop_risk: Money | None = None
    total_stop_risk_pct: Money | None = None
    known_stop_risk_lower_bound: Money | None = None
    risk_budget_status: Literal['over_budget', 'within_budget'] | None
    risk_policy: dict
    concentration: list[Concentration] = Field(default_factory=list)
    account_scope: str | None = None
    portfolio_value_source: str | None = None
    portfolio_value_as_of: str | None = None
    portfolio_value_recorded_at: str | None = None
    ledger_cash: Money | None = None
    benchmark_sleeve_shares: StrictInt = 0
    denominator_status: Literal['explicit', 'missing'] | None = None
    denominator_scope_status: Literal['provided', 'unknown'] | None = None
    denominator_freshness_status: Literal['as_of_provided', 'unknown'] | None = None
    denominator_requires_review: StrictBool = False
    denominator_components: dict[str, Money] | None = None

    @field_validator('risk_policy')
    @classmethod
    def exact_policy(cls, values):
        return risk.snapshot_parameters(values)


def trade_candidate(status, same_day, escalations):
    return status == 'complete' and same_day and any(e.candidate == 'trade' for e in escalations)


class DividendItem(Value):
    record_date: CalendarDate
    ex_date: CalendarDate | None = None
    pay_date: CalendarDate | None = None
    cash_div: Money
    split_ratio: Money
    shares: StrictInt
    cash: Money
    partially_recorded: StrictBool


class DividendFinding(Value):
    cycle_id: str
    code: Code
    name: str | None
    current_shares: StrictInt
    item: DividendItem


class DividendFailure(Value):
    cycle_id: str
    code: Code
    name: str | None
    error_code: str | None = None
    error_type: str | None = None


class DividendCheckResult(Value):
    checked: Annotated[StrictInt, Field(ge=0)]
    findings: list[DividendFinding] = Field(default_factory=list)
    failures: list[DividendFailure] = Field(default_factory=list)
    checked_through: dict[str, CalendarDate] = Field(default_factory=dict)

    @model_validator(mode='after')
    def watermarks(self):
        unresolved = {r.cycle_id for r in [*self.findings, *self.failures]}
        if unresolved.intersection(self.checked_through):
            raise ValueError('存在未核实分红的周期不能推进核对日')
        return self


class MonitorSnapshot(Value):
    as_of: str
    schema_version: Literal[2] = 2
    runtime_version: str | None = None
    data_status: Literal['complete', 'partial', 'stale', 'unavailable', 'conflicted']
    valuation_status: Literal['exact', 'priced_positions_lower_bound', 'unavailable']
    review_status: Literal['cleared', 'review_required', 'blocked']
    action_status: Literal['no_action', 'review_candidate', 'trade_candidate']
    account: MonitorAccountSummary
    quote_coverage: QuoteCoverage
    industry_context: dict = Field(default_factory=dict)
    holdings: list[MonitorHoldingRow]
    escalations: list[Escalation] = Field(default_factory=list)
    data_gaps: list[DataGap] = Field(default_factory=list)
    stop_reason: Literal['clean_fast_gate'] | None = None
    requires_user_confirmation: StrictBool
    research: dict = Field(default_factory=dict)
    review_prompts: list[dict] = Field(default_factory=list)
    manifest: dict = Field(default_factory=dict)
    # Absent before 2026-12-28, when only the daily brief checked payouts.
    dividends: DividendCheckResult | None = Field(default=None, exclude_if=lambda v: v is None)

    @field_validator('as_of')
    @classmethod
    def zoned(cls, value):
        if datetime.fromisoformat(value).utcoffset() is None:
            raise ValueError('监控快照须有时区')
        return value


StopLevel = Literal['near', 'stop1', 'stop2']


class StopState(Value):
    """``levels`` is the worst level alerted on ``date``; ``last`` is what each holding read when last checked."""
    date: CalendarDate | None = Field(default=None, exclude_if=lambda v: v is None)
    levels: dict[Code, StopLevel] = Field(default_factory=dict)
    # States saved before 2026-12-28 lack it, so their alerted levels stand in for the last reading.
    last: dict[Code, StopLevel] | None = Field(default=None, exclude_if=lambda v: v is None)

    @field_validator('date', mode='before')
    @classmethod
    def calendar_day(cls, value):
        if type(value) is CalendarDate:
            return value
        if isinstance(value, str) and len(value) == 10 and CalendarDate.fromisoformat(value).isoformat() == value:
            return value
        raise ValueError('止损预警状态日期须为 YYYY-MM-DD')


class StopAlert(Value):
    code: Code
    level: StopLevel


class StopAlertResult(Value):
    status: Literal['outside_session', 'no_holdings', 'unavailable', 'no_alerts', 'alerts']
    text: str = ''
    state: StopState
    alerts: list[StopAlert] = Field(default_factory=list)


class HoldingsCheckResult(Value):
    status: Literal['ready', 'no_holdings']
    text: str = ''
    checks: list[dict] = Field(default_factory=list)


_RECEIPT_STATUS = {'posted': '已入账', 'conflict': '对账冲突', 'missing_material': '缺少材料', 'service_failure': '入账服务失败'}
_ACTION_STATUS = {'no_action': '暂无动作', 'review_candidate': '待复核', 'trade_candidate': '有待确认的交易候选'}
_DATA_STATUS = {'complete': '资料完整', 'partial': '资料不完整', 'stale': '资料过期', 'unavailable': '资料不可用',
                'conflicted': '资料有冲突'}
_REVIEW_STATUS = {'cleared': '复核已通过', 'review_required': '需要复核', 'blocked': '复核受阻'}
_URGENT = ('price_stop_2', 'price_stop_1', 'risk_budget_exceeded', 'daily_drop')

# Gaps the engine always raises together with an alert that already names them.
_SPOKEN_BY = {'quote_gap': ('quote', 'previous_close', 'stop_risk'), 'data_conflict': ('quote', 'active_holding', 'stop_risk'),
              'denominator_missing': ('portfolio_value', 'account_scope'), 'tier_review_due': ('tier',)}


L3_NOTICE_DAYS = 7


def l3_notice_horizon(today: str) -> str:
    return (CalendarDate.fromisoformat(today[:10]) + timedelta(days=L3_NOTICE_DAYS)).isoformat()


def l3_quiet(status: str, next_review: str | None, horizon: str) -> bool:
    """A watched or unverified L3 condition stays out of reminders until its review date nears."""
    return status in ('watch', 'pending') and next_review is not None and next_review > horizon


def _l3_unverified_quiet(escalation, holding: dict | None, horizon: str) -> bool:
    # Only a versioned contract whose valid conditions all wait for a later review is quiet.
    conditions = holding['l3']['conditions'] if holding else []
    return (escalation.condition_id is None and escalation.contract == 'versioned' and bool(conditions)
            and all(c['valid_for_action'] and c['status'] != 'triggered' for c in conditions)
            and all(l3_quiet(c['status'], c['next_review'], horizon)
                    for c in conditions if c['status'] == 'pending'))


def reminded_escalations(policy: MonitorSnapshot) -> Iterable[Escalation]:
    for e in policy.escalations:
        if e.reason_code == 'l3_watch' and l3_quiet('watch', e.next_review, l3_notice_horizon(policy.as_of)):
            continue
        if e.reason_code == 'l3_candidate':
            holding = next((h.model_dump(mode='json') for h in policy.holdings if h.code == e.code), None)
            if _l3_unverified_quiet(e, holding, l3_notice_horizon(policy.as_of)):
                continue
        yield e


def receipt_status(status: str) -> str:
    return _RECEIPT_STATUS.get(status, status)


def monitor_status(policy: MonitorSnapshot) -> str:
    parts = [_ACTION_STATUS[policy.action_status], _DATA_STATUS[policy.data_status]]
    if (policy.review_status, policy.action_status) != ('review_required', 'review_candidate'):
        parts.append(_REVIEW_STATUS[policy.review_status])
    return ' · '.join(parts)


def monitor_names(research: dict, holdings: Iterable[tuple[str, str | None]]) -> dict[str, str]:
    names = {r['code']: r['card'].get('name') or r['code'] for group in ('candidates', 'holdings')
             for r in research.get(group) or [] if r.get('card')}
    return names | {code: name or names.get(code) or code for code, name in holdings}


def thesis_alert_codes(escalations: Iterable[Escalation]) -> set[str]:
    """Holdings already flagged for having no current thesis."""
    return {e.code for e in escalations if e.reason_code == 'l3_candidate' and e.contract in ('legacy', 'none')}


def _asks_for_thesis(gap: DataGap) -> bool:
    return gap.field == 'l3' and gap.action_code == 'supply_active_thesis'


def thesis_listed_codes(policy: MonitorSnapshot) -> set[str]:
    """Holdings whose missing thesis already has a line among the pending items."""
    return thesis_alert_codes(reminded_escalations(policy)) | {g.code for g in policy.data_gaps if _asks_for_thesis(g)}


def drop_echoed_gaps(escalations: Iterable[Escalation], gaps: Iterable[DataGap]) -> list[DataGap]:
    """One thing to fix gets one line: an alert speaks for the gaps behind it, and a missing input for its result."""
    escalations, gaps = list(escalations), list(gaps)
    theses = thesis_alert_codes(escalations)
    spoken = {(e.code, field) for e in escalations for field in _SPOKEN_BY.get(e.reason_code, ())}
    spoken |= {(g.code, 'stop_risk') for g in gaps if g.field == 'stop_loss_20'}
    return [g for g in gaps if (g.code, g.field) not in spoken and not (g.code in theses and _asks_for_thesis(g))]


def group_monitor_lines(items: Iterable[Escalation | DataGap], names: dict[str, str],
                       own_code: str | None = None) -> list[tuple[str, str]]:
    return [(who, text) for who, text, _ in _monitor_line_groups(items, names, own_code)]


def _monitor_line_groups(items: Iterable[Escalation | DataGap], names: dict[str, str], own_code: str | None = None):
    seen = set()
    groups: dict[str, list[Escalation | DataGap]] = {}
    for item in items:
        key = item.dedup_key
        if key in seen:
            continue
        seen.add(key)
        groups.setdefault(item.render_zh(), []).append(item)
    for text, group in groups.items():
        codes = list(dict.fromkeys(item.code for item in group if item.code))
        who = '' if own_code and codes == [own_code] else '、'.join(names.get(c, c) for c in codes)
        yield who, text, group


def dividend_lines(policy: MonitorSnapshot) -> list[tuple[str, str]]:
    """Payouts the ledger may have missed, and holdings whose payouts could not be checked."""
    found = policy.dividends
    if found is None:
        return []
    return ([(r.code, f'疑似漏记分红：登记日 {r.item.record_date}，应收 {r.item.cash:.2f} 元，请核对券商流水') for r in found.findings]
            + [(r.code, '分红未核对：数据获取失败') for r in found.failures])


def monitor_attention(policy: MonitorSnapshot) -> dict:
    result = monitor_attention_groups(policy)
    for key in ('urgent', 'review'):
        result[key] = [(who, text) for who, text, _ in result[key]]
    return result


def stops_under_review(policy: MonitorSnapshot) -> dict[str, dict]:
    """First-tier stops the owner chose to hold through, by code, each with its alert until the review falls due.

    Presentation only: the stop itself stays in the evaluation for risk, research and the capital decision.
    """
    stopped = {e.code for e in policy.escalations if e.reason_code == 'price_stop_1'}
    return {h.code: alert for h in policy.holdings if h.code in stopped for alert in h.alerts
            if alert['reason_code'] == 'price_stop_1' and alert['review_due'] and not alert['review_due_now']}


def monitor_attention_groups(policy: MonitorSnapshot) -> dict:
    """Keep the typed items behind each pending line for readers that need their identity."""
    names = monitor_names(policy.research, ((h.code, h.name) for h in policy.holdings))

    held = stops_under_review(policy)
    escalations = list(reminded_escalations(policy))
    urgent = sorted((e for e in escalations if e.reason_code in _URGENT
                     and not (e.reason_code == 'price_stop_1' and e.code in held)), key=lambda e: _URGENT.index(e.reason_code))
    review = [e for e in escalations if e.reason_code not in (*_URGENT, 'l3_watch')]
    watch = []
    for item in policy.account.concentration:
        parts = []
        if item.stock_value_pct is not None:
            parts.append(f'占股票市值 {item.stock_value_pct:.0f}%')
        if item.stop_risk_pct is not None and item.stop_risk_limit_pct is not None:
            parts.append(f'止损风险 {item.stop_risk_pct:.1f}% / 提示线 {_significant(item.stop_risk_limit_pct)}%')
        label = f'行业集中 {item.industry}'
        watch.append(('、'.join(names.get(c, c) for c in item.codes), f"{label}：{'，'.join(parts)}" if parts else label))
    watch.extend((names.get(code, code), f"已破第一档止损，{alert['review_due'][:10]} 复核：{alert['reason']}")
                 for code, alert in held.items())
    watch.extend(group_monitor_lines((e for e in escalations if e.reason_code == 'l3_watch'), names))
    unverified = [] if policy.data_gaps else list(dict.fromkeys(
        names.get(e.code, e.code) for e in escalations if e.reason_code == 'l3_candidate'))
    return dict(urgent=list(_monitor_line_groups(urgent, names)),
                review=list(_monitor_line_groups([*review, *drop_echoed_gaps(escalations, policy.data_gaps)], names)),
                watch=watch, unverified=unverified)
