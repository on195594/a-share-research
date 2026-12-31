"""Freeze the decision author's evidence and the host's corresponding feasibility inputs."""
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
import sqlite3
from typing import Any, Literal

from a_share_research import (capital_execution, capital_recommendations, capital_snapshot, cycle_review, db, market,
                              ready_set, report, research_queries, reviewing, stance, valuation)
from a_share_research.account import ledger
from a_share_research.capital_recommendations import Snapshot
from a_share_research.core import boards
from a_share_research.policy import domain, models, portfolio_scenario, registry, research_cards, risk
from a_share_research.policy.domain import BENCHMARK

PlanKind = Literal['keep', 'cash_buy', 'sell_to_cash', 'sell_then_buy']

_CASH_NOTE = '现金变动按零息（0%）作基准，活期实际收益未知'
_EXECUTION_NOTE = '按冻结收盘价与政策滑点估算，次日开盘价偏离、冲击成本与停牌/涨跌停风险未知；预期收益来自情景测算，非收益承诺'


def _compound_gain(mv: Decimal, rate: Decimal, horizon: Decimal) -> Decimal:
    base = max(Decimal(0), Decimal(1) + rate)
    if base == 0:
        return -mv
    with localcontext() as ctx:
        ctx.prec = 40
        return mv * (base ** horizon - Decimal(1))


def _benchmark_breakeven_annual_return(expected_net_diff: Decimal, benchmark_mv: Decimal, horizon: Decimal) -> Decimal:
    """Annualized benchmark return over ``horizon`` at which the plan matches keeping.

    A plan that releases the sleeve wins below this rate, one that adds to it wins above.
    It stops at -100%: past that no sleeve return changes the outcome, so adding always wins and releasing never does.
    """
    growth = max(Decimal(0), 1 - expected_net_diff / benchmark_mv)
    return growth ** (1 / horizon) - 1


_RETURNS = ('expected', 'conservative', 'neutral', 'optimistic')
_NET_FIELDS = tuple(f'{name}_net_diff_yuan' for name in _RETURNS)
_GAIN_FIELDS = (*_NET_FIELDS, 'annual_pre_cost_diff_yuan', 'annual_net_diff_first_year_yuan',
                'expected_pre_cost_diff_yuan', 'expected_net_annualized_yuan', 'drift_3pp_yuan')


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


def _net_outcomes(net_mv: Mapping[str, Decimal], cards: Mapping[str, Mapping[str, Any]],
                  horizon: Decimal, cost: Decimal) -> dict[str, Decimal | None]:
    """Signed changes in value vs holding, all at one horizon; charge original fills once."""
    outcomes: dict[str, Decimal | None] = {}
    for name, key in zip(_RETURNS, _NET_FIELDS, strict=True):
        gain = Decimal(0)
        for code, mv in net_mv.items():
            rate = cards[code].get(f'{name}_return')
            if rate is None:
                outcomes[key] = None
                break
            gain += _compound_gain(mv, Decimal(str(rate)), horizon)
        else:
            outcomes[key] = gain - cost
    return outcomes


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
    # The sleeve is counted at 0%, so an amount that moves it cannot say whether the plan is worth it.
    if expected is None or plan.get('benchmark_delta_yuan'):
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
        return _classified(base | dict.fromkeys(_GAIN_FIELDS, 0.0) | dict.fromkeys(_NET_FIELDS, cost) | dict(
            comparable=True, horizon_years=horizon, annual_net_diff_first_year_yuan=cost,
            expected_net_annualized_yuan=None, benchmark_breakeven_annual_return=None, unknowns=unknowns))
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

    outcomes = _net_outcomes(net_mv, valid_cards, horizon, known_cost)
    expected_net_diff = outcomes['expected_net_diff_yuan']
    assert expected_net_diff is not None  # _valid_valuation_cards requires an expected return.
    rounded = {key: None if value is None else _rounded(value) for key, value in outcomes.items()}

    drift_3pp_yuan = _drift_3pp(net_mv, valid_cards, horizon)
    breakeven = _benchmark_breakeven_annual_return(expected_net_diff, benchmark_mv, horizon) if benchmark_mv else None

    return _classified(base | rounded | dict(
        comparable=True, horizon_years=_rounded(horizon), annual_pre_cost_diff_yuan=_rounded(annual_pre_cost_diff),
        annual_net_diff_first_year_yuan=_rounded(annual_net_diff_first_year),
        expected_pre_cost_diff_yuan=_rounded(expected_net_diff + known_cost),
        expected_net_annualized_yuan=_rounded(expected_net_diff / horizon),
        drift_3pp_yuan=_rounded(drift_3pp_yuan),
        benchmark_breakeven_annual_return=None if breakeven is None else float(round(breakeven, 4)),
        unknowns=unknowns))


