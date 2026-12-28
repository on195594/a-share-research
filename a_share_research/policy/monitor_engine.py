"""Policy decisions over captured economic cycles, quotes and evidence at an explicit instant."""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
import logging
from typing import Annotated, Literal

from pydantic import BeforeValidator, Field, StrictInt, model_validator

from a_share_research.account.cycle_models import CycleAnalysisState
from a_share_research.account.positions import Cycle, Text
from a_share_research.account.reconciliation import Event, Money, Value, money
from a_share_research.core.market_data import CACHE_STALE, MarketDataResult, SHANGHAI
from a_share_research.policy import models, research_cards, risk
from a_share_research.policy.domain import (
    BENCHMARK, PriceQuote, evaluate_holding_status, is_a_share_trading_hours, stop_phrase, stop_price,
)
from a_share_research.policy.framework_catalog import VALUATION_PERCENTILES, valuation_framework


class CycleEvent(Value):
    """An active journal event joined by business_id to its economic replay step."""
    business_id: Text
    event: Event
    before_shares: Annotated[StrictInt, Field(ge=0)]
    before_cost: Annotated[Money, Field(gt=0)]

    @property
    def after_shares(self) -> int:
        return self.before_shares + (-self.event.shares if self.event.kind == 'sell' else self.event.shares)


class CycleFacts(Value):
    cycle: Cycle
    analysis: CycleAnalysisState = Field(default_factory=CycleAnalysisState)
    events: list[CycleEvent] = Field(default_factory=list)
    # Explicit per-share ex-dividend amounts, keyed by business_id (never inferred from tax-net cash).
    position_distributions: dict[Text, Annotated[Money, Field(ge=0)]] = Field(default_factory=dict)

    @model_validator(mode='after')
    def consistent_steps(self):
        keys = set()
        prior = None
        for step in self.events:
            event = step.event
            if step.business_id in keys or event.code != self.cycle.code:
                raise ValueError('周期事件重复或公司不一致')
            if (event.occurred_at.date() < self.cycle.buy_date or
                    prior and (step.before_shares != prior.after_shares or event.occurred_at < prior.event.occurred_at)):
                raise ValueError('经济步骤的时间或股数不连续')
            if step.after_shares < 0 or event.kind == 'adjustment' and step.after_shares == 0:
                raise ValueError('经济步骤的期末股数无效')
            if step.business_id in self.position_distributions and event.kind not in ('dividend', 'adjustment'):
                raise ValueError('每股除权现金只能关联分红或送转')
            keys.add(step.business_id)
            prior = step
        if self.position_distributions.keys() - keys or prior and prior.after_shares != self.cycle.shares:
            raise ValueError('除权元数据或期末股数与经济步骤不一致')
        return self


class CycleRiskBasis(Value):
    reference_cost: Money | None = None
    stop_loss_15: Money | None = None
    stop_loss_20: Money | None = None
    initial_shares: int | None = None
    main_entry_basis: Money | None = None
    additions_since_main: Money = Decimal(0)


def cycle_risk_basis(facts: CycleFacts) -> CycleRiskBasis:
    """Keep the full reference cost for risk attribution. Round only recalculated stop lines."""
    with localcontext(prec=28, rounding=ROUND_HALF_EVEN):
        return _cycle_risk_basis(facts)


def _cycle_risk_basis(facts: CycleFacts) -> CycleRiskBasis:
    cycle, baseline = facts.cycle, facts.analysis.policy_baseline
    benchmark = cycle.code == BENCHMARK
    reference = baseline.seed_reference_cost if baseline else None
    opens_here = bool(facts.events) and facts.events[0].before_shares == 0 and facts.events[0].event.kind == 'buy'
    if benchmark:
        if not opens_here and reference is None:
            return CycleRiskBasis(stop_loss_15=Decimal(0), stop_loss_20=Decimal(0))
    elif baseline is None or (
        not opens_here and (baseline.seed_stop_loss is None or baseline.seed_initial_shares is None)
    ):
        return CycleRiskBasis()
    basis = baseline.seed_main_entry_basis if baseline else None
    additions = baseline.seed_additions_since_main if baseline else Decimal(0)
    initial = baseline.seed_initial_shares if baseline else None
    changed = False
    for step in facts.events:
        event, before, after = step.event, step.before_shares, step.after_shares
        if event.kind == 'buy':
            reference = event.price if before == 0 else (reference * before + event.price * event.shares) / after
            if not benchmark:
                added = event.price * event.shares + event.fees + event.tax
                if before == 0:
                    initial, basis, additions = event.shares, added, Decimal(0)
                else:
                    additions += added
                    if additions > basis * baseline.main_entry_ratio:
                        basis, additions = step.before_cost * before + added, Decimal(0)
            changed = True
        if step.business_id in facts.position_distributions:
            if before <= 0:
                raise ValueError('每股现金除权缺少在仓基准')
            reference -= facts.position_distributions[step.business_id]
            changed = True
        if event.kind == 'adjustment':
            if not before:
                raise ValueError('送转缺少期初参考成本或股数')
            multiplier = Decimal(after) / before
            reference /= multiplier
            if initial is not None:
                initial = int((initial * multiplier).to_integral_value())
            changed = True
        if reference <= 0:
            raise ValueError('政策参考成本必须为正')
    if benchmark:
        return CycleRiskBasis(reference_cost=reference, stop_loss_15=Decimal(0), stop_loss_20=Decimal(0))
    if changed:
        first, second = (stop_price(reference, pct) for pct in baseline.stop_loss_pct)
    else:
        first, second = baseline.seed_stop_loss
    return CycleRiskBasis(reference_cost=reference, stop_loss_15=first, stop_loss_20=second,
                          initial_shares=initial, main_entry_basis=basis, additions_since_main=additions)


