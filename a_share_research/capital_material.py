"""Freeze the decision author's evidence and the host's corresponding feasibility inputs."""
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal, DivisionByZero, InvalidOperation, Overflow, localcontext
from math import isfinite
import sqlite3
from typing import Any, Literal

from a_share_research import capital_recommendations, capital_snapshot, db, ready_set, report, research_queries, stance, valuation
from a_share_research.capital_recommendations import DecisionEvidence, PreviousDecision, Snapshot
from a_share_research.core import boards, trading_costs
from a_share_research.policy import domain, models, portfolio_scenario, position_size, research_cards, risk
from a_share_research.policy.domain import BENCHMARK

PlanKind = Literal['keep', 'cash_buy', 'sell_to_cash', 'sell_then_buy']


@dataclass(frozen=True)
class PriorPlanContext:
    recommendation_id: int
    close_day: str
    feasible: bool
    blockers: tuple[dict[str, Any], ...]
    net_mv: Mapping[str, Decimal] = field(default_factory=dict)
    known_cost: Decimal = Decimal(0)


@dataclass(frozen=True)
class TargetSpec:
    close: Decimal
    framework: str
    expected_return: float
    has_reason: bool


@dataclass(frozen=True)
class BuyPlan:
    shares: int
    legs: tuple[portfolio_scenario.Leg, ...]
    adjudication: portfolio_scenario.Adjudication | None
    blocked: dict[str, Any] | None


_CASH_NOTE = '现金变动按零息（0%）作基准，活期实际收益未知'
_EXECUTION_NOTE = '按冻结收盘价与政策滑点估算，次日开盘价偏离、冲击成本与停牌/涨跌停风险未知；预期收益来自情景测算，非收益承诺'
COMPARISON_ASSUMPTIONS = [
    '预期收益按冻结收盘价下研究卡情景概率加权年化（expected_return）在同期限复利折算，非收益承诺。',
    f'卖出留现与换仓余钱按现金零息（0%）作基准；基准仓 {BENCHMARK} 是可随时卖出筹资的准现金，'
    '买入或释放的部分与现金同按 0% 计、不估计 ETF 期望收益，其实际涨跌即释放的机会成本，未知；'
    '对释放基准仓且可比的非纯基准方案，另计算同期限扣费后相对维持的基准盈亏平衡年化（benchmark_breakeven_annual_return）仅作参考刻度，不构成指数预测或硬门槛。',
    f'现金不足时按最少整手卖出基准仓 {BENCHMARK} 补足买入（funded_by=cash_and_benchmark），与模拟路径同一规则。',
    '已知成本含政策滑点、佣金（最低 5 元/笔）、股票过户费及股票卖出印花税（交易所 ETF 免两者）；'
    '次日开盘价偏离、冲击成本与停牌/涨跌停未成交风险未知。',
    f'沿用估值卡冻结累计分红未付假设且不计红利税与再投资；同材料重跑存在约 ±{(valuation.RETURN_DRIFT * 100).normalize()} 个百分点期望年化漂移。',
]


def _compound_gain(mv: Decimal, rate: Decimal, horizon: Decimal) -> Decimal:
    base = max(Decimal(0), Decimal(1) + rate)
    if base == 0:
        return -mv
    with localcontext() as ctx:
        ctx.prec = 40
        return mv * (base ** horizon - Decimal(1))


def _benchmark_breakeven_annual_return(
    expected_net_diff: Decimal, benchmark_mv: Decimal, horizon: Decimal,
) -> Decimal | None:
    """Annualized return of the released benchmark sleeve over ``horizon`` that matches keeping.

    Defined only when a comparable plan releases benchmark exposure (benchmark_mv < 0) over a
    positive horizon and remains above total loss (1 + expected_net_diff / released > 0).
    """
    if benchmark_mv >= 0 or horizon <= 0:
        return None
    released = -benchmark_mv
    growth = Decimal(1) + expected_net_diff / released
    if growth <= 0:
        return None
    with localcontext() as ctx:
        ctx.prec = 40
        try:
            value = growth ** (Decimal(1) / horizon) - Decimal(1)
        except (InvalidOperation, Overflow, DivisionByZero):
            return None
    if not value.is_finite() or not isfinite(float(value)):
        return None
    return value


_GAIN_FIELDS = ('annual_pre_cost_diff_yuan', 'annual_net_diff_first_year_yuan', 'expected_pre_cost_diff_yuan',
                'expected_net_diff_yuan', 'expected_net_annualized_yuan', 'conservative_net_diff_yuan', 'drift_3pp_yuan')


def _rounded(value: Decimal) -> float:
    return float(round(value, 2))


def _adjudicate(snapshot: Snapshot, parameters: dict[str, Any],
                legs: Sequence[portfolio_scenario.Leg]) -> portfolio_scenario.Adjudication:
    closes = {code: holding.close for code, holding in snapshot.holdings.items()} | snapshot.candidate_closes
    return portfolio_scenario.adjudicate_plan(
        snapshot.holdings, closes, legs, cash=snapshot.cash, total_assets=snapshot.total_assets,
        risk_policy=parameters, pool_drawdown=snapshot.pool_drawdown)


def _plan_kind(adjudication: portfolio_scenario.Adjudication) -> PlanKind:
    executed_sells = [leg for leg in adjudication.legs if leg.side == 'sell' and leg.executed_shares > 0]
    executed_buys = [leg for leg in adjudication.legs if leg.side == 'buy' and leg.executed_shares > 0]
    if executed_buys and all(leg.code == BENCHMARK for leg in executed_sells):
        return 'cash_buy'  # releasing the benchmark sleeve is funding at the cash basis, not a switch
    if executed_sells and executed_buys:
        return 'sell_then_buy'
    if executed_sells:
        return 'sell_to_cash'
    return 'keep'


def _net_stock_mv(adjudication: portfolio_scenario.Adjudication) -> dict[str, Decimal]:
    net: dict[str, Decimal] = {}
    for leg in adjudication.legs:
        if not leg.executed_shares or leg.settlement is None or leg.code == BENCHMARK:
            continue
        delta = leg.settlement.market_value if leg.side == 'buy' else -leg.settlement.market_value
        net[leg.code] = net.get(leg.code, Decimal(0)) + delta
    return {code: mv for code, mv in sorted(net.items()) if mv}


def _known_cost(adjudication: portfolio_scenario.Adjudication) -> Decimal:
    return sum(
        (leg.settlement.known_cost for leg in adjudication.legs if leg.executed_shares and leg.settlement is not None),
        Decimal(0),
    )


def _valid_valuation_cards(
    codes: Iterable[str],
    cards: Mapping[str, dict[str, Any] | None],
) -> tuple[dict[str, dict[str, Any]], dict[str, Decimal], list[str]]:
    valid_cards: dict[str, dict[str, Any]] = {}
    horizons: dict[str, Decimal] = {}
    missing_reasons: list[str] = []
    for code in sorted(set(codes)):
        card = cards.get(code)
        if card is None or card.get('expected_return') is None or card.get('horizon_years') is None or card['horizon_years'] <= 0:
            reason = f"待复核（{card['note']}）" if card and card.get('card_status') == '待复核' and card.get('note') else '缺少有效研究估值'
            missing_reasons.append(f'{code} {reason}')
        else:
            valid_cards[code] = card
            horizons[code] = Decimal(str(card['horizon_years']))
    return valid_cards, horizons, missing_reasons


def _compound_portfolio(
    net_mv: Mapping[str, Decimal],
    valid_cards: Mapping[str, Mapping[str, Any]],
    horizon: Decimal,
) -> tuple[Decimal, Decimal | None]:
    expected = Decimal(0)
    has_conservative = all(valid_cards[c].get('conservative_return') is not None for c in net_mv)
    conservative: Decimal | None = Decimal(0) if has_conservative else None
    for code, mv in net_mv.items():
        sign = Decimal(1) if mv > 0 else Decimal(-1)
        abs_mv = mv if mv > 0 else -mv
        expected += sign * _compound_gain(abs_mv, Decimal(str(valid_cards[code]['expected_return'])), horizon)
        if conservative is not None:
            conservative += sign * _compound_gain(abs_mv, Decimal(str(valid_cards[code]['conservative_return'])), horizon)
    return expected, conservative


def _drift_3pp(
    net_mv: Mapping[str, Decimal],
    valid_cards: Mapping[str, Mapping[str, Any]],
    horizon: Decimal,
) -> Decimal:
    buy_adverse = sum(
        (_compound_gain(mv, Decimal(str(valid_cards[c]['expected_return'])), horizon)
         - _compound_gain(mv, Decimal(str(valid_cards[c]['expected_return'])) - valuation.RETURN_DRIFT, horizon)
         for c, mv in net_mv.items() if mv > 0),
        Decimal(0),
    )
    sell_adverse = sum(
        (_compound_gain(-mv, Decimal(str(valid_cards[c]['expected_return'])) + valuation.RETURN_DRIFT, horizon)
         - _compound_gain(-mv, Decimal(str(valid_cards[c]['expected_return'])), horizon)
         for c, mv in net_mv.items() if mv < 0),
        Decimal(0),
    )
    return max(buy_adverse, sell_adverse)


