"""Typed monitoring results and owner-facing labels for the active policy."""
from collections import Counter
from collections.abc import Iterable
from datetime import date as CalendarDate, datetime, timedelta
from decimal import Decimal
import json
from typing import Annotated, ClassVar, Literal

from pydantic import Field, StrictBool, StrictInt, field_validator, model_validator

from a_share_research.account.reconciliation import Code, Money, Value
from a_share_research.core.market_data import SHANGHAI_TZ
from a_share_research.policy import domain, research_cards, risk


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

    @model_validator(mode='after')
    def action_context(self):
        if (self.action_code in ('repair_l3_contract', 'repair_l3_review_date')) != (self.condition_id is not None):
            raise ValueError('L3 条件修订必须指明条件编号')
        if (self.action_code in ('complete_p3_review', 'restore_industry_context')) != bool(self.reason):
            raise ValueError('P3 与行业资料复核必须指明原因')
        return self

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
        return '第一档目标价已到，复核第 4 步'


class AlertDueEscalation(_Signal):
    reason_code: Literal['alert_review_due'] = 'alert_review_due'
    alert_reason: str
    key_fields = ('alert_reason',)

    def render_zh(self) -> str:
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

    @model_validator(mode='after')
    def condition_evidence(self):
        if self.candidate == 'trade' and (self.reason_code != 'l3_candidate' or self.condition_id is None):
            raise ValueError('L3 交易候选必须对应已触发的条件')
        if self.contract is not None:
            if self.reason_code != 'l3_candidate' or self.condition_id is not None:
                raise ValueError('论点核实提示不能指定单条 L3 条件')
        elif self.condition_id is None:
            raise ValueError('L3 条件提示缺少条件编号')
        return self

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

    @model_validator(mode='after')
    def missing_input(self):
        if not (self.portfolio_value_missing or self.account_scope_missing):
            raise ValueError('须注明缺失组合总资产或账户范围')
        return self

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
    | AlertDueEscalation | L3Escalation | ThesisReviewEscalation | RiskBudgetEscalation
    | QuoteGapEscalation | DenominatorMissingEscalation | DataConflictEscalation,
    Field(discriminator='reason_code'),
]


class QuoteCoverage(Value):
    priced: Annotated[StrictInt, Field(ge=0)]
    active: Annotated[StrictInt, Field(ge=0)]
    complete: StrictBool

    @model_validator(mode='after')
    def counts(self):
        if self.priced > self.active or self.complete != (self.priced == self.active):
            raise ValueError('行情覆盖数与完整状态不一致')
        return self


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


    @model_validator(mode='after')
    def quote_timestamp(self):
        stamp = f'{self.quote_date}T{self.quote_time}' if self.quote_date and self.quote_time else None
        if self.as_of != stamp:
            raise ValueError('行情时点与日期、时间不符')
        if stamp:
            datetime.fromisoformat(stamp)
        return self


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
    def registered_policy(cls, values):
        parameters = risk.snapshot_parameters(values)
        risk.validate_parameters(parameters)
        return parameters