def _shanghai(moment: datetime) -> datetime:
    if moment.utcoffset() is None:
        raise ValueError('评估时点须含时区')
    return moment.astimezone(SHANGHAI)


def _stock_cycles(cycles: Sequence[CycleFacts]) -> list[CycleFacts]:
    return sorted((f for f in cycles if f.cycle.exit_date is None and f.cycle.code != BENCHMARK),
                  key=lambda f: (f.cycle.code, f.cycle.cycle_id))


def _stop_breached(price, line) -> bool:
    """Shared stop rule for every entry: touching the line breaches it, a missing or zero line never does."""
    return price is not None and bool(line) and price <= line


def price_stop_escalation(code, price, stop_loss_15, stop_loss_20) -> models.PriceStopEscalation | None:
    if _stop_breached(price, stop_loss_20):
        return models.PriceStopEscalation(reason_code='price_stop_2', code=code, price=price,
                                          stop_price=stop_loss_20, candidate='trade')
    if _stop_breached(price, stop_loss_15):
        return models.PriceStopEscalation(reason_code='price_stop_1', code=code, price=price, stop_price=stop_loss_15)
    return None


def _defer(facts: CycleFacts):
    """Evidence of the outstanding defer, {} when unreadable, or None only when there is no such alert."""
    for alert in facts.analysis.alerts:
        if alert.reason_code == 'price_stop2_liquidity_defer' and alert.status != 'resolved':
            try:
                return risk.loads_json(alert.evidence) if alert.evidence is not None else {}
            except ValueError:
                logging.getLogger(__name__).warning('持仓 %s 预警 %s 的延迟复核证据不是有效 JSON 对象',
                                                    facts.cycle.code, alert.id)
                return {}
    return None


def _l3(facts: CycleFacts, today, gaps, escalations):
    state, code = facts.analysis, facts.cycle.code
    theses = [t for t in state.theses if t.status == 'active']
    thesis = theses[0] if len(theses) == 1 else None
    active = [c for c in state.l3_conditions if c.is_active]
    contract = 'versioned'
    if not theses:
        contract = 'legacy'
        gaps.append(models.DataGap(code=code, field='l3', action_code='supply_active_thesis'))
    elif (thesis is None or not active or
            state.active_thesis_version is not None and thesis.version != state.active_thesis_version):
        contract = 'invalid'
        gaps.append(models.DataGap(code=code, field='l3', action_code='complete_l3_contract'))
    check_conditions = contract == 'versioned'
    rows = []
    unresolved = not check_conditions
    for c in active:
        valid = bool(check_conditions and c.thesis_version_id == thesis.id
                     and c.condition_scope != 'legacy_unclassified' and c.action_level != 'legacy_unclassified'
                     and (c.condition_scope != 'non_core' or c.action_level == 'review')
                     and c.materiality_basis and c.temporary_exit_rule and c.as_of and c.evidence)
        if check_conditions and not valid:
            contract = 'invalid'
            gaps.append(models.DataGap(code=code, field='l3', action_code='repair_l3_contract', condition_id=c.id))
        due = bool(check_conditions and c.next_review_date and c.next_review_date <= today)
        unresolved |= not valid or c.status == 'pending'
        subject = dict(code=code, condition_id=c.id)
        dates = dict(as_of=c.as_of.isoformat() if c.as_of else None,
                     next_review=c.next_review_date.isoformat() if c.next_review_date else None)
        if due:
            escalations.append(models.L3Escalation(**subject, reason_code='l3_review_due', evidence_cadence=c.evidence_cadence))
        if c.status == 'watch':
            escalations.append(models.L3Escalation(**subject, **dates, reason_code='l3_watch', evidence_cadence=c.evidence_cadence))
        if c.status == 'triggered':
            candidate = 'trade' if valid and c.action_level in ('reduce', 'exit') else 'review'
            escalations.append(models.L3Escalation(**subject, reason_code='l3_candidate', candidate=candidate))
        fields = c.model_dump(include={'id', 'thesis_version_id', 'status', 'evidence', 'temporary_exit_rule',
                                       'materiality_basis', 'evidence_cadence'})
        rows.append(dict(**fields, **dates, updated_at=c.updated_at.isoformat(),
                         condition=c.condition_text, scope=c.condition_scope, action=c.action_level,
                         valid_for_action=valid, review_due=due))
    if unresolved:
        escalations.append(models.L3Escalation(code=code, reason_code='l3_candidate', contract=contract))
    current = thesis.model_dump(mode='json', include={'id', 'version', 'l1', 'l2', 'created_at'}) if thesis else None
    return dict(contract=contract, conditions=rows, thesis=current), unresolved