def _classified(plan: dict[str, Any]) -> dict[str, Any]:
    expected, drift = plan['expected_net_diff_yuan'], plan['drift_3pp_yuan']
    if expected is None or drift is None or (expected and not drift):  # No drift: only the benchmark sleeve moves.
        tradeoff = '未知'
    elif expected > drift:
        tradeoff = '改善超过误差'
    elif expected < -drift:
        tradeoff = '代价超过误差'
    else:
        tradeoff = '误差范围内'
    return plan | dict(tradeoff=tradeoff)


def _evaluate_ruling(adjudication: portfolio_scenario.Adjudication,
                     cards: Mapping[str, dict[str, Any] | None], *,
                     horizon_override: Decimal | None = None, kind: PlanKind) -> dict[str, Any]:
    sold_mv: dict[str, Decimal] = {}
    bought_mv: dict[str, Decimal] = {}
    cash_delta = known_cost = fees = slippage_yuan = Decimal(0)
    rejected_count = 0
    for leg in adjudication.legs:
        if not leg.executed_shares or leg.settlement is None:
            if leg.status == 'rejected':
                rejected_count += 1
            continue
        settlement = leg.settlement
        side_totals = sold_mv if leg.side == 'sell' else bought_mv
        side_totals[leg.code] = side_totals.get(leg.code, Decimal(0)) + settlement.market_value
        cash_delta += settlement.cash_delta
        known_cost += settlement.known_cost
        fees += settlement.fees
        slippage_yuan += settlement.slippage_yuan

    total_sold = sum(sold_mv.values(), Decimal(0))
    total_bought = sum(bought_mv.values(), Decimal(0))
    net_mv = {c: bought_mv.get(c, Decimal(0)) - sold_mv.get(c, Decimal(0))
              for c in sorted(sold_mv.keys() | bought_mv.keys())}

    unknowns: list[str] = []
    if rejected_count:
        unknowns.append(f'有 {rejected_count} 笔交易腿未通过政策或执行裁决，已从可执行方案测算中排除')

    base: dict[str, Any] = dict(
        kind=kind, sold_market_value=_rounded(total_sold), bought_market_value=_rounded(total_bought),
        cash_delta_yuan=_rounded(cash_delta), cash_after_yuan=_rounded(adjudication.cash_after),
        known_cost_yuan=_rounded(known_cost), fees_yuan=_rounded(fees), slippage_yuan=_rounded(slippage_yuan))
    if not sold_mv and not bought_mv:
        if not adjudication.legs:
            unknowns.append('维持现状，无新增交易与交易成本')
        else:
            unknowns.append('无可执行交易腿，结果等同维持现状')
        return _classified(base | dict.fromkeys(_GAIN_FIELDS, 0.0) | dict(
            comparable=True, horizon_years=None, benchmark_breakeven_annual_return=None, unknowns=unknowns))

    # The benchmark sleeve counts as cash: no card, no estimated return, never makes a plan incomparable.
    benchmark_mv = net_mv.pop(BENCHMARK, Decimal(0))
    valid_cards, horizons, missing_reasons = _valid_valuation_cards(net_mv, cards)
    for missing in missing_reasons:
        unknowns.append(f'{missing}，无法量化该方案相对不动的预期收益')

    if cash_delta != 0:
        unknowns.append(_CASH_NOTE)
    if benchmark_mv:
        unknowns.append(f"基准仓 {BENCHMARK} {'买入' if benchmark_mv > 0 else '释放'} {abs(benchmark_mv):.2f} 元"
                        '与现金同按 0% 计，未估计 ETF 期望收益，其实际涨跌为未计机会成本')
    unknowns.append(_EXECUTION_NOTE)

    base['benchmark_delta_yuan'] = _rounded(benchmark_mv)
    if not net_mv:  # benchmark only: no stock horizon, so no benchmark breakeven rate is derived
        cost = _rounded(-known_cost)
        horizon = None if horizon_override is None else _rounded(horizon_override)
        return _classified(base | dict.fromkeys(_GAIN_FIELDS, 0.0) | dict(
            comparable=True, horizon_years=horizon, annual_net_diff_first_year_yuan=cost, expected_net_diff_yuan=cost,
            expected_net_annualized_yuan=None, conservative_net_diff_yuan=cost,
            benchmark_breakeven_annual_return=None, unknowns=unknowns))
    if missing_reasons:
        return _classified(base | dict.fromkeys(_GAIN_FIELDS) | dict(
            comparable=False, horizon_years=None, benchmark_breakeven_annual_return=None, unknowns=unknowns))

    horizon = horizon_override if horizon_override is not None else min(horizons.values())
    if len(horizons) > 1 and max(horizons.values()) - min(horizons.values()) > Decimal('0.05'):
        unknowns.insert(0, '标的估值期限不同（' + '、'.join(f'{c} {h:.2f}年' for c, h in horizons.items())
                        + f'），同期限折算取较短期限 {horizon:.2f} 年')

    annual_pre_cost_diff = sum(
        (mv * Decimal(str(valid_cards[c]['expected_return'])) for c, mv in net_mv.items()), Decimal(0))
    annual_net_diff_first_year = annual_pre_cost_diff - known_cost

    expected_pre_cost_diff, conservative_pre_cost = _compound_portfolio(net_mv, valid_cards, horizon)
    expected_net_diff = expected_pre_cost_diff - known_cost
    conservative_net_diff = None if conservative_pre_cost is None else _rounded(conservative_pre_cost - known_cost)

    drift_3pp_yuan = _drift_3pp(net_mv, valid_cards, horizon)
    breakeven = _benchmark_breakeven_annual_return(expected_net_diff, benchmark_mv, horizon)

    return _classified(base | dict(
        comparable=True, horizon_years=_rounded(horizon), annual_pre_cost_diff_yuan=_rounded(annual_pre_cost_diff),
        annual_net_diff_first_year_yuan=_rounded(annual_net_diff_first_year),
        expected_pre_cost_diff_yuan=_rounded(expected_pre_cost_diff), expected_net_diff_yuan=_rounded(expected_net_diff),
        expected_net_annualized_yuan=_rounded(expected_net_diff / horizon), conservative_net_diff_yuan=conservative_net_diff,
        drift_3pp_yuan=_rounded(drift_3pp_yuan),
        benchmark_breakeven_annual_return=None if breakeven is None else float(round(breakeven, 4)),
        unknowns=unknowns))


def _keep_plan(snapshot: Snapshot) -> dict[str, Any]:
    return _classified(dict(cash_yuan=_rounded(snapshot.cash), total_assets_yuan=_rounded(snapshot.total_assets),
                            expected_net_diff_yuan=0.0, conservative_net_diff_yuan=0.0, known_cost_yuan=0.0,
                            drift_3pp_yuan=0.0))


def _adjudication_status(adjudication: portfolio_scenario.Adjudication) -> tuple[str, int, int]:
    if not adjudication.legs:
        return 'keep', 0, 0
    executed = sum(1 for leg in adjudication.legs if leg.executed_shares > 0)
    rejected = sum(1 for leg in adjudication.legs if leg.status == 'rejected' or leg.executed_shares == 0)
    adjusted = sum(1 for leg in adjudication.legs if leg.status == 'adjusted')
    if not executed:
        return 'rejected', rejected, adjusted
    if rejected or adjusted:
        return 'adjusted', rejected, adjusted
    return 'executable', 0, 0