def _market_exposure(snapshot: Snapshot, parameters: Mapping[str, Any],
                     plan: portfolio_scenario.Adjudication) -> dict[str, float | None]:
    """How much of the account moves with the market, and the even fall in it that stops all buying.

    Stop risk counts the benchmark sleeve at zero, so moving cash into it would otherwise look free.
    """
    invested = plan.total_assets_after - plan.cash_after
    drawdown = snapshot.pool_drawdown + snapshot.total_assets - plan.total_assets_after
    room = max(Decimal(0), Decimal(str(parameters['drawdown_halt_amount'])) - drawdown)
    return dict(market_exposure_pct=_rounded(invested * 100 / plan.total_assets_after),
                fall_to_halt_pct=_rounded(room * 100 / invested) if room < invested else None)


def _keep_plan(snapshot: Snapshot, exposure: dict[str, float | None]) -> dict[str, Any]:
    return _classified(dict.fromkeys(_NET_FIELDS, 0.0) | dict(
        **exposure, cash_yuan=_rounded(snapshot.cash), total_assets_yuan=_rounded(snapshot.total_assets),
        known_cost_yuan=0.0, drift_3pp_yuan=0.0))


def _position_changes(snapshot: Snapshot, adjudication: portfolio_scenario.Adjudication,
                      cards: Mapping[str, dict[str, Any] | None]) -> dict[str, dict]:
    """Each stock gets its own benchmark breakeven, so a weak trade cannot hide behind a strong one in the plan total."""
    changes = {}
    for leg in adjudication.legs:
        if not leg.executed_shares or leg.settlement is None:
            continue
        code = leg.code
        start = snapshot.holdings[code].shares if code in snapshot.holdings else 0
        delta = leg.executed_shares if leg.side == 'buy' else -leg.executed_shares
        close = snapshot.holdings[code].close if code in snapshot.holdings else snapshot.candidate_closes[code]
        turnover, fees, cost = leg.settlement.market_value, leg.settlement.fees, leg.settlement.known_cost
        breakeven = None
        valued, horizons, _ = _valid_valuation_cards([code], cards)
        if valued:
            net_mv, horizon = delta * close, horizons[code]
            gain = _compound_gain(net_mv, Decimal(str(valued[code]['expected_return'])), horizon)
            breakeven = float(round(_benchmark_breakeven_annual_return(gain - cost, -net_mv, horizon), 4))
        changes[code] = dict(before_shares=start, target_shares=start + delta,
                             net_value_yuan=_rounded(delta * close),
                             net_assets_pct=round(float(delta * close * 100 / snapshot.total_assets), 4),
                             fees_pct=round(float(fees * 100 / turnover), 4),
                             known_cost_pct=round(float(cost * 100 / turnover), 4),
                             benchmark_breakeven_annual_return=breakeven)
    return changes