def trade_candidate(status, same_day, escalations):
    return status == 'complete' and same_day and any(e.candidate == 'trade' for e in escalations)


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

    @model_validator(mode='after')
    def consistent_assessment(self):
        stamp = datetime.fromisoformat(self.as_of)
        if stamp.utcoffset() is None:
            raise ValueError('监控快照须有时区')
        stamp = stamp.astimezone(SHANGHAI_TZ)
        priced = sum(row.quote.status in ('fresh', 'prior_close') for row in self.holdings)
        if (self.quote_coverage.priced, self.quote_coverage.active) != (priced, len(self.holdings)):
            raise ValueError('行情覆盖范围与持仓报价不一致')
        for row in self.holdings:
            quote = row.quote
            usable = quote.status in ('fresh', 'prior_close')
            if usable != (quote.price is not None) or usable and not (
                quote.price > 0 and quote.source and quote.as_of and quote.quote_date and quote.quote_time
            ):
                raise ValueError('有效行情必须具备现价、来源及时间')
        if self.account.account_scope and self.account.risk_policy.get('account_scope') not in (None, self.account.account_scope):
            raise ValueError('账户与风险政策作用域不一致')
        if risk.policy_window_status(self.account.risk_policy, stamp):
            raise ValueError('评估时点不在政策生效期间')
        self._verify_risk()
        self._verify_research(stamp.date())
        same_day = all(h.quote.status == 'fresh' and h.quote.quote_date == stamp.date().isoformat()
                       for h in self.holdings)
        trade = trade_candidate(self.data_status, same_day, self.escalations)
        if (self.action_status == 'trade_candidate') != trade or self.requires_user_confirmation != trade:
            raise ValueError('交易候选及确认要求与当日行情或信号不一致')
        if (self.review_status == 'cleared' or self.action_status == 'no_action' or self.stop_reason) and not (
            self.stop_reason == 'clean_fast_gate' and self.review_status == 'cleared' and self.action_status == 'no_action'
            and self.data_status == 'complete' and self.valuation_status == 'exact'
            and self.account.risk_budget_status == 'within_budget' and self.account.portfolio_value is not None
            and same_day and self.quote_coverage.complete and not self.escalations and not self.data_gaps
            and all(h.quote.status == 'fresh' and h.quote.price is not None and h.quote.price > 0
                    and h.shares is not None and h.shares > 0 and h.framework and h.framework_confident
                    and h.stop_loss_15 is not None and h.quote.price > h.stop_loss_15
                    and h.stop_loss_20 is not None and h.quote.price > h.stop_loss_20
                    and h.stop_risk is not None and h.l3.get('contract') == 'versioned'
                    and h.l3.get('conditions') and all(c.get('status') == 'not_triggered' and not c.get('review_due')
                                                       for c in h.l3['conditions']) for h in self.holdings)
        ):
            raise ValueError('完整通过监控须有齐备的行情、风险与复核依据')
        if self.review_status == 'blocked' and self.action_status == 'trade_candidate':
            raise ValueError('复核受阻不能形成交易候选')
        if self.data_status in ('stale', 'unavailable', 'conflicted') and self.review_status != 'blocked':
            raise ValueError('行情过期、缺失或冲突必须阻断复核')
        if self.data_status == 'complete' and self.data_gaps:
            raise ValueError('资料存在缺口不能标记完整')
        return self

    def _verify_risk(self):
        account = self.account
        portfolio = account.portfolio_value
        if (portfolio is not None) != (account.denominator_status == 'explicit') or (
            portfolio is not None and portfolio <= 0
        ):
            raise ValueError('分母状态与组合总资产不一致')
        if not account.denominator_requires_review and not (
            account.account_scope and account.portfolio_value_as_of and portfolio is not None
        ):
            raise ValueError('已核实分母须有账户范围、金额与估值时点')
        denominator = portfolio if (account.account_scope and
                                    account.risk_policy.get('source') != 'not_applied_account_scope_required') else None
        parts = account.denominator_components
        if portfolio is not None and (not parts or parts.keys() != {'account_value', 'off_account_strategy_cash'}
                                      or sum(parts.values(), Decimal(0)) != portfolio):
            raise ValueError('组合总资产与分母分项不一致')
        counts = Counter(row.code for row in self.holdings)
        evidence = []
        for row in self.holdings:
            fields = risk.calculate_position_risk(row.shares if counts[row.code] == 1 else None, row.quote.price,
                                                  row.stop_loss_20, denominator, row.reference_cost)
            if any(value != getattr(row, name) for name, value in fields.items()):
                raise ValueError('持仓估值或止损风险与持股、行情及止损线不一致')
            evidence.append(dict(code=row.code, **fields))
        values = [h.market_value for h in self.holdings if h.market_value is not None]
        valuation = ('exact' if len(values) == len(self.holdings) else
                     'priced_positions_lower_bound' if values else 'unavailable')
        stock = sum(values, Decimal(0)) if values else None
        weight = stock / denominator * 100 if stock is not None and denominator is not None else None
        if (self.valuation_status, account.stock_market_value, account.stock_weight_pct) != (valuation, stock, weight):
            raise ValueError('账户估值与已定价持仓不一致')
        if account.ledger_cash is not None and not account.benchmark_sleeve_shares and len(values) == len(self.holdings):
            if parts is not None and parts['account_value'] != account.ledger_cash + sum(values, Decimal(0)):
                raise ValueError('账本现金和持仓市值与账户估值不一致')
        budget = risk.assess(evidence, denominator, account.risk_policy, account_scope=account.account_scope,
                             denominator_source=account.portfolio_value_source or 'ledger')
        expected = {b['code']: b for b in budget.pop('breaches')}
        actual = [e for e in self.escalations if isinstance(e, RiskBudgetEscalation)]
        if len(actual) != len(expected) or {e.code for e in actual} != expected.keys():
            raise ValueError('风险超限提示与已定价持仓不一致')
        for signal in actual:
            breach = expected[signal.code]
            if signal.candidate != 'review' or any(
                getattr(signal, k) != breach[k] for k in ('amount', 'principal', 'unrealized_gain', 'ratio_pct',
                                                          'limit_pct', 'denominator', 'account_scope')
            ):
                raise ValueError('风险超限归因与止损预算不一致')
        if any(getattr(account, name) != value for name, value in budget.items()):
            raise ValueError('组合风险汇总与持仓止损风险不一致')

    def _verify_research(self, day):
        thesis = [e for e in self.escalations if isinstance(e, ThesisReviewEscalation)]
        if not self.research:
            if self.review_prompts or thesis:
                raise ValueError('研究提示缺少来源卡')
            return
        try:
            status = self.research['status']
            if status not in ('ok', 'not_configured', 'unavailable', 'skipped'):
                raise ValueError('未知研究资料状态')
            cards = [row['card'] for group in ('holdings', 'candidates')
                     for row in self.research[group] if row['card'] is not None]
            if cards and status != 'ok' or len({card['code'] for card in cards}) != len(cards):
                raise ValueError('研究卡范围或状态不一致')
            raw = dict(status=status, cards=cards, missing=[dict(code=c) for c in self.research['missing']])
            if status == 'unavailable':
                raw['reason'] = self.research['reason']
            computed, prompts, signals = research_cards.summarize(
                raw, [h.code for h in self.holdings], day, self.account.risk_policy.get('untradable_boards'))
        except (AttributeError, IndexError, KeyError, TypeError):
            raise ValueError('研究提示缺少可核实的研究卡证据') from None
        # JSON distinguishes booleans from numeric evidence (Python's True == 1).
        keys = ('holdings', 'candidates', 'opportunity_costs')
        actual = ([self.research.get(k) for k in keys], self.review_prompts)
        expected = ([computed[k] for k in keys], prompts)
        if (json.dumps(actual, sort_keys=True) != json.dumps(expected, sort_keys=True)
                or {e.code: e for e in thesis} != {
                    x['code']: ThesisReviewEscalation.model_validate(x) for x in signals
                } or len(thesis) != len(signals)):
            raise ValueError('研究提示、动作条件与来源卡不一致')