def _compare_against_previous(
    current_adj: portfolio_scenario.Adjudication,
    cards: Mapping[str, dict[str, Any] | None],
    prior_context: PriorPlanContext,
    *,
    prev_eval_cache: dict[Decimal | None, tuple[float, float | None]] | None = None,
) -> dict[str, Any]:
    """Compare current plan against today's re-evaluation of the prior change on a shared horizon."""
    adj_status, rejected_count, adjusted_count = _adjudication_status(current_adj)
    common: dict[str, Any] = dict(
        previous_recommendation_id=prior_context.recommendation_id,
        previous_close_day=prior_context.close_day,
        comparison_basis='executable_adjudicated',
        adjudication_status=adj_status,
    )

    def incomparable(reason: str, **extra: Any) -> dict[str, Any]:
        return _classified(common | dict(
            comparable=False,
            horizon_years=None,
            expected_net_diff_yuan=None,
            conservative_net_diff_yuan=None,
            known_cost_diff_yuan=None,
            drift_3pp_yuan=None,
            reason=reason,
        ) | extra)

    if adj_status == 'rejected':
        reason = '本次申请交易腿全部未通过政策或执行裁决，无可执行变动组合，不与旧方案作同口径差额比较'
        extra: dict[str, Any] = {}
        if not prior_context.feasible:
            reason += '；且旧方案按今日条件已不再可行'
            extra['blockers'] = list(prior_context.blockers)
        return incomparable(reason, **extra)
    if not prior_context.feasible:
        return incomparable('旧方案按今日条件不再可行，不作同口径差额比较', blockers=list(prior_context.blockers))

    cur_mv = _net_stock_mv(current_adj)
    prev_mv = prior_context.net_mv
    all_stocks = sorted(cur_mv.keys() | prev_mv.keys())
    valid_cards, horizons, missing_reasons = _valid_valuation_cards(all_stocks, cards)
    if missing_reasons:
        return incomparable('；'.join(missing_reasons))

    shared_horizon = min(horizons.values()) if horizons else None

    def net_at_horizon(mv: Mapping[str, Decimal], cost: Decimal) -> tuple[float, float | None]:
        if mv and shared_horizon is not None:
            exp_pre, cons_pre = _compound_portfolio(mv, valid_cards, shared_horizon)
        else:
            exp_pre, cons_pre = Decimal(0), Decimal(0)
        return _rounded(exp_pre - cost), None if cons_pre is None else _rounded(cons_pre - cost)

    cur_cost = _known_cost(current_adj)
    cur_exp, cur_cons = net_at_horizon(cur_mv, cur_cost)
    if prev_eval_cache is not None and shared_horizon in prev_eval_cache:
        prev_exp, prev_cons = prev_eval_cache[shared_horizon]
    else:
        prev_exp, prev_cons = net_at_horizon(prev_mv, prior_context.known_cost)
        if prev_eval_cache is not None:
            prev_eval_cache[shared_horizon] = (prev_exp, prev_cons)

    expected_net_diff = float(Decimal(str(cur_exp)) - Decimal(str(prev_exp)))
    conservative_net_diff = (
        float(Decimal(str(cur_cons)) - Decimal(str(prev_cons)))
        if cur_cons is not None and prev_cons is not None
        else None
    )
    known_cost_diff = float(Decimal(str(_rounded(cur_cost))) - Decimal(str(_rounded(prior_context.known_cost))))
    delta_mv = {c: cur_mv.get(c, Decimal(0)) - prev_mv.get(c, Decimal(0)) for c in all_stocks}
    drift_3pp_yuan = _rounded(_drift_3pp(delta_mv, valid_cards, shared_horizon)) if shared_horizon is not None else 0.0

    notes: list[str] = []
    if adj_status == 'adjusted':
        details = []
        if adjusted_count:
            details.append(f'{adjusted_count} 笔调整数量')
        if rejected_count:
            details.append(f'{rejected_count} 笔未通过裁决')
        notes.append(f"本次申请含{'、'.join(details)}，同口径对照按裁决后可执行组合计算")
    if cur_mv and prev_mv and shared_horizon is not None:
        h_cur = min(horizons[c] for c in cur_mv)
        h_prev = min(horizons[c] for c in prev_mv)
        if abs(h_cur - h_prev) > Decimal('0.05'):
            notes.append(f'本次方案原期限 {h_cur:.2f} 年与旧方案 {h_prev:.2f} 年不同，同口径对照统一按较短期限 {shared_horizon:.2f} 年折算')

    return _classified(common | dict(
        comparable=True,
        horizon_years=None if shared_horizon is None else _rounded(shared_horizon),
        expected_net_diff_yuan=expected_net_diff,
        conservative_net_diff_yuan=conservative_net_diff,
        known_cost_diff_yuan=known_cost_diff,
        drift_3pp_yuan=drift_3pp_yuan,
        current_expected_net_diff_yuan=cur_exp,
        previous_today_expected_net_diff_yuan=prev_exp,
        notes=notes,
    ))


def compare_plan(snapshot: Snapshot, parameters: dict[str, Any],
                 adjudication: portfolio_scenario.Adjudication,
                 cards: Mapping[str, dict[str, Any] | None], *,
                 previous: PriorPlanContext | None = None) -> dict[str, Any]:
    executed_sells = [leg for leg in adjudication.legs if leg.side == 'sell' and leg.executed_shares > 0]
    kind = _plan_kind(adjudication)
    proposed = _evaluate_ruling(adjudication, cards, kind=kind)
    sell_to_cash = None
    buy_vs_sell_to_cash_yuan: float | None = None
    if kind == 'sell_then_buy':
        # Selling the sleeve only funds the buy, so the sell-to-cash counterfactual keeps it.
        sell_legs = [portfolio_scenario.Leg('sell', leg.code, leg.executed_shares)
                     for leg in executed_sells if leg.code != BENCHMARK]
        sell_adjudication = _adjudicate(snapshot, parameters, sell_legs)
        horizon = proposed['horizon_years']
        sell_to_cash = _evaluate_ruling(sell_adjudication, cards, kind='sell_to_cash',
                                        horizon_override=Decimal(str(horizon)) if horizon is not None else None)
        if proposed['comparable'] and sell_to_cash['comparable']:
            # The comparison must reconcile to the two displayed, cent-rounded amounts.
            buy_vs_sell_to_cash_yuan = float(Decimal(str(proposed['expected_net_diff_yuan']))
                                             - Decimal(str(sell_to_cash['expected_net_diff_yuan'])))
    result: dict[str, Any] = dict(
        basis=_basis(parameters), keep=_keep_plan(snapshot), sell_to_cash=sell_to_cash,
        proposed=proposed, buy_vs_sell_to_cash_yuan=buy_vs_sell_to_cash_yuan,
    )
    if previous is not None:
        result['vs_previous'] = _compare_against_previous(adjudication, cards, previous)
    return result


def _basis(parameters: Mapping[str, Any]) -> dict[str, Any]:
    return dict(cash_annual_return=0.0, benchmark=BENCHMARK, benchmark_annual_return=None,
                slippage_bps=float(parameters['slippage_bps']), drift_pp=3.0)


def _rule_adjudication(
    snapshot: Snapshot,
    parameters: dict[str, Any],
    adjudication: portfolio_scenario.Adjudication,
    *,
    cards: Mapping[str, dict[str, Any] | None] | None = None,
    previous: PriorPlanContext | None = None,
) -> dict[str, Any]:
    result = adjudication.to_dict()
    if cards is not None and (adjudication.legs or previous is not None):
        result['comparison'] = compare_plan(snapshot, parameters, adjudication, cards, previous=previous)
        for leg in result['legs']:
            if leg['side'] == 'buy' and leg['executed_shares'] and leg['code'] != BENCHMARK:
                card = cards.get(leg['code'])
                if card and 'add_trigger_reference' in card:
                    leg['add_trigger_reference'] = card['add_trigger_reference']
    return valuation.json_numbers(result)


def rule(snapshot: Snapshot, parameters: dict[str, Any], legs: Sequence[portfolio_scenario.Leg], *,
         cards: Mapping[str, dict[str, Any] | None] | None = None,
         previous: PriorPlanContext | None = None) -> dict[str, Any]:
    adjudication = _adjudicate(snapshot, parameters, legs)
    return _rule_adjudication(snapshot, parameters, adjudication, cards=cards, previous=previous)


def _monitor(monitor: models.MonitorSnapshot | None) -> dict[str, Any]:
    if monitor is None:
        return dict(note='当期监控缺失或与快照失配，待复查项仅覆盖按收盘价核对的价格止损。')
    over_budget = []
    for signal in monitor.escalations:
        if isinstance(signal, models.RiskBudgetEscalation):
            # A portfolio breach can be proven by a lower bound while total risk is unknown.
            pct = signal.ratio_pct if signal.code is not None else monitor.account.total_stop_risk_pct
            over_budget.append(dict(code=signal.code, risk_pct=str(pct) if pct is not None else None,
                                    limit_pct=str(signal.limit_pct)))
    return dict(
        as_of=monitor.as_of, over_budget=over_budget,
        alerts=[dict(code=h.code, **{k: a[k] for k in ('level', 'category', 'reason_code', 'status', 'review_due')})
                for h in monitor.holdings for a in h.alerts],
    )


def _opening(code: str, close: Decimal, industry: str | None, total_assets: Decimal,
             parameters: Mapping[str, Any], *, ready: bool) -> dict[str, Any]:
    framework, confirmed = domain.infer_framework(industry)
    if not ready:
        # Preserve the reason a proposed opening is refused, without pricing an ineligible order.
        return dict(framework=framework if confirmed else None)
    shares = boards.minimum(code)
    settlement = trading_costs.settle('buy', code, shares, close, Decimal(str(parameters['slippage_bps'])))
    opening: dict[str, Any] = dict(framework=framework if confirmed else None, shares=shares,
                                   cash_needed=float(-settlement.cash_delta))
    if not confirmed:  # A default framework cannot open a new position.
        return opening
    stop, opening_stop_risk = portfolio_scenario.opening_risk(framework, close, settlement.fill_price, shares)
    denominator = portfolio_scenario.risk_denominator(total_assets, parameters) + settlement.cash_delta + settlement.market_value
    return opening | dict(stop_loss_20=float(stop), position_risk_pct=round(float(opening_stop_risk * 100 / denominator), 2))