def compare_plan(snapshot: Snapshot, parameters: dict[str, Any],
                 adjudication: portfolio_scenario.Adjudication,
                 cards: Mapping[str, dict[str, Any] | None]) -> dict[str, Any]:
    executed_sells = [leg for leg in adjudication.legs if leg.side == 'sell' and leg.executed_shares > 0]
    kind = _plan_kind(adjudication)
    initial = _adjudicate(snapshot, parameters, [])

    def evaluate(plan: portfolio_scenario.Adjudication, kind: PlanKind, horizon: Decimal | None = None) -> dict:
        return _evaluate_ruling(plan, cards, kind=kind, horizon_override=horizon) | dict(
            position_changes=_position_changes(snapshot, plan, cards), **_market_exposure(snapshot, parameters, plan),
            stop_risk_change_pp=round(float(plan.total_stop_risk_pct - initial.total_stop_risk_pct), 4))

    proposed = evaluate(adjudication, kind)
    sell_to_cash = None
    buy_vs_sell_to_cash_yuan: float | None = None
    if kind == 'sell_then_buy':
        # Selling the sleeve only funds the buy, so the sell-to-cash counterfactual keeps it.
        sell_legs = [portfolio_scenario.Leg('sell', leg.code, leg.executed_shares)
                     for leg in executed_sells if leg.code != BENCHMARK]
        sell_adjudication = _adjudicate(snapshot, parameters, sell_legs)
        horizon = proposed['horizon_years']
        sell_to_cash = evaluate(sell_adjudication, 'sell_to_cash', Decimal(str(horizon)) if horizon is not None else None)
        if proposed['comparable'] and sell_to_cash['comparable']:
            # The comparison must reconcile to the two displayed, cent-rounded amounts.
            buy_vs_sell_to_cash_yuan = float(Decimal(str(proposed['expected_net_diff_yuan']))
                                             - Decimal(str(sell_to_cash['expected_net_diff_yuan'])))
    return dict(
        basis=_basis(parameters), keep=_keep_plan(snapshot, _market_exposure(snapshot, parameters, initial)),
        sell_to_cash=sell_to_cash, proposed=proposed, buy_vs_sell_to_cash_yuan=buy_vs_sell_to_cash_yuan,
    )


def _basis(parameters: Mapping[str, Any]) -> dict[str, Any]:
    return dict(cash_annual_return=0.0, benchmark=BENCHMARK, benchmark_annual_return=None,
                slippage_bps=float(parameters['slippage_bps']), drift_pp=float(valuation.RETURN_DRIFT * 100))


def rule(snapshot: Snapshot, parameters: dict[str, Any], legs: Sequence[portfolio_scenario.Leg], *,
         cards: Mapping[str, dict[str, Any] | None] | None = None) -> dict[str, Any]:
    adjudication = _adjudicate(snapshot, parameters, legs)
    result = adjudication.to_dict()
    if cards is not None and adjudication.legs:
        result['comparison'] = compare_plan(snapshot, parameters, adjudication, cards)
        for leg in result['legs']:
            if leg['side'] == 'buy' and leg['executed_shares'] and leg['code'] != BENCHMARK:
                card = cards.get(leg['code'])
                if card and 'add_trigger_reference' in card:
                    leg['add_trigger_reference'] = card['add_trigger_reference']
    return valuation.json_numbers(result)


def _repriced(card: dict[str, Any] | None, close: Decimal, price: Decimal) -> dict[str, Any] | None:
    """The same frozen exit values bought at another price."""
    if card is None or price == close or not card.get('horizon_years'):
        return card
    factor = float(close / price) ** (1 / card['horizon_years'])
    return card | {key: (1 + rate) * factor - 1 for name in _RETURNS
                   if (rate := card.get(key := f'{name}_return')) is not None}