StopLevel = Literal['near', 'stop1', 'stop2']


class StopState(Value):
    date: CalendarDate | None = Field(default=None, exclude_if=lambda v: v is None)
    levels: dict[Code, StopLevel] = Field(default_factory=dict)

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
    return names | {code: name or code for code, name in holdings}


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


def monitor_attention(policy: MonitorSnapshot) -> dict:
    result = monitor_attention_groups(policy)
    for key in ('urgent', 'review'):
        result[key] = [(who, text) for who, text, _ in result[key]]
    return result


def monitor_attention_groups(policy: MonitorSnapshot) -> dict:
    """Keep the typed items behind each pending line for readers that need their identity."""
    names = monitor_names(policy.research, ((h.code, h.name) for h in policy.holdings))

    escalations = list(reminded_escalations(policy))
    urgent = sorted((e for e in escalations if e.reason_code in _URGENT), key=lambda e: _URGENT.index(e.reason_code))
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
    watch.extend(group_monitor_lines((e for e in escalations if e.reason_code == 'l3_watch'), names))
    unverified = [] if policy.data_gaps else list(dict.fromkeys(
        names.get(e.code, e.code) for e in escalations if e.reason_code == 'l3_candidate'))
    return dict(urgent=list(_monitor_line_groups(urgent, names)),
                review=list(_monitor_line_groups([*review, *policy.data_gaps], names)),
                watch=watch, unverified=unverified)