def _quote_view(quote, code, session, today, gaps, escalations):
    valid = risk.valid_quote(quote, session) and (session == today or quote.quote_time >= '15:00:00')
    if quote and quote.conflicted:
        status = 'conflicted'
        escalations.append(models.DataConflictEscalation(code=code, source='quote'))
        gaps.append(models.DataGap(code=code, field='quote', action_code='resolve_quote_conflict'))
    elif not valid:
        stale = quote and quote.quote_date and quote.quote_date != session
        status = 'stale' if stale else 'unavailable'
        escalations.append(models.QuoteGapEscalation(code=code, status=status))
        action = 'refresh_quote' if stale else 'retrieve_quote'
        gaps.append(models.DataGap(code=code, field='quote', action_code=action))
    else:
        status = 'fresh' if session == today else 'prior_close'
    price = quote.price if valid else None
    previous = quote.previous_close if quote else None
    if not risk.positive_number(previous):
        previous = None
        gaps.append(models.DataGap(code=code, field='previous_close', action_code='retrieve_previous_close'))
    previous = previous if valid else None
    change = (price - previous) / previous * 100 if previous else None
    industry = quote.industry_change_pct if valid else None
    if valid and industry is None:
        gaps.append(models.DataGap(code=code, field='industry_change_pct', action_code='supply_industry_comparison'))
    relative = change - industry if change is not None and industry is not None else None
    return dict(status=status, price=price, previous_close=previous, daily_change_pct=change,
                industry_change_pct=industry, relative_change_pct=relative,
                as_of=quote.quote_as_of if quote else None, **{
                    k: getattr(quote, k) if quote else None
                    for k in ('quote_date', 'quote_time', 'source', 'industry_source', 'industry_as_of')})


def holding_valuation_framework(facts: CycleFacts, industry: str | None) -> str | None:
    baseline = facts.analysis.policy_baseline
    return valuation_framework(baseline.framework if baseline else None, industry)


def _monitor_row(facts, quote, session, now, denominator, duplicate, industry, gaps, escalations):
    cycle, state = facts.cycle, facts.analysis
    code, baseline = cycle.code, state.policy_baseline
    basis = cycle_risk_basis(facts)
    gaps.extend(models.DataGap(code=code, field=field, action_code='reconcile_holding') for field, ok in (
        ('framework', baseline and baseline.framework_confident),
        ('shares', risk.valid_shares(cycle.shares)),
        ('stop_loss_15', risk.positive_number(basis.stop_loss_15)),
        ('stop_loss_20', risk.positive_number(basis.stop_loss_20))) if not ok)
    q = _quote_view(quote, code, session, now.date().isoformat(), gaps, escalations)
    price = q['price']
    values = risk.calculate_position_risk(None if duplicate else cycle.shares, price, basis.stop_loss_20,
                                          denominator, basis.reference_cost)
    if values['stop_risk'] is None:
        gaps.append(models.DataGap(code=code, field='stop_risk', action_code='restore_risk_inputs'))
    # Persisted snapshots keep this shape without action_eligible. Unlike the holdings check, an outstanding
    # defer above the current line stays a review item (alerts below) and passes no market breadth to P3.
    p3 = dict(status='not_applicable', reason_code='stop_loss_20_not_triggered')
    stop = price_stop_escalation(code, price, basis.stop_loss_15, basis.stop_loss_20)
    if stop:
        escalations.append(stop)
    if stop and stop.reason_code == 'price_stop_2':
        p3 = risk.liquidity_shock_gate(dict(stop_loss_triggered=True, stop_loss_20=basis.stop_loss_20,
                                            quote=quote, existing_defer=_defer(facts), now=now))
        if not p3['action_eligible']:
            gaps.append(models.DataGap(code=code, field='p3_liquidity_gate', action_code='complete_p3_review',
                                       reason=p3['reason_code']))
    if q['daily_change_pct'] is not None and q['daily_change_pct'] <= -3:
        escalations.append(models.DailyDropEscalation(code=code, change_pct=q['daily_change_pct']))
    if q['relative_change_pct'] is not None and q['relative_change_pct'] <= -2:
        escalations.append(models.RelativeUnderperformanceEscalation(code=code, change_pct=q['relative_change_pct']))
    tier = state.tier
    framework = baseline.framework if baseline else None
    valuation_label = holding_valuation_framework(facts, industry)
    gap_action = None
    if tier.exit_path is not None or tier.exemption_framework is not None or tier.tier1_status == 'exempted':
        gap_action = 'reconcile_tier'
    elif valuation_label in ('A通用', 'E消费', 'F科技') and tier.tier1_status == 'pending':
        if not basis.reference_cost:
            gap_action = 'restore_reference_cost'
        elif price is not None and price >= basis.reference_cost * Decimal('1.25'):
            escalations.append(models.TierReviewEscalation(code=code))
    if gap_action:
        gaps.append(models.DataGap(code=code, field='tier', action_code=gap_action))
        escalations.append(models.TierReviewEscalation(code=code, gap_action=gap_action))
    alerts = []
    for alert in state.alerts:
        if alert.status == 'resolved':
            continue
        due = bool(alert.review_due and date.fromisoformat(alert.review_due[:10]) <= now.date())
        if due:
            escalations.append(models.AlertDueEscalation(code=code, alert_reason=alert.reason_code, reason=alert.reason))
        alerts.append(dict(**alert.model_dump(mode='json', include={
            'level', 'category', 'reason_code', 'status', 'reason', 'review_due', 'evidence', 'opened_at', 'updated_at'}),
                           review_due_now=due))
    l3, pending = _l3(facts, now.date(), gaps, escalations)
    return dict(cycle_id=cycle.cycle_id, code=code, name=cycle.name, shares=cycle.shares, cost_price=cycle.cost_price,
                reference_cost=basis.reference_cost, stop_loss_15=basis.stop_loss_15, stop_loss_20=basis.stop_loss_20,
                framework=framework, framework_confident=bool(baseline and baseline.framework_confident),
                valuation_framework=valuation_label, quote=q, **values, p3_gate=p3, alerts=alerts, l3=l3,
                tier=tier.model_dump(mode='json', exclude={'holding_id'})), pending