def worst_case(snapshot: Snapshot, parameters: dict[str, Any], legs: Sequence[capital_recommendations.ProposedLeg],
               base: dict[str, Any], cards: Mapping[str, dict[str, Any] | None]) -> dict[str, Any]:
    """Rule the plan again with every order filled at the worst price it allows.

    The market is marked there too, and the prices are final, so no slippage is added. A sale without a floor is
    taken at the limit-down price.
    """
    closes = {code: h.close for code, h in snapshot.holdings.items()} | snapshot.candidate_closes
    prices = closes.copy()
    for leg in sorted(legs, key=lambda leg: leg.side == 'buy'):
        if leg.order is not None:
            worst = leg.order.worst_price
            prices[leg.code] = (boards.daily_limits(leg.code, closes[leg.code])[0] if worst is None
                                else Decimal(str(worst)))
    change = sum(((prices[code] - h.close) * h.shares for code, h in snapshot.holdings.items()), Decimal(0))
    moved = replace(
        snapshot, holdings={code: replace(h, close=prices[code]) for code, h in snapshot.holdings.items()},
        candidate_closes={code: prices[code] for code in snapshot.candidate_closes},
        total_assets=snapshot.total_assets + change, pool_drawdown=snapshot.pool_drawdown - change)
    ruling = rule(moved, parameters | {'slippage_bps': 0}, scenario_legs(legs),
                  cards={code: _repriced(card, closes[code], prices[code]) if code in closes else card
                         for code, card in cards.items()})
    accepted = {leg['index'] for leg in base['legs'] if leg['status'] != 'rejected'}
    problems = [dict(code=leg['code'], reason_code=leg['reason_code'], detail=leg['detail'])
                for leg in ruling['legs'] if leg['index'] in accepted and leg['status'] == 'rejected']
    before, after = base['comparison']['proposed'], ruling['comparison']['proposed']

    # A plan that moves the sleeve is never classified as better: counted at 0%, it would always look worth less.
    if not problems and before['tradeoff'] == '改善超过误差' != after['tradeoff']:
        problems.append(dict(code=None, reason_code='edge_lost', detail=(
            f"扣费后预期差额降到 {after['expected_net_diff_yuan']:.0f} 元，"
            f"不再超过误差 {after['drift_3pp_yuan']:.0f} 元。")))
    return dict(cash_after=ruling['cash_after'], total_stop_risk_pct=ruling['total_stop_risk_pct'],
                expected_net_diff_yuan=after['expected_net_diff_yuan'], problems=problems)


def scenario_legs(legs: Iterable[capital_recommendations.ProposedLeg]) -> list[portfolio_scenario.Leg]:
    return [portfolio_scenario.Leg(leg.side, leg.code, leg.shares, leg.framework) for leg in legs]


def _price_context(closes: Mapping[str, Decimal], close_day: date) -> dict[str, dict[str, Any]]:
    """Next session's order limits and the usual daily swing, for setting order prices."""
    provider = market.market_data_provider()
    context = {}
    for code, close in sorted(closes.items()):
        low, high = boards.daily_limits(code, close)
        bars = provider.fetch_daily_bars(code, (close_day - timedelta(days=45)).isoformat(), close_day.isoformat())
        swing = None
        if bars.status == 'ok' and bars.value is not None and not bars.value.empty:
            recent = bars.value.tail(20)
            swing = round(float(((recent['high'] - recent['low']) / recent['close']).median()) * 100, 2)
        context[code] = dict(limits=[float(low), float(high)], median_daily_range_pct=swing)
    return context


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


def frozen_report_ids(summary: dict) -> list[int]:
    ids = [summary['report_id']]
    if paired := summary.get('paired_report'):
        ids.append(paired['report_id'])
    return ids