def _opening_tranche_reference(snapshot: Snapshot, parameters: Mapping[str, Any], code: str, close: Decimal,
                               framework: str, existing_portfolio_risk: Decimal) -> tuple[int, int]:
    """Policy position-size first-tranche reference (tranches[0]) under the frozen snapshot's stop budgets."""
    denominator = portfolio_scenario.risk_denominator(snapshot.total_assets, parameters)
    single_budget = denominator * Decimal(str(parameters['max_position_risk_pct'])) / 100
    portfolio_remaining = denominator * Decimal(str(parameters['max_portfolio_risk_pct'])) / 100 - existing_portfolio_risk
    budget = min(single_budget, portfolio_remaining)
    fill = trading_costs.fill_price('buy', close, Decimal(str(parameters['slippage_bps'])))
    _, per_share = portfolio_scenario.opening_risk(framework, close, fill, 1)
    if per_share <= 0 or budget <= 0:
        return 0, 0
    risk_max = boards.whole_lots(code, int(budget // per_share))
    return position_size.tranches(code, risk_max)[0]['cumulative_shares'], risk_max


def _summary(conn: sqlite3.Connection, card: dict[str, Any] | None, *,
             held_shares: int | None = None) -> dict[str, Any] | None:
    if card is None:
        return None
    projection = research_queries.report_fields_sql(('gaps',), column='body')
    raw, = conn.execute(f"SELECT {projection} FROM reports WHERE id=?", (card['report_id'],)).fetchone()
    row = research_cards._row(card['code'], card)
    # Holding and buying share one yardstick: returns rolled to the frozen close, not the cost basis.
    # A card under review suspends its range reading, so it carries the reason instead of returns.
    paused = row['card_status'] != '有效'
    horizon = (card['current'].get('valuation') or {}).get('horizon')
    returns = {k: None if paused or row[k] is None else round(row[k], 4) for k in ('expected_return', 'conservative_return')}
    summary: dict[str, Any] = {
        k: row[k] for k in ('card_status', 'verdict', 'stance_action', 'stance_price', 'stance_valid_until')
    } | returns | {
        'horizon_years': None if paused or horizon is None else round(horizon, 2),
    } | ({'note': row['note']} if paused else {}) | {
        'summary': card['summary'], 'risks': list(card['risks']),
        'gaps': report.load_report_body(raw, fields=('gaps',)).get('gaps', []),
        'hurdle_price': stance.hurdle_price(card)}
    if row['stance_add_trigger'] is not None:
        check = research_cards.add_trigger_check_summary(card.get('checks'), card.get('check_failure'))
        summary['add_trigger_reference'] = research_cards.add_trigger_reference(
            row['stance_add_trigger'], check, report_id=card['report_id'], held_shares=held_shares)
    return summary


def _add_threshold(card: dict[str, Any], day: date) -> float | None:
    """The latest valid blind card's buy threshold an add must reach.

    A held position already passed the paired-card opening gate, so an add reads only the current card; the
    threshold is the same stance.card_threshold a new position's cards use.
    """
    if card['status'] != '有效' or (card.get('stance_calc') or {}).get('action') not in ('等价格', '现在分批'):
        return None
    return stance.card_threshold(card, day)


def _benchmark_sale_terms(snapshot: Snapshot, slippage: Decimal) -> tuple[int, Decimal]:
    sleeve = snapshot.holdings.get(BENCHMARK)
    if sleeve is None or sleeve.suspended is not False:
        return 0, Decimal(0)
    return boards.whole_lots(BENCHMARK, sleeve.sellable_shares), trading_costs.fill_price('sell', sleeve.close, slippage)


def cash_buy_legs(snapshot: Snapshot, parameters: Mapping[str, Any],
                  buy: portfolio_scenario.Leg) -> list[portfolio_scenario.Leg]:
    """Prefix the fewest whole lots of the benchmark sleeve whose proceeds cover the buy's cash shortfall."""
    close = snapshot.holdings[buy.code].close if buy.code in snapshot.holdings else snapshot.candidate_closes.get(buy.code)
    if buy.code == BENCHMARK or close is None or not buy.shares or boards.whole_lots(buy.code, buy.shares) != buy.shares:
        return [buy]
    slippage = Decimal(str(parameters['slippage_bps']))
    buy_fill = trading_costs.fill_price('buy', close, slippage)
    available, sale_price = _benchmark_sale_terms(snapshot, slippage)
    shares = trading_costs.funding_sale_shares(buy.code, buy.shares, buy_fill, snapshot.cash, BENCHMARK, available, sale_price)
    if shares is not None and shares > 0:
        return [portfolio_scenario.Leg('sell', BENCHMARK, shares), buy]
    return [buy]


def _executable_buy_plan(snapshot: Snapshot, parameters: dict[str, Any], pre_legs: Sequence[portfolio_scenario.Leg],
                         code: str, close: Decimal, framework: str,
                         budget_cash: Decimal, *, fund_with_benchmark: bool = False) -> BuyPlan:
    slippage = Decimal(str(parameters['slippage_bps']))
    max_shares = trading_costs.max_buy_shares(code, budget_cash, trading_costs.fill_price('buy', close, slippage))
    if not max_shares:
        # A switch can still add cash to the proceeds; keep its actual ruling if that path reaches a lot.
        if pre_legs:
            return BuyPlan(0, (), None, None)
        return BuyPlan(0, (), None, dict(reason_code='insufficient_cash', detail=f'{code} 现金及可用基准仓不足最小买入单位。'))

    def try_buy(shares: int) -> tuple[tuple[portfolio_scenario.Leg, ...], portfolio_scenario.Adjudication]:
        buy = portfolio_scenario.Leg('buy', code, shares, framework)
        legs = tuple(cash_buy_legs(snapshot, parameters, buy)) if fund_with_benchmark else (*pre_legs, buy)
        return legs, _adjudicate(snapshot, parameters, legs)

    max_legs, max_ruling = try_buy(max_shares)
    if all(leg.status == 'executable' for leg in max_ruling.legs):
        return BuyPlan(max_shares, max_legs, max_ruling, None)
    max_buy = max_ruling.legs[-1]
    minimum = boards.minimum(code)
    if max_buy.reason_code == 'drawdown_halt' or max_shares <= minimum:
        return BuyPlan(0, (), None, dict(reason_code=max_buy.reason_code, detail=max_buy.detail))
    min_legs, min_ruling = try_buy(minimum)
    if not all(leg.status == 'executable' for leg in min_ruling.legs):
        min_buy = min_ruling.legs[-1]
        return BuyPlan(0, (), None, dict(reason_code=min_buy.reason_code, detail=min_buy.detail))
    best_shares, best_legs, best_ruling = minimum, min_legs, min_ruling
    lo, hi = minimum // boards.LOT + 1, max_shares // boards.LOT - 1
    while lo <= hi:
        mid = (lo + hi) // 2
        cand_shares = mid * boards.LOT
        cand_legs, cand_ruling = try_buy(cand_shares)
        if all(leg.status == 'executable' for leg in cand_ruling.legs):
            best_shares, best_legs, best_ruling = cand_shares, cand_legs, cand_ruling
            lo = mid + 1
        else:
            hi = mid - 1
    return BuyPlan(best_shares, best_legs, best_ruling, None)


def _cash_buy_plan(snapshot: Snapshot, parameters: dict[str, Any], code: str, close: Decimal, framework: str
                   ) -> BuyPlan:
    """The largest executable buy from book cash, topped up by the fewest whole lots of the benchmark sleeve."""
    budget = snapshot.cash
    release, sale_price = _benchmark_sale_terms(snapshot, Decimal(str(parameters['slippage_bps'])))
    funded = release > 0 and code != BENCHMARK
    if funded:
        budget += max(Decimal(0), trading_costs.cash_delta('sell', BENCHMARK, release, sale_price))
    return _executable_buy_plan(snapshot, parameters, (), code, close, framework, budget, fund_with_benchmark=funded)


def _material_comparisons(snapshot: Snapshot, parameters: dict[str, Any],
                          held_cards: Mapping[str, dict[str, Any] | None],
                          candidates: Sequence[dict[str, Any]], *,
                          previous: PriorPlanContext | None = None,
                          keep_adjudication: portfolio_scenario.Adjudication | None = None) -> dict[str, Any]:
    cards: dict[str, dict[str, Any] | None] = dict(held_cards) | {c['code']: c['card'] for c in candidates if c['ready']}
    untradable = parameters.get('untradable_boards')
    targets: dict[str, TargetSpec] = {}
    for c in candidates:
        code = c['code']
        card = c.get('card')
        opening = c.get('opening')
        if (c['ready'] and opening and opening.get('framework') is not None and code in snapshot.candidate_closes
                and card and card.get('expected_return') is not None and card.get('horizon_years')):
            targets[code] = TargetSpec(snapshot.candidate_closes[code], opening['framework'], card['expected_return'], 'reason' in c)
    for code, holding in snapshot.holdings.items():
        card = held_cards.get(code)
        if (holding.suspended is False and holding.framework is not None and boards.advisable(code, untradable)
                and card and card['add_ready']
                and card.get('expected_return') is not None and card.get('horizon_years')):
            targets[code] = TargetSpec(holding.close, holding.framework, card['expected_return'], False)

    ranked = sorted(targets.items(), key=lambda item: item[1].expected_return, reverse=True)
    # Qualification already checked the active thresholds. Keep the return order for extra opportunities.
    extras = [item for item in ranked[5:] if item[1].has_reason]
    selected_targets = dict(ranked[:5] + extras[:3])

    compare_alt = previous is not None and previous.feasible
    prev_eval_cache: dict[Decimal | None, tuple[float, float | None]] = {}

    sell_to_cash: list[dict[str, Any]] = []
    sellable_holdings: list[tuple[str, int, Decimal]] = []
    for code in sorted(snapshot.holdings.keys() - {BENCHMARK}):  # the sleeve funds cash buys instead
        holding = snapshot.holdings[code]
        sell_shares = boards.whole_lots(code, holding.sellable_shares)
        if not sell_shares:
            continue
        legs = [portfolio_scenario.Leg('sell', code, sell_shares)]
        adjudication = _adjudicate(snapshot, parameters, legs)
        sellable_holdings.append((code, sell_shares, adjudication.legs[0].cash_delta))
        entry = dict(code=code, shares=sell_shares, legs=[dict(side='sell', code=code, shares=sell_shares)])
        row = entry | _evaluate_ruling(adjudication, cards, kind='sell_to_cash')
        if compare_alt and previous is not None:
            row['vs_previous'] = _compare_against_previous(adjudication, cards, previous, prev_eval_cache=prev_eval_cache)
        sell_to_cash.append(row)

    cash_buys: list[dict[str, Any]] = []
    sell_then_buy: list[dict[str, Any]] = []
    blocked_buys: list[dict[str, Any]] = []
    if risk.drawdown_halted(snapshot.pool_drawdown, parameters):
        drawdown_limit = Decimal(str(parameters['drawdown_halt_amount']))
        halt_detail = (f'资金池回落 {snapshot.pool_drawdown:.2f} 元，已达 {drawdown_limit:g} 元停买线，'
                       '当前政策禁止新增买入腿；候选仅作观察参考，不可建议可执行买入。')
        buy_policy_status = dict(allowed=False, reason_code='drawdown_halt', detail=halt_detail)
        blocked_buys = [
            dict(kind='buy', code=code, expected_return=round(spec.expected_return, 4), reason_code='drawdown_halt', detail=halt_detail)
            for code, spec in selected_targets.items()
        ]
    else:
        buy_policy_status = dict(allowed=True, reason_code=None,
                                 detail='未触发停买线；新增买入腿仍须逐笔满足单股与组合止损风险上限。')
        for code, spec in selected_targets.items():
            plan = _cash_buy_plan(snapshot, parameters, code, spec.close, spec.framework)
            if plan.adjudication is not None:
                entry = dict(code=code, shares=plan.shares, funded_by='cash_and_benchmark' if len(plan.legs) > 1 else 'cash',
                             legs=[dict(side=leg.side, code=leg.code, shares=leg.shares)
                                   | ({'framework': leg.framework} if leg.side == 'buy' else {}) for leg in plan.legs])
                row = entry | _evaluate_ruling(plan.adjudication, cards, kind='cash_buy')
                if compare_alt and previous is not None:
                    row['vs_previous'] = _compare_against_previous(
                        plan.adjudication, cards, previous, prev_eval_cache=prev_eval_cache,
                    )
                cash_buys.append(row)
            elif plan.blocked is not None:
                blocked_buys.append(dict(kind='cash_buy', code=code, **plan.blocked))
        for h_code, sell_shares, proceeds in sellable_holdings:
            sell_leg = [portfolio_scenario.Leg('sell', h_code, sell_shares)]
            for t_code, spec in selected_targets.items():
                if t_code == h_code:
                    continue
                budgets = [('proceeds', proceeds)]
                if snapshot.cash > 0:
                    budgets.append(('proceeds_and_cash', snapshot.cash + proceeds))
                best_shares, blocked = 0, None
                for funded_by, budget in budgets:
                    plan = _executable_buy_plan(snapshot, parameters, sell_leg, t_code, spec.close, spec.framework, budget)
                    blocked = blocked or plan.blocked
                    if plan.shares <= best_shares or plan.adjudication is None:
                        continue
                    best_shares = plan.shares
                    entry = dict(sell_code=h_code, sell_shares=sell_shares, buy_code=t_code, buy_shares=plan.shares,
                                 funded_by=funded_by,
                                 legs=[dict(side='sell', code=h_code, shares=sell_shares),
                                       dict(side='buy', code=t_code, shares=plan.shares, framework=spec.framework)])
                    row = entry | _evaluate_ruling(plan.adjudication, cards, kind='sell_then_buy')
                    if compare_alt and previous is not None:
                        row['vs_previous'] = _compare_against_previous(
                            plan.adjudication, cards, previous, prev_eval_cache=prev_eval_cache,
                        )
                    sell_then_buy.append(row)
                if not best_shares and blocked is not None:
                    blocked_buys.append(dict(kind='sell_then_buy', sell_code=h_code, buy_code=t_code, **blocked))
        for plans in (cash_buys, sell_then_buy):
            plans.sort(key=lambda item: (item['expected_net_diff_yuan'] is not None, item['expected_net_diff_yuan'] or 0.0), reverse=True)

    keep_plan: dict[str, Any] = _keep_plan(snapshot)
    if previous is not None:
        keep_adj = keep_adjudication if keep_adjudication is not None else _adjudicate(snapshot, parameters, [])
        keep_plan['vs_previous'] = _compare_against_previous(keep_adj, cards, previous, prev_eval_cache=prev_eval_cache)
    return dict(basis=_basis(parameters) | dict(assumptions=COMPARISON_ASSUMPTIONS), keep=keep_plan,
                buy_policy_status=buy_policy_status, cash_buys=cash_buys, sell_to_cash=sell_to_cash,
                sell_then_buy=sell_then_buy, blocked_buys=blocked_buys)


def _model_switch(plan: dict[str, Any], holdings: Mapping[str, Any]) -> dict[str, Any]:
    # Keep every size. Opening legs carry a framework; incomparable plans need their full explanation.
    if plan['buy_code'] not in holdings or not plan['comparable'] or plan['benchmark_delta_yuan']:
        return plan
    # Shared assumptions already appear in comparisons.basis; evaluate_legs retains the breakdown.
    summary = {key: value for key, value in plan.items() if key not in {
        'kind', 'legs', 'fees_yuan', 'slippage_yuan', 'annual_pre_cost_diff_yuan', 'annual_net_diff_first_year_yuan',
        'expected_pre_cost_diff_yuan', 'expected_net_annualized_yuan', 'benchmark_delta_yuan',
        'benchmark_breakeven_annual_return',
    }}
    summary['unknowns'] = [note for note in plan['unknowns'] if note not in (_CASH_NOTE, _EXECUTION_NOTE)]
    return summary


def for_model(material: dict[str, Any]) -> dict[str, Any]:
    """Keep audit evidence on the host. A near miss needs its blockers, not a trade plan."""
    snapshot = material['snapshot']
    closes = snapshot['candidate_closes']
    candidates = []
    for item in material['candidates']:
        code = item['code']
        if item['ready']:
            candidates.append({k: v for k, v in item.items() if k != 'period_cards'})
            continue
        thresholds = item['thresholds']
        if not thresholds or not stance.within_distance(closes.get(code), thresholds[0], ready_set.RERUN_DISTANCE):
            continue
        actions = [card['stance_action'] for card in item['period_cards']]
        watch = dict(code=code, name=item['name'], ready=False, thresholds=thresholds,
                     confirmation=item['confirmation'], stance_actions=actions)
        if 'check_path' in item:
            watch['check_path'] = item['check_path']
        candidates.append(watch)

    def priority(item: dict[str, Any]) -> tuple[int, float, str]:
        code = item['code']
        if item['ready']:
            expected = item['card'].get('expected_return')
            return (0, -expected if expected is not None else float('inf'), code)
        limits = item['thresholds']
        veto = any(action not in ('等价格', '现在分批') for action in item['stance_actions'])
        limit = min(limits) if item['confirmation'] == '已独立二检' and None not in limits else limits[0]
        return (2 if veto or None in limits else 1, float(closes[code]) / limit, code)

    candidates.sort(key=priority)
    visible = {item['code']: closes[item['code']] for item in candidates}
    projected = material | dict(candidates=candidates, snapshot=snapshot | dict(candidate_closes=visible))
    if (plans := material.get('comparisons')) and plans.get('sell_then_buy'):
        projected['comparisons'] = plans | dict(sell_then_buy=[
            _model_switch(plan, snapshot['holdings']) for plan in plans['sell_then_buy']
        ])
    return projected


def candidate_evidence(
    full_material: Mapping[str, Any],
    visible_codes: Iterable[str],
) -> tuple[capital_recommendations.CandidateEvidence, ...]:
    """Freeze host facts in the order the model saw the candidates."""
    full_by_code = {c['code']: c for c in full_material.get('candidates', ())}
    plans = full_material.get('comparisons') or {}
    policy_status = plans.get('buy_policy_status') or {}
    executable_codes = (
        {p['code'] for p in plans.get('cash_buys', ())}
        | {p['buy_code'] for p in plans.get('sell_then_buy', ())}
    )
    blocked_reasons: dict[str, str] = {}
    for block in plans.get('blocked_buys', ()):
        code = block.get('code')
        if isinstance(code, str) and code not in blocked_reasons:
            blocked_reasons[code] = block['reason_code']

    evidence: list[capital_recommendations.CandidateEvidence] = []
    for code in visible_codes:
        item = full_by_code[code]
        actions = [card['stance_action'] for card in item['period_cards']]

        if not item['ready']:
            trial, blocker_code = 'not_ready', None
        elif policy_status.get('allowed') is False:
            trial, blocker_code = 'policy_halted', policy_status.get('reason_code')
        elif 'opening' in item and item['opening']['framework'] is None:
            trial, blocker_code = 'framework_unconfirmed', None
        elif code in executable_codes:
            trial, blocker_code = 'executable', None
        elif code in blocked_reasons:
            trial, blocker_code = 'blocked', blocked_reasons[code]
        else:
            trial, blocker_code = 'not_evaluated', None

        evidence.append(capital_recommendations.CandidateEvidence.model_validate(dict(
            code=code,
            name=item['name'],
            ready=item['ready'],
            thresholds=list(item['thresholds']),
            stance_actions=actions,
            confirmation=item['confirmation'],
            trial=trial,
            blocker_code=blocker_code,
        )))
    return tuple(evidence)


def _normalize_thresholds(values: Sequence[float | None]) -> list[float | None]:
    return [None if v is None else float(v) for v in values]


def _prior_report_index(conn: sqlite3.Connection, ids: Sequence[int] | None) -> dict[str, list[int]] | None:
    if ids is None:
        return None
    unique_ids = list(dict.fromkeys(int(item) for item in ids))
    if not unique_ids:
        return {}
    placeholders = ','.join('?' for _ in unique_ids)
    rows = conn.execute(
        f'SELECT id, company_key FROM reports WHERE id IN ({placeholders})',
        unique_ids,
    ).fetchall()
    if len(rows) != len(unique_ids):
        return None
    company_by_id = {int(row['id']): str(row['company_key']) for row in rows}
    by_code: dict[str, list[int]] = defaultdict(list)
    for rid in unique_ids:
        by_code[company_by_id[rid]].append(rid)
    return dict(by_code)


def _thresholds_from_bodies(
    report_ids: Sequence[int],
    bodies_by_id: Mapping[int, report.Report],
    day: date,
    *,
    held: bool,
) -> list[float | None]:
    thresholds: list[float | None] = []
    for rid in report_ids:
        body = bodies_by_id[rid]
        if body['stance_calc'] is None:
            thresholds.append(None)
            continue
        if held and (body['stance_calc'] or {}).get('action') not in ('等价格', '现在分批'):
            thresholds.append(None)
            continue
        value = stance.card_threshold(dict(body), day)
        thresholds.append(None if value is None else float(value))
    return thresholds


def _scan_covered_codes(
    scan_rows: Sequence[Mapping[str, Any]],
    target_codes: set[str],
    prior_as_of: datetime,
    current_as_of: datetime,
) -> set[str]:
    """Codes covered by a done scan in (prior_as_of, current_as_of] with no subsequent failure/gap up to current_as_of."""
    covered: set[str] = set()
    if not target_codes:
        return covered
    for row in scan_rows:
        if row['status'] not in ('done', 'failed') or not row.get('finished_at'):
            continue
        finished = research_queries.aware_shanghai(row['finished_at'])
        if finished > current_as_of:
            continue
        summary = row.get('summary') or {}
        issues = (
            {f['code'] for f in (summary.get('failures') or ()) if f.get('stage') == 'announcements' and f.get('code')}
            | {f['code'] for f in (summary.get('check_failures') or ()) if f.get('code')}
            | {g['code'] for g in (summary.get('coverage_gaps') or ()) if g.get('code')}
        ) & target_codes
        covered.difference_update(issues)
        if row['status'] == 'done' and row.get('started_at'):
            started = research_queries.aware_shanghai(row['started_at'])
            if prior_as_of < started <= finished <= current_as_of:
                if 'announcements_succeeded' in summary:
                    succeeded = set(summary['announcements_succeeded'])
                else:
                    succeeded = {item['code'] for item in (summary.get('scope') or ()) if item.get('code')}
                covered |= (succeeded & target_codes) - issues
    return covered


def _return_effect(before: tuple[report.Report, Decimal], now: tuple[report.Report, Decimal],
                   close_day: date) -> dict[str, float] | None:
    """The expected annual return each card gives at its own close, on one day so elapsed time is not a change."""
    old, new = [
        (valuation.at(dict(calc), price, close_day.isoformat())['v2'] or {}).get('annual_return')
        if (calc := body['valuation_calc']) is not None else None
        for body, price in (before, now)]
    return dict(before=old, now=new) if old is not None and new is not None else None


def _prior_evidence_changes(
    conn: sqlite3.Connection,
    snapshot: capital_snapshot.FrozenSnapshot,
    prior_snapshot: Mapping[str, Any],
    prior_legs: Sequence[capital_recommendations.ExecutableLeg],
    *,
    held: Mapping[str, dict[str, Any] | None],
    candidates: Sequence[dict[str, Any]],
    current_report_ids_by_code: Mapping[str, list[int]],
    scan_rows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    subjects = snapshot.holdings.keys() | set(snapshot.ready_codes) | {leg.code for leg in prior_legs}
    compared_codes = sorted(subjects - {BENCHMARK})
    if not compared_codes:
        return []
    prior_holdings = prior_snapshot.get('holdings') or {}
    prior_closes = prior_snapshot.get('candidate_closes') or {}
    prior_refs = prior_snapshot.get('evidence_refs') or {}
    prior_evidence_by_code = {
        item['code']: item for item in (prior_snapshot.get('candidate_evidence') or ())
        if isinstance(item, Mapping) and 'code' in item
    }
    prior_as_of = research_queries.aware_shanghai(prior_snapshot['as_of'])
    current_as_of = research_queries.aware_shanghai(snapshot.as_of.isoformat())
    cand_by_code = {item['code']: item for item in candidates}

    holding_index = _prior_report_index(conn, prior_refs.get('report_ids'))
    candidate_index = _prior_report_index(conn, prior_refs.get('candidate_report_ids'))
    prior_addable = set(prior_snapshot.get('addable_codes') or ())
    prior_ready = set(prior_snapshot.get('ready_codes') or ())

    needed_report_ids: set[int] = set()
    for code in compared_codes:
        was_held = code in prior_holdings
        index = holding_index if was_held else candidate_index
        if index is None:
            continue
        code_ids = index.get(code)
        if not code_ids:
            continue
        needed_report_ids.update((code_ids[0], *current_report_ids_by_code[code][:1]))
        if (was_held and code in prior_addable) or (not was_held and code not in prior_evidence_by_code and code in prior_ready):
            needed_report_ids.update(code_ids)

    report_bodies_by_id: dict[int, report.Report] = {}
    if needed_report_ids:
        sorted_ids = sorted(needed_report_ids)
        placeholders = ','.join('?' for _ in sorted_ids)
        fields = ('verdict', 'stance_calc', 'valuation_calc')
        fields_sql = research_queries.report_fields_sql(fields, column='body')
        report_bodies_by_id = {
            int(r['id']): report.load_report_body(r['body'], fields=fields)
            for r in conn.execute(f'SELECT id, {fields_sql} AS body FROM reports WHERE id IN ({placeholders})', sorted_ids)
        }

    latest_ids = [ids[0] for code in compared_codes if (ids := current_report_ids_by_code[code])]
    published_since = {
        row['id'] for row in conn.execute(
            f"SELECT id, created_at FROM reports WHERE id IN ({','.join('?' for _ in latest_ids)})", latest_ids)
        if research_queries.aware_shanghai(row['created_at']) > prior_as_of
    }

    code_placeholders = ','.join('?' for _ in compared_codes)
    since_day = (prior_as_of - timedelta(days=1)).date().isoformat()
    events_by_code: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in conn.execute(
        f'SELECT company_key, kind, title, announced, detected_at FROM scan_events '
        f'WHERE company_key IN ({code_placeholders}) AND detected_at >= ? ORDER BY id',
        (*compared_codes, since_day),
    ):
        if prior_as_of < research_queries.aware_shanghai(row['detected_at']) <= current_as_of:
            events_by_code[row['company_key']].append(dict(kind=row['kind'], title=row['title'], announced=row['announced']))
    checks_by_code: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in conn.execute(
        f'SELECT company_key, kind, metric, outcome, announced, checked_at FROM disclosure_checks '
        f'WHERE company_key IN ({code_placeholders}) AND checked_at >= ? ORDER BY id',
        (*compared_codes, since_day),
    ):
        if prior_as_of < research_queries.aware_shanghai(row['checked_at']) <= current_as_of:
            checks_by_code[row['company_key']].append(dict(kind=row['kind'], metric=row['metric'],
                                                          outcome=row['outcome'], announced=row['announced']))

    need_coverage_codes = {code for code in compared_codes if not events_by_code[code] and not checks_by_code[code]}
    scan_covered = _scan_covered_codes(scan_rows, need_coverage_codes, prior_as_of, current_as_of)

    changes: list[dict[str, Any]] = []
    for code in compared_codes:
        was_held = code in prior_holdings
        now_held = code in snapshot.holdings
        prev_close = valuation.finite_number(prior_holdings[code].get('close') if was_held else prior_closes.get(code))
        cur_close = snapshot.holdings[code].close if now_held else snapshot.candidate_closes.get(code)
        close_changed = (prev_close != cur_close) if (prev_close is not None and cur_close is not None) else None
        close_change_pct = (
            float(round((cur_close / prev_close - 1) * 100, 2))
            if (prev_close is not None and cur_close is not None and prev_close > 0)
            else None
        )

        index = holding_index if was_held else candidate_index
        current_ids = current_report_ids_by_code[code]
        if index is None:
            previous_report_ids: list[int] | None = None
            report_changed: bool | None = None
        else:
            previous_report_ids = list(index.get(code, ()))
            # A holding freezes one card and a candidate may freeze two, so a role change compares only the latest.
            compared = 1 if was_held != now_held else None
            report_changed = previous_report_ids[:compared] != current_ids[:compared]

        return_effect = verdict_change = None
        if previous_report_ids and current_ids and (not now_held or (held.get(code) or {}).get('card_status') == '有效'):
            old, new = report_bodies_by_id[previous_report_ids[0]], report_bodies_by_id[current_ids[0]]
            if (before := old.get('verdict')) != (after := new.get('verdict')):
                verdict_change = dict(before=before, now=after)
            if prev_close is not None and cur_close is not None:
                return_effect = _return_effect((old, prev_close), (new, cur_close), snapshot.close_day)

        previous_thresholds: list[float | None] | None
        current_thresholds: list[float | None] | None
        if was_held:
            qualification_before = (code in prior_snapshot['addable_codes']) if 'addable_codes' in prior_snapshot else None
            qualification_now: bool | None = code in snapshot.addable_codes if now_held else None
            if code in prior_addable and previous_report_ids and all(rid in report_bodies_by_id for rid in previous_report_ids):
                previous_thresholds = _thresholds_from_bodies(
                    previous_report_ids, report_bodies_by_id, prior_as_of.date(), held=True,
                )
            else:
                previous_thresholds = None
            held_summary = held.get(code)
            current_thresholds = (
                [None if held_summary.get('add_threshold') is None else float(held_summary['add_threshold'])]
                if held_summary is not None else None
            )
        else:
            qualification_before = (code in prior_snapshot['ready_codes']) if 'ready_codes' in prior_snapshot else None
            qualification_now = code in snapshot.ready_codes if not now_held else None
            if prior_evidence_by_code.get(code, {}).get('thresholds') is not None:
                previous_thresholds = _normalize_thresholds(prior_evidence_by_code[code]['thresholds'])
            elif code in prior_ready and previous_report_ids and all(rid in report_bodies_by_id for rid in previous_report_ids):
                previous_thresholds = _thresholds_from_bodies(
                    previous_report_ids, report_bodies_by_id, prior_as_of.date(), held=False,
                )
            else:
                previous_thresholds = None
            current_thresholds = (
                _normalize_thresholds(cand_by_code[code]['thresholds']) if code in cand_by_code else None
            )

        threshold_changed: bool | None
        if previous_thresholds is None or current_thresholds is None:
            threshold_changed = None
        else:
            threshold_changed = (
                [None if v is None else round(v, 4) for v in previous_thresholds]
                != [None if v is None else round(v, 4) for v in current_thresholds]
            )

        new_events = events_by_code[code]
        new_checks = checks_by_code[code]
        disclosure_status: Literal['changed', 'no_recorded_events', 'unknown']
        if new_events or new_checks:
            disclosure_status = 'changed'
        elif code in scan_covered:
            disclosure_status = 'no_recorded_events'
        else:
            disclosure_status = 'unknown'

        changes.append(dict(
            code=code,
            role='holding' if was_held else 'candidate',
            previous_close=None if prev_close is None else float(prev_close),
            current_close=None if cur_close is None else float(cur_close),
            close_changed=close_changed,
            close_change_pct=close_change_pct,
            previous_report_ids=previous_report_ids,
            current_report_ids=current_ids,
            return_effect=return_effect,
            verdict_change=verdict_change,
            report_changed=report_changed,
            new_report=bool(current_ids and current_ids[0] in published_since),
            previous_thresholds=previous_thresholds,
            current_thresholds=current_thresholds,
            threshold_changed=threshold_changed,
            qualification_before=qualification_before,
            qualification_now=qualification_now,
            disclosure_status=disclosure_status,
            new_scan_events=new_events,
            new_disclosure_checks=new_checks,
        ))
    return changes


def _citable_evidence(
    snapshot: Snapshot, prior_snapshot: Mapping[str, Any] | None, changes: Sequence[dict[str, Any]],
) -> tuple[DecisionEvidence, ...]:
    # A snapshot without review items never showed them to that decision, so each one is still new to it.
    keys = {tuple(item['dedup_key']) for item in (prior_snapshot or {}).get('review_items', ())}
    evidence = []
    for item in snapshot.review_items or ():
        if item.citable:
            # A standing second-stop breach may always justify a sale, even after an earlier deferral.
            is_new = item.reason_code == 'price_stop_2' or item.dedup_key not in keys
            evidence.append(DecisionEvidence(item.id, item.code, item.text, is_new))

    outcomes = {'inside': '区间内', 'deviated': '偏离', 'met': '已达到', 'missed': '未达到', 'undetermined': '未定'}
    number = 0
    for row in changes:
        texts = []
        previous_ids, current = row['previous_report_ids'], row['current_report_ids']
        new_report = row['new_report'] and previous_ids is not None and current[0] not in previous_ids
        source = f'新正式报告 #{current[0]}' if new_report else '同一张估值卡'
        # Reruns of the same material drift, so a new report counts only when it moves the verdict or the return.
        if new_report and not previous_ids:
            texts.append(f'首份正式报告 #{current[0]}')
        if new_report and (change := row['verdict_change']):
            texts.append(f"{source}，结论从“{change['before']}”变为“{change['now']}”")
        for event in row['new_scan_events']:
            texts.append(f"{event['announced']} 披露《{event['title']}》")
        for check in row['new_disclosure_checks']:
            result = outcomes.get(check['outcome'], check['outcome'])
            texts.append(f"{check['announced']} 披露核对，{check['metric']} {result}")
        before, now = row['qualification_before'], row['qualification_now']
        if before is not None and now is not None and before != now:
            action = '加仓' if row['role'] == 'holding' else '开仓'
            texts.append(f"{action}资格由未就绪转为就绪" if now else f"{action}资格由就绪转为未就绪")
        if effect := row['return_effect']:
            old, new = Decimal(str(effect['before'])), Decimal(str(effect['now']))
            if abs(new - old) >= valuation.RETURN_DRIFT:
                texts.append(f"{source}，收盘价从 {row['previous_close']} 变为 {row['current_close']} 元，期望年化从 {old:.2%} 变为 {new:.2%}")
        for text in texts:
            number += 1
            evidence.append(DecisionEvidence(f'E{number}', row['code'], text, True))
    return tuple(evidence)


def _evaluate_previous_change(
    snapshot: Snapshot,
    parameters: dict[str, Any],
    found: Mapping[str, Any],
    *,
    candidates: Sequence[dict[str, Any]],
    cards: Mapping[str, dict[str, Any] | None],
    frameworks: Mapping[str, str | None],
) -> tuple[dict[str, Any], PriorPlanContext]:
    prior_record = found['record']
    prior_legs: Sequence[capital_recommendations.ExecutableLeg] = found['legs']
    candidate_codes = {c['code'] for c in candidates}
    today_str = snapshot.as_of.date().isoformat()
    blockers: list[dict[str, Any]] = []
    for leg in prior_legs:
        if leg.valid_until <= today_str:
            blockers.append(dict(
                code=leg.code,
                side=leg.side,
                shares=leg.shares,
                reason_code='expired',
                detail=f'{leg.code} 原交易腿有效期 {leg.valid_until} 已不晚于今日 {today_str}',
            ))

    ineligible = False
    for leg in prior_legs:
        proposed_leg = capital_recommendations.ProposedLeg(
            side=leg.side, code=leg.code, shares=leg.shares, framework=leg.framework,
        )
        try:
            capital_recommendations.validate_legs(
                [proposed_leg],
                held=snapshot.holdings.keys(),
                candidate_codes=candidate_codes,
                ready_codes=snapshot.ready_codes,
                addable_codes=snapshot.addable_codes,
                frameworks=frameworks,
                path_prefix='previous_legs',
            )
        except capital_recommendations.ProposalError as exc:
            ineligible = True
            blockers.append(dict(
                code=leg.code,
                side=leg.side,
                shares=leg.shares,
                reason_code='ineligible',
                detail=str(exc),
            ))

    prior_adj: portfolio_scenario.Adjudication | None = None
    if not ineligible:
        policy_legs = [portfolio_scenario.Leg(leg.side, leg.code, leg.shares, leg.framework) for leg in prior_legs]
        prior_adj = _adjudicate(snapshot, parameters, policy_legs)
        for leg in prior_adj.legs:
            if leg.status != 'executable' or leg.executed_shares != leg.requested_shares:
                blockers.append(dict(
                    code=leg.code,
                    side=leg.side,
                    shares=leg.requested_shares,
                    reason_code=leg.reason_code or 'adjusted',
                    detail=leg.detail or f"{leg.code} 原股数 {leg.requested_shares} 今日无法全额执行",
                ))

    feasible = not blockers
    if feasible and prior_adj is not None:
        today_plan: dict[str, Any] | None = valuation.json_numbers(
            _evaluate_ruling(prior_adj, cards, kind=_plan_kind(prior_adj))
        )
        context = PriorPlanContext(
            recommendation_id=int(found['recommendation_id']),
            close_day=found['close_day'],
            feasible=True,
            blockers=(),
            net_mv=_net_stock_mv(prior_adj),
            known_cost=_known_cost(prior_adj),
        )
    else:
        today_plan = None
        context = PriorPlanContext(
            recommendation_id=int(found['recommendation_id']),
            close_day=found['close_day'],
            feasible=False,
            blockers=tuple(blockers),
        )

    prior_cmp = (prior_record['ruling'].get('comparison') or {}).get('proposed')
    historical = prior_cmp if prior_cmp is not None else {}
    original_day = dict(
        comparable=bool(historical.get('comparable')),
        horizon_years=historical.get('horizon_years'),
        expected_net_diff_yuan=historical.get('expected_net_diff_yuan'),
        conservative_net_diff_yuan=historical.get('conservative_net_diff_yuan'),
        known_cost_yuan=historical.get('known_cost_yuan'),
        drift_3pp_yuan=historical.get('drift_3pp_yuan'),
        tradeoff=historical.get('tradeoff'),
        note=('旧建议未冻结当年方案对照估值，仅单列可还原交易腿，不作跨期数值相减' if prior_cmp is None
              else '原建议生成日快照口径，仅作历史背景参考，不得与今日估值直接相减'),
    )
    legs_payload = [
        dict(
            index=leg.index,
            change=leg.change,
            side=leg.side,
            code=leg.code,
            shares=leg.shares,
            valid_until=leg.valid_until,
        ) | ({'framework': leg.framework} if leg.side == 'buy' and leg.framework is not None else {})
        for leg in prior_legs
    ]
    payload = dict(
        recommendation_id=found['recommendation_id'],
        close_day=found['close_day'],
        ledger_status=found['ledger_status'],
        net_shares=found['net_shares'],
        valid_until=found['valid_until'],
        legs=legs_payload,
        original_day=original_day,
        today_reevaluation=dict(feasible=feasible, blockers=blockers, plan=today_plan),
    )
    return valuation.json_numbers(payload), context


def prepare_session(
    conn: sqlite3.Connection,
) -> tuple[capital_snapshot.FrozenSnapshot, dict[str, Any], dict[str, Any], PriorPlanContext | None]:
    codes = research_queries.blind_card_codes(conn)
    snapshot = capital_snapshot.freeze(conn, candidate_codes=tuple(codes))
    with db.transaction(conn, immediate=False):
        parameters = capital_snapshot.decision_parameters(conn, snapshot)
        evidence_as_of = datetime.fromisoformat(db.now())
        if evidence_as_of.date() != snapshot.as_of.date():
            raise ValueError('冻结资金快照期间跨越自然日，已中止')
        if evidence_as_of > snapshot.as_of:
            snapshot = replace(snapshot, as_of=evidence_as_of)
        history = research_queries.ScanHistory(conn)
        close_day = snapshot.close_day.isoformat()
        closes = snapshot.candidate_closes | {code: h.close for code, h in snapshot.holdings.items()}
        # Only frozen closes: an older scan close would present stale returns as current.
        history.closes = {code: dict(last_close=float(close), last_close_date=close_day) for code, close in closes.items()}
        held_cards = {c: research_queries.card_or_none(conn, c, history=history) for c in sorted(snapshot.holdings)}
        held = {c: _summary(conn, card, held_shares=snapshot.holdings[c].shares) for c, card in held_cards.items()}
        current_adj = _adjudicate(snapshot, parameters, [])
        for code, summary in held.items():
            card = held_cards[code]
            if summary is not None and card is not None:
                threshold = _add_threshold(card, snapshot.as_of.date())
                summary |= dict(add_threshold=threshold, add_ready=threshold is not None and stance.within_distance(
                    snapshot.holdings[code].close, threshold, Decimal(0)))
        holding_report_ids = [card['report_id'] for card in held_cards.values() if card is not None]
        current_report_ids_by_code: dict[str, list[int]] = {
            c: [card['report_id']] if card is not None else []
            for c, card in held_cards.items()
        }
        candidates: list[dict[str, Any]] = []
        report_ids: list[int] = []
        active = research_queries.active_research_codes(conn)
        now = snapshot.as_of.isoformat()
        for code in codes:
            if code in held or not boards.advisable(code, parameters.get('untradable_boards')):
                continue
            card = research_queries.card_or_none(conn, code, history=history)
            if card is None or card['status'] != '有效':
                continue
            evidence = ready_set.period_evidence(conn, card, snapshot.as_of.date())
            thresholds = [c['threshold'] for c in evidence.cards]
            close = snapshot.candidate_closes.get(code)
            ready = evidence.is_ready(close)
            candidate: dict[str, Any] = dict(code=code, name=card['name'], ready=ready, thresholds=thresholds,
                                             confirmation=evidence.status, period_cards=evidence.cards)
            if evidence.needs_check(close):
                if code in active:
                    candidate['check_path'] = '研究在途'
                elif evidence.auto_check_key(conn, code, now):
                    candidate['check_path'] = '可自动二检'
                else:
                    candidate['check_path'] = '需逐股确认'
            if close is not None:
                candidate['opening'] = _opening(code, close, snapshot.candidate_industries.get(code),
                                                snapshot.total_assets, parameters, ready=ready)
            if ready:
                assert close is not None
                card_summary = _summary(conn, card)
                assert card_summary is not None
                candidate['card'] = card_summary
                opening = candidate['opening']
                if (ref := card_summary.get('add_trigger_reference')) and opening['framework'] is not None:
                    first, maximum = _opening_tranche_reference(
                        snapshot, parameters, code, close, opening['framework'], current_adj.total_stop_risk)
                    ref.update(first_tranche_shares=first, risk_budget_max_shares=maximum)
                if reason := research_cards._opportunity(research_cards._row(code, card), snapshot.as_of.date()):
                    candidate['reason'] = reason
            candidates.append(candidate)
            cand_ids = [c['report_id'] for c in evidence.cards] or [card['report_id']]
            current_report_ids_by_code[code] = cand_ids
            report_ids.extend(cand_ids)
        selected = {c['code'] for c in candidates}
        snapshot = replace(snapshot, ready_codes=tuple(c['code'] for c in candidates if c['ready']),
                           addable_codes=tuple(code for code, summary in held.items() if summary and summary['add_ready']),
                           candidate_closes={c: v for c, v in snapshot.candidate_closes.items() if c in selected},
                           evidence_refs=snapshot.evidence_refs | dict(report_ids=holding_report_ids,
                               candidate_report_ids=report_ids))
        current = _rule_adjudication(snapshot, parameters, current_adj)
        position_references = dict(portfolio_risk_pct=round(current['total_stop_risk_pct'], 2),
            reference_reductions=current['reductions'], note='现有持仓仓位与止损预算超限仅作参考，不强迫卖出；但若要新增买入，须先满足政策止损风险上限且未触发停买线。')
        found_previous = capital_recommendations.previous_recommendation(
            conn, snapshot.account_scope, snapshot, before_close_day=close_day, account_id=snapshot.watermarks['account_id'],
        )
        previous_change_payload: dict[str, Any] | None = None
        prior_context: PriorPlanContext | None = None
        changes = []
        prior_snapshot = None
        if found_previous is not None:
            assert snapshot.account_scope is not None
            baseline = capital_recommendations.plan_baseline(
                conn, snapshot.account_scope, snapshot, found_previous, account_id=snapshot.watermarks['account_id'])
            prior_snapshot = baseline['record']['snapshot']
            same_ledger = found_previous['same_book'] and found_previous['ledger_status'] == 'no_postings'
            if found_previous['same_book'] and found_previous['ledger_status'] == 'unknown':
                same_ledger = None
            snapshot = replace(snapshot, previous_decision=PreviousDecision(
                found_previous['recommendation_id'], found_previous['close_day'], found_previous['decision'],
                found_previous['net_shares'], same_ledger, baseline['close_day'],
                'citable_evidence' in prior_snapshot))
            for prev_leg in found_previous['legs']:
                if prev_leg.code != BENCHMARK and prev_leg.code not in current_report_ids_by_code:
                    extra_card = research_queries.card_or_none(conn, prev_leg.code, history=history)
                    current_report_ids_by_code[prev_leg.code] = [extra_card['report_id']] if extra_card is not None else []
            changes = _prior_evidence_changes(
                conn, snapshot, prior_snapshot, found_previous['legs'], held=held, candidates=candidates,
                current_report_ids_by_code=current_report_ids_by_code, scan_rows=history.rows,
            )
        snapshot = replace(snapshot, citable_evidence=_citable_evidence(snapshot, prior_snapshot, changes))
        public = capital_recommendations.SNAPSHOT.dump_python(snapshot, mode='json', include={
            'as_of', 'cash', 'total_assets', 'holdings', 'candidate_closes', 'pool_high_water', 'pool_drawdown',
            'review_items', 'citable_evidence', 'previous_decision'})
        if found_previous and found_previous['same_book'] and found_previous['legs']:
            all_cards = dict(held) | {c['code']: c['card'] for c in candidates if c['ready']}
            frameworks = {c['code']: c['opening']['framework'] for c in candidates if 'opening' in c}
            previous_change_payload, prior_context = _evaluate_previous_change(
                snapshot, parameters, found_previous, candidates=candidates, cards=all_cards, frameworks=frameworks,
            )
        comparisons = _material_comparisons(
            snapshot, parameters, held, candidates, previous=prior_context, keep_adjudication=current_adj,
        )
        policy_constraints = dict(untradable_boards=parameters.get('untradable_boards', []), slippage_bps=parameters['slippage_bps'],
            drawdown_halt_amount=parameters['drawdown_halt_amount'], drawdown_halted=not comparisons['buy_policy_status']['allowed'],
            max_position_risk_pct=parameters['max_position_risk_pct'], max_portfolio_risk_pct=parameters['max_portfolio_risk_pct'],
            off_account_strategy_cash=parameters.get('off_account_strategy_cash', 0),
            note='原冻结政策硬约束：达到停买线禁止新增买入腿；新买入腿须满足单股与组合止损风险上限、可用现金、板块与开盘框架；'
                 '持仓加仓限 holding_cards 中 add_ready=true（收盘价不高于有效盲研卡买入门槛 add_threshold）。'
                 'add_trigger_reference 是首批与后续披露参考，不改变硬裁决。')
        material: dict[str, Any] = dict(close_day=close_day, snapshot=public, csi800_total_return_pct=snapshot.csi800_total_return_pct,
                        market_breadth=snapshot.market_breadth,
                        policy_constraints=policy_constraints,
                        position_references=position_references,
                        holding_names=snapshot.holding_names,
                        holding_cards=held, monitor=_monitor(snapshot.monitor),
                        candidates=candidates,
                        comparisons=comparisons)
        if prior_snapshot is not None:
            material['evidence_changes'] = changes
        if previous_change_payload is not None:
            material['previous_change'] = previous_change_payload
        return snapshot, parameters, material, prior_context