def _denominator(cycles, quotes, cash, now, session, parameters, account_scope):
    value = money(cash) if cash is not None else None
    off_account = money(parameters.get('off_account_strategy_cash', 0))
    stamps = []
    for facts in cycles:
        cycle, quote = facts.cycle, quotes.get(facts.cycle.code)
        if cycle.exit_date is not None:
            continue
        intraday = session == now.date().isoformat() and now.hour < 15
        previous_suspended_close = (quote is not None and quote.suspended is True and quote.quote_date
                                    and quote.quote_date < session and quote.quote_time == '15:00:00'
                                    and risk.valid_quote(quote, quote.quote_date))
        if not previous_suspended_close and (
            not risk.valid_quote(quote, session) or not intraday and quote.quote_time < '15:00:00'
        ):
            value = None
            break
        if value is not None:
            value += cycle.shares * quote.price
        stamps.append(datetime.fromisoformat(quote.quote_as_of).replace(tzinfo=SHANGHAI))
    total = value + off_account if value is not None else None
    return risk.RiskParameters(total if total and total > 0 else None, parameters, account_scope=account_scope,
                               portfolio_value_as_of=max(stamps, default=now).isoformat() if value is not None else None,
                               off_account_strategy_cash=off_account)


def _concentration(rows, industries, denominator, limit):
    groups = {}
    for row in rows:
        if industry := industries.get(row['code']):
            groups.setdefault(industry, []).append(row)

    def percent(members, field, total):
        values = [r[field] for r in members]
        return sum(values) / total * 100 if total and None not in values else None

    stock_total = sum(r['market_value'] for r in rows) if all(r['market_value'] is not None for r in rows) else None
    risk_limit = money(limit) / 2 if limit is not None and denominator is not None else None
    warnings = []
    for industry, members in sorted(groups.items()):
        if len(members) < 2:
            continue
        weight = percent(members, 'market_value', stock_total)
        exposure = percent(members, 'stop_risk', denominator) if risk_limit is not None else None
        if weight is not None and weight >= 45 or exposure is not None and exposure > risk_limit:
            warnings.append(models.Concentration(industry=industry, codes=[r['code'] for r in members],
                            stock_value_pct=weight, stop_risk_pct=exposure, stop_risk_limit_pct=risk_limit))
    return warnings


_PRIORITY = ('price_stop_1', 'price_stop_2', 'daily_drop', 'relative_underperformance', 'tier_review_due',
             'valuation_exit_review', 'alert_review_due', 'l3_review_due', 'l3_candidate', 'l3_watch', 'research_thesis_review',
             'risk_budget_exceeded', 'quote_gap', 'denominator_missing', 'data_conflict')