def _summary(conn: sqlite3.Connection, row: dict[str, Any], day: date) -> dict[str, Any]:
    card = row['card']
    fields = ('market_date', 'gaps', 'review_audit', 'judgment')
    projection = research_queries.report_fields_sql(fields, column='body')
    raw, = conn.execute(f"SELECT {projection} FROM reports WHERE id=?", (card['report_id'],)).fetchone()
    body = report.load_report_body(raw, fields=fields)
    review = reviewing.final_opinion(body.get('review_audit'))
    evidence = ready_set.period_evidence(conn, card, day)
    # Holding and buying share one yardstick: returns rolled to the frozen close, not the cost basis.
    # A card under review suspends its range reading, so it carries the reason instead of returns.
    paused = row['card_status'] != '有效'
    rolled = {} if paused else card['current'].get('valuation') or {}
    horizon = rolled.get('horizon')
    stress = rolled.get('neutral_to_conservative_5pp_return')
    unrerated = rolled.get('no_rerating_return')
    flip = rolled.get('flip_distance')
    returns = {f'{name}_return': None if paused or (rate := row.get(f'{name}_return')) is None else round(rate, 4)
               for name in _RETURNS}
    summary: dict[str, Any] = {
        k: row[k] for k in ('card_status', 'verdict', 'stance_action', 'stance_price', 'stance_valid_until')
    } | returns | {
        'horizon_years': None if horizon is None else round(horizon, 2),
        'boundary': rolled.get('boundary'), 'flip_distance': round(flip, 4) if flip is not None else None,
        'neutral_to_conservative_5pp_return': round(stress, 4) if stress is not None else None,
        'no_rerating_return': round(unrerated, 4) if unrerated is not None else None,
        'profit_bands': ((card['valuation_calc'] or {}).get('profit_base') or {}).get('bands'),
        'report_id': card['report_id'], 'contract': (body.get('judgment') or {}).get('contract'),
        'market_date': body.get('market_date'), 'summary': card['summary'],
        'hurdle_price': stance.hurdle_price(card), 'review_agree': review['agree'] if review else None,
        'risks': card['risks'], 'gaps': body.get('gaps', []), 'open_questions': card['open_questions'],
    }
    if row.get('note'):
        summary['note'] = row['note']
    if review and not review['agree']:
        summary['critique'] = review.get('critique')
    if evidence.status == '已独立二检':
        summary['paired_report'] = {k: evidence.cards[1][k] for k in
                                    ('report_id', 'contract', 'market_date', 'verdict', 'stance_action', 'threshold')}
    if row['stance_add_trigger'] is not None:
        check = research_cards.add_trigger_check_summary(card.get('checks'), card.get('check_failure'))
        summary['add_trigger_reference'] = research_cards.add_trigger_reference(
            row['stance_add_trigger'], check, report_id=card['report_id'])
    return summary


def _policy_constraints(parameters: Mapping[str, Any], *, halted: bool) -> dict[str, Any]:
    return dict(
        untradable_boards=parameters.get('untradable_boards', []),
        slippage_bps=parameters['slippage_bps'],
        drawdown_halt_amount=parameters['drawdown_halt_amount'],
        drawdown_halted=halted,
        max_position_risk_pct=parameters['max_position_risk_pct'],
        max_portfolio_risk_pct=parameters['max_portfolio_risk_pct'],
        off_account_strategy_cash=parameters.get('off_account_strategy_cash', 0),
    )


def _companies(
    conn: sqlite3.Connection, snapshot: capital_snapshot.FrozenSnapshot, parameters: Mapping[str, Any],
    codes: Iterable[str], *, history: research_queries.ScanHistory,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], list[int]]:
    """Every researched company the account may buy, one line each, with the cards the ruling prices them by."""
    rows, cards, report_ids = [], {}, []
    for code in codes:
        close = snapshot.candidate_closes.get(code)
        if close is None or not boards.advisable(code, parameters.get('untradable_boards')):
            continue
        card = research_queries.card_or_none(conn, code, history=history)
        if card is None:
            continue
        cards[code] = summary = _summary(conn, research_cards.project_card(code, card), snapshot.as_of.date())
        framework, confirmed = domain.infer_framework(snapshot.candidate_industries.get(code))
        # Keep the leading counterevidence visible even for companies whose full report is never opened.
        preview = {k: v[:1] if k in ('risks', 'gaps', 'open_questions') else v
                   for k, v in summary.items() if v != []}
        rows.append(dict(code=code, name=card['name'], close=float(close), industry=snapshot.candidate_industries.get(code),
                         framework=framework if confirmed else None, researched_at=(card.get('completed_at') or '')[:10],
                         **preview))
        report_ids.extend(frozen_report_ids(summary))
    return rows, cards, report_ids