def evaluate_monitor(
    cycles: Sequence[CycleFacts], quotes: Mapping[str, PriceQuote | None], *, ledger_cash: Money | None,
    risk_policy: dict, account_scope: str | None, now: datetime, quote_day: date | None = None,
    industry_result: MarketDataResult[dict[str, str]] | None = None, research_result: dict | None = None,
    valuation_quotes: Mapping[str, PriceQuote | None] | None = None,
    valuation_percentiles: Mapping[str, models.ValuationPercentile] | None = None,
) -> models.MonitorSnapshot:
    """Value every open cycle for the denominator. Only single stocks enter the review and risk budget."""
    now = _shanghai(now)
    session = quote_day or now.date()
    if session > now.date():
        raise ValueError('行情所属交易日晚于评估日')
    risk.validate_parameters(risk_policy)
    if risk.policy_window_status(risk_policy, now):
        raise ValueError('评估时点不在政策生效期间')
    if account_scope and risk_policy.get('account_scope') not in (None, account_scope):
        raise ValueError('持仓账户与风险政策作用域不一致')
    if account_scope and risk_policy['source'] == 'not_applied_account_scope_required':
        raise ValueError('未应用的风险政策要求账户范围待确认')
    scope_missing = not account_scope
    params = _denominator(cycles, quotes if valuation_quotes is None else valuation_quotes, ledger_cash, now,
                          session.isoformat(), risk_policy, account_scope)
    total = params.portfolio_value
    denominator = None if scope_missing else total
    denominator_source = 'ledger_cash_and_quotes' + ('+policy_file' if params.off_account_strategy_cash else '')
    stocks = _stock_cycles(cycles)
    counts = Counter(f.cycle.code for f in stocks)
    duplicate_codes = {code for code, count in counts.items() if count > 1}
    rows, gaps, escalations = [], [], []
    if total is None:
        gaps.append(models.DataGap(field='portfolio_value', action_code='provide_portfolio_value'))
    if scope_missing:
        gaps.append(models.DataGap(field='account_scope', action_code='confirm_account_scope'))
    if total is None or scope_missing:
        escalations.append(models.DenominatorMissingEscalation(portfolio_value_missing=total is None,
                                                               account_scope_missing=scope_missing))
    for code in sorted(duplicate_codes):
        gaps.append(models.DataGap(code=code, field='active_holding', action_code='reconcile_active_holding'))
        escalations.append(models.DataConflictEscalation(code=code, source='active_holding'))

    industry_status = ('not_applicable' if industry_result is None else 'complete' if industry_result.status == 'ok'
                       else 'stale' if industry_result.error_code == CACHE_STALE else 'unavailable')
    industry_context = dict(status=industry_status, **{k: getattr(industry_result, k, None)
                            for k in ('error_code', 'freshness_days', 'source', 'fetched_at')})
    if stocks and industry_status in ('stale', 'unavailable'):
        gaps.append(models.DataGap(field='industry_context', action_code='restore_industry_context',
                                   reason=industry_context['error_code'] or 'unknown'))
    industries = (industry_result.value or {}) if industry_result else {}
    unresolved = False
    for facts in stocks:
        code = facts.cycle.code
        row, pending = _monitor_row(facts, quotes.get(code), session.isoformat(), now, denominator,
                                    code in duplicate_codes, industries.get(code), gaps, escalations)
        found = (valuation_percentiles or {}).get(code)
        rows.append(row | {'valuation_percentile': found})
        if found and found.status == 'ready':
            line = VALUATION_PERCENTILES[row['valuation_framework']][2]
            if found.percentile > line:
                escalations.append(models.ValuationExitEscalation(
                    code=code, metric=found.metric, window_years=found.window_years, percentile=found.percentile,
                    sell_line=line, market_date=found.market_date))
        unresolved |= pending
    active = len(rows)
    priced = sum(r['quote']['price'] is not None for r in rows)
    values = [r['market_value'] for r in rows if r['market_value'] is not None]
    stock_value = sum(values) if values else None
    stale = any(r['quote']['status'] == 'stale' for r in rows) or bool(stocks and industry_status == 'stale')
    conflicted = duplicate_codes or any(r['quote']['status'] == 'conflicted' for r in rows)
    status = ('conflicted' if conflicted else 'stale' if stale else 'unavailable' if active and not priced
              else 'partial' if gaps or unresolved else 'complete')
    valuation = 'exact' if len(values) == active else 'priced_positions_lower_bound' if values else 'unavailable'
    budget = risk.assess(rows, denominator, risk_policy, account_scope=account_scope, denominator_source=denominator_source)
    escalations.extend(models.RiskBudgetEscalation(**b) for b in budget.pop('breaches'))
    research, prompts, research_signals = research_cards.summarize(
        research_result if research_result is not None else {'status': 'not_configured'},
        [f.cycle.code for f in stocks], now.date(), risk_policy.get('untradable_boards'))
    escalations.extend(models.ThesisReviewEscalation.model_validate(signal) for signal in research_signals)
    escalations = list({item.dedup_key: item for item in escalations}.values())
    escalations.sort(key=lambda e: (e.candidate != 'trade', _PRIORITY.index(e.reason_code), e.code or '',
                                    str(e.dedup_key[2:])))
    gaps = sorted({gap.dedup_key: gap for gap in gaps}.values(), key=lambda g: (g.code or '', g.field, g.action_code))
    prior_close = session != now.date()
    clean = (status == 'complete' and not prior_close and not escalations and not gaps and
             valuation == 'exact' and active == priced and budget['risk_budget_status'] == 'within_budget')
    trade = models.trade_candidate(status, not prior_close, escalations)
    review = 'blocked' if status in ('stale', 'unavailable', 'conflicted') else 'cleared' if clean else 'review_required'
    stop_reason = 'clean_fast_gate' if clean else None
    source = 'ledger_cash_and_quotes'
    return models.MonitorSnapshot(
        as_of=now.isoformat(), data_status=status, valuation_status=valuation, review_status=review,
        action_status='trade_candidate' if trade else 'no_action' if clean else 'review_candidate',
        requires_user_confirmation=trade, stop_reason=stop_reason, holdings=rows,
        account=models.MonitorAccountSummary(
            portfolio_value=total, denominator_status='explicit' if total is not None else 'missing',
            stock_market_value=stock_value, stock_weight_pct=stock_value / denominator * 100
            if denominator is not None and stock_value is not None else None,
            **budget, risk_policy=risk_policy, **params.denominator_evidence(),
            concentration=_concentration(rows, industries, denominator, risk_policy['max_portfolio_risk_pct']),
            portfolio_value_source=source, portfolio_value_recorded_at=now.isoformat(), ledger_cash=ledger_cash,
            benchmark_sleeve_shares=sum(f.cycle.shares for f in cycles if f.cycle.code == BENCHMARK and not f.cycle.exit_date)),
        quote_coverage=models.QuoteCoverage(priced=priced, active=active, complete=priced == active),
        industry_context=industry_context, escalations=escalations, data_gaps=gaps, research=research,
        review_prompts=prompts, manifest=dict(active_holdings=active,
            closed_holdings=sum(f.cycle.exit_date is not None and f.cycle.code != BENCHMARK for f in cycles),
            denominator_source=denominator_source if total is not None else None, writes=False, stop_reason=stop_reason,
            sources=dict(local_state='account_ledger', quotes=sorted({r['quote']['source'] for r in rows if r['quote']['source']}),
                         quote_as_of=sorted({r['quote']['as_of'] for r in rows if r['quote']['as_of']}))))


_LEVELS = ('near', 'stop1', 'stop2')


def evaluate_stop_alert(cycles: Sequence[CycleFacts], quotes: Mapping[str, PriceQuote | None], *,
                        now: datetime, previous_state: models.StopState) -> models.StopAlertResult:
    now = _shanghai(now)
    result = models.StopAlertResult(status='outside_session', state=previous_state)
    if not is_a_share_trading_hours(now):
        return result
    stocks = _stock_cycles(cycles)
    if not stocks:
        return result.model_copy(update={'status': 'no_holdings'})
    today = now.date()
    alerted = dict(previous_state.levels) if today == previous_state.date else {}
    held = {facts.cycle.code for facts in stocks}
    before = previous_state.levels if previous_state.last is None else previous_state.last
    last = {code: level for code, level in before.items() if code in held}
    alerts, lines = [], []
    readings = {}
    for facts in stocks:
        code = facts.cycle.code
        quote = quotes.get(code)
        if not risk.valid_quote(quote, today.isoformat()):
            continue
        stamp = datetime.fromisoformat(quote.quote_as_of).replace(tzinfo=SHANGHAI)
        if abs(now - stamp) > timedelta(minutes=15):
            continue
        basis = cycle_risk_basis(facts)
        first, second = basis.stop_loss_15, basis.stop_loss_20
        price = quote.price
        level = ('stop2' if _stop_breached(price, second) else 'stop1' if _stop_breached(price, first) else
                 'near' if first and price <= first * Decimal('1.03') else None)
        readings[code] = level, facts.cycle.name, quote, first, second
    for code, (level, name, quote, first, second) in readings.items():
        # A level already standing at the last check, or alerted today, is not news; recovering first makes it news again.
        known = [_LEVELS.index(found[code]) for found in (last, alerted) if code in found]
        last.pop(code, None)
        if level is None:
            continue
        last[code] = level
        if known and _LEVELS.index(level) <= max(known):
            continue
        alerted[code] = level
        price = quote.price
        alerts.append(models.StopAlert(code=code, level=level))
        where = f'（{quote.quote_time}，{quote.source}）'
        if level == 'near':
            lines.append(f'⚠️ 接近止损 {name}({code}) 现价{price:.2f}，距第一档{first:.3f}'
                         f'仅{(price-first)/price:+.1%}{where}')
        else:
            stop, label = (second, '第二档') if level == 'stop2' else (first, '第一档')
            lines.append(f'🚨 止损预警 {name}({code}) 现价{price:.2f}，{stop_phrase(label, price, stop)}，'
                         f'止损线{stop:.3f}{where}')
    if not readings:
        return models.StopAlertResult(status='unavailable', text='止损预警：本时段所有持仓行情无效或过期，未能检查\n',
                                      state=previous_state)
    state = models.StopState(date=today, levels=alerted, last=last)
    if not alerts:
        return models.StopAlertResult(status='no_alerts', state=state)
    lines.append('按 a-share 的生效政策复核止损与 L3；预警不等于自动卖出。')
    return models.StopAlertResult(status='alerts', text='\n'.join(lines)+'\n', alerts=alerts,
                                  state=state)