def prepare_session(
    conn: sqlite3.Connection, *, monitor: registry.Evaluation | None = None, order_prices: bool = True,
) -> tuple[capital_snapshot.FrozenSnapshot, dict[str, Any], dict[str, Any], dict[str, dict[str, Any] | None]]:
    """Freeze the account, then list what is known. What to read next is the decision author's choice."""
    reports = research_queries.blind_report_ids(conn) if monitor is None else monitor.blind_report_ids
    if reports is None:
        raise ValueError('持仓评估未能核实研究报告，未作资金决定')
    codes = sorted(reports)
    snapshot = capital_snapshot.freeze(conn, candidate_codes=(*codes, BENCHMARK))
    with db.transaction(conn, immediate=False):
        if monitor is not None and snapshot.evidence_refs['monitor_evaluation_ids'] != [monitor['id']]:
            raise ValueError('持仓评估之后账本、政策或监控又有变化，未作资金决定')
        # This read pins the same SQLite snapshot as the cards below, after the out-of-transaction quote fetch.
        if reports != research_queries.blind_report_ids(conn):
            raise ValueError('持仓评估后研究报告又有更新，未作资金决定，请重新发起')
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
        held: dict[str, dict[str, Any] | None] = {}
        held_report_ids = []
        for code in sorted(snapshot.holdings):
            card = research_queries.card_or_none(conn, code, history=history)
            held[code] = None if card is None else _summary(
                conn, research_cards.project_card(code, card), snapshot.as_of.date())
            if summary := held[code]:
                held_report_ids.extend(frozen_report_ids(summary))
        companies, cards, report_ids = _companies(
            conn, snapshot, parameters, [code for code in codes if code not in held], history=history)
        snapshot = replace(
            snapshot, candidate_closes={code: close for code, close in snapshot.candidate_closes.items()
                                        if code in cards or code == BENCHMARK},
            evidence_refs=snapshot.evidence_refs | dict(report_ids=held_report_ids, candidate_report_ids=report_ids))
        current = rule(snapshot, parameters, [])
        account = capital_recommendations.SNAPSHOT.dump_python(snapshot, mode='json', include={
            'as_of', 'cash', 'holdings', 'pool_drawdown', 'review_items'})
        material: dict[str, Any] = dict(
            close_day=close_day, account=account, holding_names=snapshot.holding_names, holding_cards=held,
            companies=companies,
            # Buyable like any company, so idle cash can follow the yardstick instead of sitting out.
            benchmark=dict(code=BENCHMARK, close=float(closes[BENCHMARK]) if BENCHMARK in closes else None),
            policy_constraints=_policy_constraints(
                parameters, halted=risk.drawdown_halted(snapshot.pool_drawdown, parameters)),
            position_references=dict(portfolio_risk_pct=round(current['total_stop_risk_pct'], 2),
                                     **_market_exposure(snapshot, parameters, _adjudicate(snapshot, parameters, [])),
                                     reference_reductions=current['reductions']),
            monitor=_monitor(snapshot.monitor),
            csi800_total_return_pct=snapshot.csi800_total_return_pct, market_breadth=snapshot.market_breadth,
            replaces=capital_execution.replacing(conn, snapshot.account_scope, close_day),
            previous=capital_execution.previous(conn, snapshot.account_scope, close_day),
            past_reviews=cycle_review.for_decision(conn, ledger.bound_account(conn)['account_id'],
                                                   set(held) | {row['code'] for row in companies}))
    if order_prices:
        material['order_prices'] = _price_context(
            {code: closes[code] for code in sorted(set(held) | set(cards) | {BENCHMARK}) if code in closes},
            snapshot.close_day)
    return snapshot, parameters, material, held | cards