def evaluate_holdings_check(cycles: Sequence[CycleFacts], quotes: Mapping[str, PriceQuote | None], *,
                            now: datetime, market_snapshot: dict | None = None) -> models.HoldingsCheckResult:
    now = _shanghai(now)
    stocks = _stock_cycles(cycles)
    if not stocks:
        return models.HoldingsCheckResult(status='no_holdings', text='暂无持仓\n')
    today = now.date().isoformat()
    checks, alerts = [], []
    lines = ['', '─' * 72, f"  持仓止损检查  现价查询时间: {now:%Y-%m-%d %H:%M}", '─' * 72]
    for facts in stocks:
        code, name = facts.cycle.code, facts.cycle.name
        quote, basis = quotes.get(code), cycle_risk_basis(facts)
        if basis.stop_loss_20 is None or basis.stop_loss_15 is None:
            label, status, alert = (f'{name}({code})' if name else code), '止损线未设，需核对周期政策基线', True
        else:
            label, status, alert = evaluate_holding_status(code, name, basis.stop_loss_15, basis.stop_loss_20,
                                                          quote, today, now)
        defer = _defer(facts)
        breached = bool(alert and quote) and _stop_breached(quote.price, basis.stop_loss_20)
        # An outstanding defer, even with unreadable evidence, requests a review without a current, verifiable quote.
        current = quote if risk.valid_quote(quote, today) else None
        p3 = risk.liquidity_shock_gate(dict(stop_loss_triggered=defer is not None or breached,
                                            stop_loss_20=basis.stop_loss_20, quote=current, existing_defer=defer,
                                            market_snapshot=market_snapshot, now=now))
        if p3['action_eligible']:
            if p3['reason_code'] == 'stop_loss_20_reconfirmed':
                status = f"🔴 P3 到期复核仍不高于原止损线，价格{quote.price:.2f}"
                alert = True
            status += '，建议立即止损'
        elif p3['reason_code'] == 'stop_loss_20_recovered':
            status += '，P3 复核已回升至原止损线以上，暂不执行'
        elif p3['status'] in ('deferred', 'untradeable', 'incomplete'):
            status += f"，暂不可执行 | P3:{p3['status']}({p3['reason_code']})"
            if p3['reason_code'] == 'defer_start_invalid':
                status += '，请核实延迟预警的起始时间'
            alert = True
        if alert:
            alerts.append(f'    {label}: {status}')
        checks.append(dict(cycle_id=facts.cycle.cycle_id, code=code, label=label, status=status, is_alert=alert, p3=p3))
        lines.append(f'  {label:<16} {status}')
    lines.append('')
    if alerts:
        lines.extend([f'  共 {len(alerts)} 项预警，请及时处理：', *alerts])
    else:
        unpriced = sum(quotes.get(f.cycle.code) is None for f in stocks)
        unverified = sum(1 for f in stocks if (q := quotes.get(f.cycle.code)) and q.quote_date != today)
        parts = [f'{unpriced} 只持仓无实时价格'] if unpriced else []
        if unverified:
            parts.append(f'{unverified} 只' + ('' if parts else '持仓') + '无当日有效报价')
        lines.append('  无预警；' + '、'.join(parts) + '，未判定止损' if parts else '  无预警，所有持仓价格在止损线之上')
    return models.HoldingsCheckResult(status='ready', text='\n'.join(lines)+'\n\n', checks=checks)


class DividendHistory(Value):
    """One capture of the provider's normalized history (cash_div_tax is the pretax per-share amount)."""
    rows: list[dict] | None
    status: Literal['ok', 'degraded', 'failed']
    source: str
    fetched_at: datetime
    source_as_of: date | None = None
    error_code: str | None = None
    error_type: str | None = None


# Receipts frozen before 2026-12-13 carry market result fields that nothing read; drop exactly those.
RETIRED_RESULT_FIELDS = frozenset({'fallback_source', 'fallback_reason', 'adjusted', 'volume_unit',
                                   'request_fingerprint', 'row_count'})


def drop_retired_cycle_seed(value):
    """Captures saved before 2026-12-20 carry an always-null cycle seed; a real value would still be rejected."""
    if not isinstance(value, list):
        return value
    return [{k: v for k, v in item.items() if k != 'seed_reference_cost' or v is not None} if isinstance(item, dict) else item
            for item in value]


def drop_retired_result_fields(value):
    if isinstance(value, Mapping):
        return {k: v for k, v in value.items() if k not in RETIRED_RESULT_FIELDS}
    return value


class Capture(Value):
    risk_policy: dict
    account_scope: str
    ledger_cash: Money
    cycles: Annotated[list[CycleFacts], BeforeValidator(drop_retired_cycle_seed)]
    now: datetime
    quote_day: date
    quotes: dict[str, PriceQuote | None] = Field(default_factory=dict)
    valuation_quotes: dict[str, PriceQuote | None] | None = None
    industry_result: Annotated[MarketDataResult[dict[str, str]] | None, BeforeValidator(drop_retired_result_fields)] = None
    research_result: dict | None = None
    previous_state: models.StopState | None = None
    market_snapshot: dict | None = None
    histories: dict[str, DividendHistory] = Field(default_factory=dict)
    valuation_percentiles: dict[str, models.ValuationPercentile] = Field(default_factory=dict)


def _implemented(row):
    if row.get('div_proc') != '实施' or not row.get('record_date'):
        return None
    # Captured Decimal amounts can be decimal strings after a JSON round trip.
    cash = max(Decimal(0), money(row['cash_div_tax'])) if row.get('cash_div_tax') is not None else Decimal(0)
    split = max(Decimal(0), money(row['stk_div'])) if row.get('stk_div') is not None else Decimal(0)
    if not cash and not split:
        return None
    return dict(record_date=date.fromisoformat(row['record_date']),
                ex_date=date.fromisoformat(row['ex_date']) if row.get('ex_date') else None,
                pay_date=date.fromisoformat(row['pay_date']) if row.get('pay_date') else None,
                cash_div=cash, split_ratio=split)


def _unrecorded(facts, rows, today, watermark):
    findings = []
    for row in rows:
        item = _implemented(row)
        if not item:
            continue
        record = item['record_date']
        if record < facts.cycle.buy_date or record > today or watermark is not None and record <= watermark:
            continue
        # The economic opening quantity can differ from the original main-entry lot in the policy seed.
        held = facts.events[0].before_shares if facts.events else facts.cycle.shares
        end = max(item['ex_date'] or record, item['pay_date'] or record)
        cash_found = split_found = False
        for step in facts.events:
            event = step.event
            day = event.occurred_at.date()
            if day <= record:
                held = step.after_shares
            if record <= day <= end:
                cash_found |= bool(item['cash_div'] and event.kind == 'dividend')
                split_found |= bool(item['split_ratio'] and event.kind == 'adjustment' and event.shares > 0)
        if held > 0 and (item['cash_div'] and not cash_found or item['split_ratio'] and not split_found):
            findings.append(dict(**item, shares=held, cash=held * item['cash_div'],
                                 partially_recorded=cash_found or split_found))
    return findings


def check_unrecorded_dividends(cycles: Sequence[CycleFacts], histories: Mapping[str, DividendHistory], *,
                               today: date) -> models.DividendCheckResult:
    """Return entitlement findings and the successful, strictly advancing per-cycle checkpoints."""
    stocks = _stock_cycles(cycles)
    findings, failures, checked_through = [], [], {}
    for facts in stocks:
        cycle = facts.cycle
        baseline = facts.analysis.policy_baseline
        watermark = baseline.dividend_checked_through if baseline else None
        provider = histories.get(cycle.code)
        subject = dict(cycle_id=cycle.cycle_id, code=cycle.code, name=cycle.name)
        if provider is None or provider.rows is None or provider.status == 'failed':
            failures.append(dict(**subject, error_code=provider.error_code if provider else 'MISSING_HISTORY',
                                 error_type=provider.error_type if provider else None))
            continue
        missing = _unrecorded(facts, provider.rows, today, watermark)
        findings.extend(dict(**subject, current_shares=cycle.shares, item=item) for item in missing)
        checked_day = min(today, _shanghai(provider.fetched_at).date())
        if provider.status != 'ok':
            failures.append(dict(**subject, error_code=provider.error_code, error_type=provider.error_type))
        elif not missing and baseline and (watermark is None or checked_day > watermark):
            checked_through[cycle.cycle_id] = checked_day
    return models.DividendCheckResult(checked=len(stocks), findings=findings, failures=failures,
                                      checked_through=checked_through)
