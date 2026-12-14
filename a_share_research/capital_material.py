"""Freeze the decision author's evidence and the host's corresponding feasibility inputs."""
from bisect import bisect_right
from dataclasses import replace
from datetime import date
from decimal import Decimal, localcontext
import json
import sqlite3

from a_share_research import capital_recommendations, capital_snapshot, db, ready_set, report, research_queries, stance, valuation
from a_share_research.capital_recommendations import Snapshot
from a_share_research.core import boards, trading_costs
from a_share_research.policy import domain, research_cards, portfolio_scenario
from a_share_research.policy.domain import BENCHMARK

COMPARISON_ASSUMPTIONS = [
    '预期收益按冻结收盘价下研究卡情景概率加权年化（expected_return）在同期限复利折算，非收益承诺。',
    f'卖出留现与换仓余钱按现金零息（0%）作基准；基准仓 {BENCHMARK} 是可随时卖出筹资的准现金，'
    '买入或释放的部分与现金同按 0% 计、不估计 ETF 期望收益，其实际涨跌即释放的机会成本，未知。',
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


def _max_buy_shares(code: str, close: Decimal, budget_cash: Decimal, slippage_bps: Decimal) -> int:
    minimum = boards.minimum(code)
    fill = trading_costs.fill_price('buy', close, slippage_bps)
    if fill <= 0 or budget_cash <= 0:
        return 0
    lot = boards.LOT
    lots = range(minimum // lot, int(budget_cash // (fill * lot)) + 1)
    idx = bisect_right(lots, budget_cash, key=lambda n: -trading_costs.cash_delta('buy', code, n * lot, fill))
    return lots[idx - 1] * lot if idx else 0


_GAIN_FIELDS = ('annual_pre_cost_diff_yuan', 'annual_net_diff_first_year_yuan', 'expected_pre_cost_diff_yuan',
                'expected_net_diff_yuan', 'expected_net_annualized_yuan', 'conservative_net_diff_yuan', 'drift_3pp_yuan')


def _rounded(value: Decimal) -> float:
    return float(round(value, 2))


def _evaluate_ruling(snapshot: Snapshot, parameters: dict, ruling: dict, cards: dict, *,
                     horizon_override: Decimal | None = None, kind: str) -> dict:
    closes = {code: holding.close for code, holding in snapshot.holdings.items()} | snapshot.candidate_closes
    slippage = Decimal(str(parameters['slippage_bps']))
    sold_mv: dict[str, Decimal] = {}
    bought_mv: dict[str, Decimal] = {}
    cash_delta = known_cost = fees = slippage_yuan = Decimal(0)
    rejected_count = 0
    for leg in ruling['legs']:
        shares = leg['executed_shares']
        if not shares:
            if leg['status'] == 'rejected':
                rejected_count += 1
            continue
        code = leg['code']
        side = leg['side']
        close = closes[code]
        mv = close * shares
        fill = trading_costs.fill_price(side, close, slippage)
        delta = trading_costs.cash_delta(side, code, shares, fill)
        turnover = trading_costs._cents(shares * fill)
        gross = trading_costs._cents(mv)
        leg_cost = (mv - delta) if side == 'sell' else (-delta - mv)
        leg_slippage = abs(turnover - gross)
        side_totals = sold_mv if side == 'sell' else bought_mv
        side_totals[code] = side_totals.get(code, Decimal(0)) + mv
        cash_delta += delta
        known_cost += leg_cost
        fees += leg_cost - leg_slippage
        slippage_yuan += leg_slippage

    total_sold = sum(sold_mv.values(), Decimal(0))
    total_bought = sum(bought_mv.values(), Decimal(0))
    net_mv = {c: bought_mv.get(c, Decimal(0)) - sold_mv.get(c, Decimal(0))
              for c in sorted(sold_mv.keys() | bought_mv.keys())}

    unknowns: list[str] = []
    if rejected_count:
        unknowns.append(f'有 {rejected_count} 笔交易腿未通过政策或执行裁决，已从可执行方案测算中排除')

    cash_after = snapshot.cash + cash_delta if sold_mv or bought_mv else snapshot.cash
    base = dict(kind=kind, sold_market_value=_rounded(total_sold), bought_market_value=_rounded(total_bought),
                cash_delta_yuan=_rounded(cash_delta), cash_after_yuan=_rounded(cash_after),
                known_cost_yuan=_rounded(known_cost), fees_yuan=_rounded(fees), slippage_yuan=_rounded(slippage_yuan))
    if not sold_mv and not bought_mv:
        unknowns.append('无可执行交易腿，结果等同维持现状')
        return base | dict(comparable=True, horizon_years=None, unknowns=unknowns) | dict.fromkeys(_GAIN_FIELDS, 0.0)

    # The benchmark sleeve counts as cash: no card, no estimated return, never makes a plan incomparable.
    benchmark_mv = net_mv.pop(BENCHMARK, Decimal(0))
    horizons: dict[str, Decimal] = {}
    for code in sorted(net_mv):
        card = cards.get(code)
        if card is None or card.get('expected_return') is None or card.get('horizon_years') is None or card['horizon_years'] <= 0:
            reason = f"待复核（{card['note']}）" if card and card.get('card_status') == '待复核' and card.get('note') else '缺少有效研究估值'
            unknowns.append(f'{code} {reason}，无法量化该方案相对不动的预期收益')
        else:
            horizons[code] = Decimal(str(card['horizon_years']))

    if cash_delta != 0:
        unknowns.append('现金变动按零息（0%）作基准，活期实际收益未知')
    if benchmark_mv:
        unknowns.append(f"基准仓 {BENCHMARK} {'买入' if benchmark_mv > 0 else '释放'} {abs(benchmark_mv):.2f} 元"
                        '与现金同按 0% 计，未估计 ETF 期望收益，其实际涨跌为未计机会成本')
    unknowns.append('按冻结收盘价与政策滑点估算，次日开盘价偏离、冲击成本与停牌/涨跌停风险未知；预期收益来自情景测算，非收益承诺')

    base['benchmark_delta_yuan'] = _rounded(benchmark_mv)
    if not net_mv:  # benchmark only: the plan differs from keeping by its known cost alone
        cost = _rounded(-known_cost)
        horizon = None if horizon_override is None else _rounded(horizon_override)
        return base | dict.fromkeys(_GAIN_FIELDS, 0.0) | dict(
            comparable=True, horizon_years=horizon, annual_net_diff_first_year_yuan=cost, expected_net_diff_yuan=cost,
            expected_net_annualized_yuan=None, conservative_net_diff_yuan=cost, unknowns=unknowns)
    if len(horizons) < len(net_mv):
        return base | dict(comparable=False, horizon_years=None, unknowns=unknowns) | dict.fromkeys(_GAIN_FIELDS)

    horizon = horizon_override if horizon_override is not None else min(horizons.values())
    if len(horizons) > 1 and max(horizons.values()) - min(horizons.values()) > Decimal('0.05'):
        unknowns.insert(0, '标的估值期限不同（' + '、'.join(f'{c} {h:.2f}年' for c, h in horizons.items())
                        + f'），同期限折算取较短期限 {horizon:.2f} 年')

    annual_pre_cost_diff = sum(
        (mv * Decimal(str(cards[c]['expected_return'])) for c, mv in net_mv.items()), Decimal(0))
    annual_net_diff_first_year = annual_pre_cost_diff - known_cost
    def compound_total(rate_field):
        total = Decimal(0)
        for code, mv in net_mv.items():
            rate = Decimal(str(cards[code][rate_field]))
            total += _compound_gain(mv, rate, horizon) if mv > 0 else -_compound_gain(-mv, rate, horizon)
        return total

    expected_pre_cost_diff = compound_total('expected_return')
    expected_net_diff = expected_pre_cost_diff - known_cost
    conservative_net_diff = None
    if all(cards[c].get('conservative_return') is not None for c in net_mv):
        conservative_net_diff = _rounded(compound_total('conservative_return') - known_cost)

    buy_adverse = sum(
        (_compound_gain(mv, Decimal(str(cards[c]['expected_return'])), horizon)
         - _compound_gain(mv, Decimal(str(cards[c]['expected_return'])) - valuation.RETURN_DRIFT, horizon)
         for c, mv in net_mv.items() if mv > 0), Decimal(0))
    sell_adverse = sum(
        (_compound_gain(-mv, Decimal(str(cards[c]['expected_return'])) + valuation.RETURN_DRIFT, horizon)
         - _compound_gain(-mv, Decimal(str(cards[c]['expected_return'])), horizon)
         for c, mv in net_mv.items() if mv < 0), Decimal(0))
    drift_3pp_yuan = max(buy_adverse, sell_adverse)

    return base | dict(
        comparable=True, horizon_years=_rounded(horizon), annual_pre_cost_diff_yuan=_rounded(annual_pre_cost_diff),
        annual_net_diff_first_year_yuan=_rounded(annual_net_diff_first_year),
        expected_pre_cost_diff_yuan=_rounded(expected_pre_cost_diff), expected_net_diff_yuan=_rounded(expected_net_diff),
        expected_net_annualized_yuan=_rounded(expected_net_diff / horizon), conservative_net_diff_yuan=conservative_net_diff,
        drift_3pp_yuan=_rounded(drift_3pp_yuan), unknowns=unknowns)


def _keep_plan(snapshot):
    return dict(cash_yuan=_rounded(snapshot.cash), total_assets_yuan=_rounded(snapshot.total_assets),
                expected_net_diff_yuan=0.0, conservative_net_diff_yuan=0.0, known_cost_yuan=0.0)


def compare_plan(snapshot: Snapshot, parameters: dict, ruling: dict, cards: dict) -> dict:
    executed_sells = [leg for leg in ruling['legs'] if leg['side'] == 'sell' and leg['executed_shares'] > 0]
    executed_buys = [leg for leg in ruling['legs'] if leg['side'] == 'buy' and leg['executed_shares'] > 0]
    if executed_buys and all(leg['code'] == BENCHMARK for leg in executed_sells):
        kind = 'cash_buy'  # releasing the benchmark sleeve is funding at the cash basis, not a switch
    elif executed_sells and executed_buys:
        kind = 'sell_then_buy'
    elif executed_sells:
        kind = 'sell_to_cash'
    else:
        kind = 'keep'
    proposed = _evaluate_ruling(snapshot, parameters, ruling, cards, kind=kind)
    sell_to_cash = None
    buy_vs_sell_to_cash_yuan = None
    if kind == 'sell_then_buy':
        # Selling the sleeve only funds the buy, so the sell-to-cash counterfactual keeps it.
        sell_legs = [portfolio_scenario.Leg('sell', leg['code'], leg['executed_shares'])
                     for leg in executed_sells if leg['code'] != BENCHMARK]
        sell_ruling = rule(snapshot, parameters, sell_legs)
        horizon_override = Decimal(str(proposed['horizon_years'])) if proposed['horizon_years'] is not None else None
        sell_to_cash = _evaluate_ruling(snapshot, parameters, sell_ruling, cards,
                                        horizon_override=horizon_override, kind='sell_to_cash')
        if proposed['comparable'] and sell_to_cash['comparable']:
            buy_vs_sell_to_cash_yuan = round(proposed['expected_net_diff_yuan'] - sell_to_cash['expected_net_diff_yuan'], 2)
    return dict(basis=_basis(parameters), keep=_keep_plan(snapshot), sell_to_cash=sell_to_cash,
                proposed=proposed, buy_vs_sell_to_cash_yuan=buy_vs_sell_to_cash_yuan)


def _basis(parameters: dict) -> dict:
    return dict(cash_annual_return=0.0, benchmark=BENCHMARK, benchmark_annual_return=None,
                slippage_bps=float(parameters['slippage_bps']), drift_pp=3.0)


def rule(snapshot: Snapshot, parameters: dict, legs: list[portfolio_scenario.Leg], *,
         cards: dict | None = None) -> dict:
    closes = {code: holding.close for code, holding in snapshot.holdings.items()} | snapshot.candidate_closes
    result = portfolio_scenario.adjudicate(
        snapshot.holdings, closes, legs, cash=snapshot.cash, total_assets=snapshot.total_assets,
        risk_policy=parameters, pool_drawdown=snapshot.pool_drawdown)
    if cards is not None and legs:
        result['comparison'] = compare_plan(snapshot, parameters, result, cards)
    return valuation.json_numbers(result)


def _monitor(conn, ids):
    if not ids:
        return None
    evaluation_id, = ids  # One monitor is frozen with each capital snapshot.
    row = conn.execute('SELECT result FROM policy_evaluations WHERE id=?', (evaluation_id,)).fetchone()
    if row is None:
        return {'id': evaluation_id, 'archived': True}
    result = json.loads(row['result'])
    account = result['account']
    risk_pct = {h['code']: h['stop_risk_pct'] for h in result['holdings']} | {None: account['total_stop_risk_pct']}
    over_budget = []
    for e in result['escalations']:
        if e['reason_code'] == 'risk_budget_exceeded':
            code = e['code']
            limit = 'max_portfolio_risk_pct' if code is None else 'max_position_risk_pct'
            over_budget.append(dict(code=code, risk_pct=risk_pct[code], limit_pct=account['risk_policy'][limit]))
    return dict(as_of=result['as_of'], over_budget=over_budget,
        alerts=[dict(code=h['code'], **{k: a[k] for k in ('level', 'category', 'reason_code', 'status', 'review_due')})
                for h in result['holdings'] for a in h['alerts']])


def _opening(code, close, industry, total_assets, parameters):
    # The ruling's own arithmetic for the smallest buy, so a candidate's risk is read, not re-derived.
    framework, confirmed = domain.infer_framework(industry)
    shares = boards.minimum(code)
    fill = trading_costs.fill_price('buy', close, Decimal(str(parameters['slippage_bps'])))
    delta = trading_costs.cash_delta('buy', code, shares, fill)
    opening = dict(framework=framework if confirmed else None, shares=shares, cash_needed=float(-delta))
    if not confirmed:  # A default framework cannot open a new position.
        return opening
    stop, risk = portfolio_scenario.opening_risk(framework, close, fill, shares)
    denominator = portfolio_scenario.risk_denominator(total_assets, parameters) + delta + close * shares
    return opening | dict(stop_loss_20=float(stop), position_risk_pct=round(float(risk * 100 / denominator), 2))


def _summary(conn, card):
    if card is None:
        return None
    raw, = conn.execute("SELECT body -> '$.gaps' FROM reports WHERE id=?", (card['report_id'],)).fetchone()
    row = research_cards._row(card['code'], card)
    # Holding and buying share one yardstick: returns rolled to the frozen close, not the cost basis.
    # A card under review suspends its range reading, so it carries the reason instead of returns.
    paused = row['card_status'] != '有效'
    horizon = (card['current'].get('valuation') or {}).get('horizon')
    returns = {k: None if paused or row[k] is None else round(row[k], 4) for k in ('expected_return', 'conservative_return')}
    return {k: row[k] for k in ('card_status', 'verdict', 'stance_action', 'stance_price', 'stance_valid_until')} | returns | {
        'horizon_years': None if paused or horizon is None else round(horizon, 2),
    } | ({'note': row['note']} if paused else {}) | {
        'summary': card['summary'], 'risks': list(card['risks']),
        # The blind researcher's own open evidence, offered as public follow-up questions.
        'gaps': report.load_report_body(raw, fields=('gaps',))['gaps'] if raw else [],
        'hurdle_price': stance.hurdle_price(card)}


def _add_threshold(card: dict, day: date) -> float | None:
    """The latest valid blind card's buy threshold an add must reach.

    A held position already passed the paired-card opening gate, so an add reads only the current card; the
    threshold is the same stance.card_threshold a new position's cards use.
    """
    if card['status'] != '有效' or (card.get('stance_calc') or {}).get('action') not in ('等价格', '现在分批'):
        return None
    return stance.card_threshold(card, day)


def _benchmark_sale_terms(snapshot: Snapshot, slippage: Decimal) -> tuple[int, Decimal]:
    sleeve = snapshot.holdings.get(BENCHMARK)
    if sleeve is None or sleeve.suspended:
        return 0, Decimal(0)
    return boards.whole_lots(BENCHMARK, sleeve.sellable_shares), trading_costs.fill_price('sell', sleeve.close, slippage)


def cash_buy_legs(snapshot: Snapshot, parameters: dict, buy: portfolio_scenario.Leg) -> list[portfolio_scenario.Leg]:
    """Prefix the fewest whole lots of the benchmark sleeve whose proceeds cover the buy's cash shortfall."""
    close = snapshot.holdings[buy.code].close if buy.code in snapshot.holdings else snapshot.candidate_closes.get(buy.code)
    if buy.code == BENCHMARK or close is None or not buy.shares or boards.whole_lots(buy.code, buy.shares) != buy.shares:
        return [buy]
    slippage = Decimal(str(parameters['slippage_bps']))
    fill = trading_costs.fill_price('buy', close, slippage)
    need = -trading_costs.cash_delta('buy', buy.code, buy.shares, fill) - snapshot.cash
    if need > 0:
        available, price = _benchmark_sale_terms(snapshot, slippage)
        if (shares := trading_costs.covering_sale(BENCHMARK, need, available, price)) is not None:
            return [portfolio_scenario.Leg('sell', BENCHMARK, shares), buy]
    return [buy]


def _executable_buy_plan(snapshot: Snapshot, parameters: dict, pre_legs: list[portfolio_scenario.Leg],
                         code: str, close: Decimal, framework: str,
                         budget_cash: Decimal, *, fund_with_benchmark: bool = False) -> tuple[int, dict | None, dict | None]:
    max_shares = _max_buy_shares(code, close, budget_cash, Decimal(str(parameters['slippage_bps'])))
    if not max_shares:
        # A switch can still add cash to the proceeds; keep its actual ruling if that path reaches a lot.
        if pre_legs:
            return 0, None, None
        return 0, None, dict(reason_code='insufficient_cash', detail=f'{code} 现金及可用基准仓不足最小买入单位。')

    def try_buy(shares: int) -> dict:
        buy = portfolio_scenario.Leg('buy', code, shares, framework)
        legs = cash_buy_legs(snapshot, parameters, buy) if fund_with_benchmark else [*pre_legs, buy]
        return rule(snapshot, parameters, legs)

    max_ruling = try_buy(max_shares)
    if all(leg['status'] == 'executable' for leg in max_ruling['legs']):
        return max_shares, max_ruling, None
    max_buy = max_ruling['legs'][-1]
    minimum = boards.minimum(code)
    if max_buy['reason_code'] == 'drawdown_halt' or max_shares <= minimum:
        return 0, None, dict(reason_code=max_buy['reason_code'], detail=max_buy['detail'])
    min_ruling = try_buy(minimum)
    if not all(leg['status'] == 'executable' for leg in min_ruling['legs']):
        min_buy = min_ruling['legs'][-1]
        return 0, None, dict(reason_code=min_buy['reason_code'], detail=min_buy['detail'])
    best_shares, best_ruling = minimum, min_ruling
    lo, hi = minimum // boards.LOT + 1, max_shares // boards.LOT - 1
    while lo <= hi:
        mid = (lo + hi) // 2
        cand_shares = mid * boards.LOT
        cand_ruling = try_buy(cand_shares)
        if all(leg['status'] == 'executable' for leg in cand_ruling['legs']):
            best_shares, best_ruling = cand_shares, cand_ruling
            lo = mid + 1
        else:
            hi = mid - 1
    return best_shares, best_ruling, None


def _cash_buy_plan(snapshot: Snapshot, parameters: dict, code: str, close: Decimal, framework: str
                   ) -> tuple[int, list[portfolio_scenario.Leg], dict | None, dict | None]:
    """The largest executable buy from book cash, topped up by the fewest whole lots of the benchmark sleeve."""
    budget = snapshot.cash
    release, sale_price = _benchmark_sale_terms(snapshot, Decimal(str(parameters['slippage_bps'])))
    funded = release > 0 and code != BENCHMARK
    if funded:
        budget += max(Decimal(0), trading_costs.cash_delta('sell', BENCHMARK, release, sale_price))
    shares, ruling, blocked = _executable_buy_plan(snapshot, parameters, [], code, close, framework, budget,
                                                 fund_with_benchmark=funded)
    legs = cash_buy_legs(snapshot, parameters, portfolio_scenario.Leg('buy', code, shares, framework)) if shares else []
    return shares, legs, ruling, blocked


def _material_comparisons(snapshot: Snapshot, parameters: dict, held_cards: dict, candidates: list[dict]) -> dict:
    cards = held_cards | {c['code']: c['card'] for c in candidates}
    slippage = Decimal(str(parameters['slippage_bps']))
    untradable = parameters.get('untradable_boards')
    drawdown_limit = Decimal(str(parameters['drawdown_halt_amount']))
    drawdown_halted = snapshot.pool_drawdown >= drawdown_limit
    targets: dict[str, tuple[Decimal, str, float, bool]] = {}
    for c in candidates:
        code = c['code']
        card = c.get('card')
        opening = c.get('opening')
        if (c['ready'] and opening and opening.get('framework') is not None and code in snapshot.candidate_closes
                and card and card.get('expected_return') is not None and card.get('horizon_years')):
            targets[code] = (snapshot.candidate_closes[code], opening['framework'], card['expected_return'], 'reason' in c)
    for code, holding in snapshot.holdings.items():
        card = held_cards.get(code)
        if (not holding.suspended and boards.advisable(code, untradable) and card and card['add_ready']
                and card.get('expected_return') is not None and card.get('horizon_years')):
            targets[code] = (holding.close, holding.framework, card['expected_return'], False)

    ranked = sorted(targets.items(), key=lambda item: item[1][2], reverse=True)
    selected_targets = dict(ranked[:5])

    def extra_priority(item):
        code, (close, _, expected_return, _) = item
        card = cards[code]
        reached = ((card.get('expected_return') or 0) >= float(valuation.HURDLE_RATE)
                   or (card.get('hurdle_price') is not None and float(close) <= card['hurdle_price'])
                   or (card.get('stance_action') == '等价格' and card.get('stance_price') is not None
                       and float(close) <= card['stance_price'] and (card.get('stance_valid_until') or '') >= snapshot.as_of.date().isoformat()))
        return card.get('card_status') == '有效', reached, expected_return

    extras = sorted((item for item in ranked[5:] if item[1][3]), key=extra_priority, reverse=True)
    selected_targets.update(extras[:8 - len(selected_targets)])

    sell_to_cash = []
    sellable_holdings: list[tuple[str, int, Decimal]] = []
    for code in sorted(snapshot.holdings.keys() - {BENCHMARK}):  # the sleeve funds cash buys instead
        holding = snapshot.holdings[code]
        sell_shares = boards.whole_lots(code, holding.sellable_shares)
        if not sell_shares:
            continue
        sellable_holdings.append((code, sell_shares, holding.close))
        legs = [portfolio_scenario.Leg('sell', code, sell_shares)]
        ruling = rule(snapshot, parameters, legs)
        entry = dict(code=code, shares=sell_shares, legs=[dict(side='sell', code=code, shares=sell_shares)])
        sell_to_cash.append(entry | _evaluate_ruling(snapshot, parameters, ruling, cards, kind='sell_to_cash'))

    cash_buys = []
    sell_then_buy = []
    blocked_buys = []
    if drawdown_halted:
        halt_detail = (f'资金池回落 {snapshot.pool_drawdown:.2f} 元，已达 {drawdown_limit:g} 元停买线，'
                       '当前政策禁止新增买入腿；候选仅作观察或补证参考，不可建议可执行买入。')
        buy_policy_status = dict(allowed=False, reason_code='drawdown_halt', detail=halt_detail)
        blocked_buys = [
            dict(kind='buy', code=code, expected_return=round(ret, 4), reason_code='drawdown_halt', detail=halt_detail)
            for code, (_, _, ret, _) in selected_targets.items()
        ]
    else:
        buy_policy_status = dict(allowed=True, reason_code=None,
                                 detail='未触发停买线；新增买入腿仍须逐笔满足单股与组合止损风险上限。')
        for code, (close, framework, _, _) in selected_targets.items():
            shares, legs, ruling, blocked = _cash_buy_plan(snapshot, parameters, code, close, framework)
            if shares > 0:
                entry = dict(code=code, shares=shares, funded_by='cash_and_benchmark' if len(legs) > 1 else 'cash',
                             legs=[dict(side=leg.side, code=leg.code, shares=leg.shares)
                                   | ({'framework': leg.framework} if leg.side == 'buy' else {}) for leg in legs])
                cash_buys.append(entry | _evaluate_ruling(snapshot, parameters, ruling, cards, kind='cash_buy'))
            elif blocked is not None:
                blocked_buys.append(dict(kind='cash_buy', code=code, **blocked))
        for h_code, sell_shares, h_close in sellable_holdings:
            proceeds = trading_costs.cash_delta('sell', h_code, sell_shares, trading_costs.fill_price('sell', h_close, slippage))
            sell_leg = [portfolio_scenario.Leg('sell', h_code, sell_shares)]
            for t_code, (t_close, t_framework, _, _) in selected_targets.items():
                if t_code == h_code:
                    continue
                budgets = [('proceeds', proceeds)]
                if snapshot.cash > 0:
                    budgets.append(('proceeds_and_cash', snapshot.cash + proceeds))
                best_shares, blocked = 0, None
                for funded_by, budget in budgets:
                    buy_shares, ruling, reason = _executable_buy_plan(snapshot, parameters, sell_leg, t_code, t_close, t_framework, budget)
                    blocked = blocked or reason
                    if buy_shares <= best_shares:
                        continue
                    best_shares = buy_shares
                    entry = dict(sell_code=h_code, sell_shares=sell_shares, buy_code=t_code, buy_shares=buy_shares,
                                 funded_by=funded_by,
                                 legs=[dict(side='sell', code=h_code, shares=sell_shares),
                                       dict(side='buy', code=t_code, shares=buy_shares, framework=t_framework)])
                    sell_then_buy.append(entry | _evaluate_ruling(snapshot, parameters, ruling, cards, kind='sell_then_buy'))
                if not best_shares and blocked is not None:
                    blocked_buys.append(dict(kind='sell_then_buy', sell_code=h_code, buy_code=t_code, **blocked))
        for plans in (cash_buys, sell_then_buy):
            plans.sort(key=lambda item: (item['expected_net_diff_yuan'] is not None, item['expected_net_diff_yuan'] or 0.0), reverse=True)

    return dict(basis=_basis(parameters) | dict(assumptions=COMPARISON_ASSUMPTIONS), keep=_keep_plan(snapshot),
                buy_policy_status=buy_policy_status, cash_buys=cash_buys, sell_to_cash=sell_to_cash,
                sell_then_buy=sell_then_buy, blocked_buys=blocked_buys)


def for_model(material: dict) -> dict:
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
        actions = [card['stance_action'] for card in item.get('period_cards', [item['card']])]
        watch = dict(code=code, name=item['name'], ready=False, thresholds=thresholds,
                     confirmation=item['confirmation'], stance_actions=actions)
        if 'check_path' in item:
            watch['check_path'] = item['check_path']
        candidates.append(watch)

    def priority(item):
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
    return material | dict(candidates=candidates, snapshot=snapshot | dict(candidate_closes=visible))


def prepare(conn: sqlite3.Connection) -> tuple[Snapshot, dict, dict]:
    codes = research_queries.blind_card_codes(conn)
    snapshot = capital_snapshot.freeze(conn, candidate_codes=tuple(codes))
    with db.transaction(conn, immediate=False):
        parameters = capital_snapshot.decision_parameters(conn, snapshot)
        history = research_queries.ScanHistory(conn)
        close_day = snapshot.close_day.isoformat()
        closes = snapshot.candidate_closes | {code: h.close for code, h in snapshot.holdings.items()}
        # Only frozen closes: an older scan or subscription close would present stale returns as current.
        history.closes = {code: dict(last_close=float(close), last_close_date=close_day) for code, close in closes.items()}
        held_cards = {c: research_queries.card_or_none(conn, c, history=history) for c in sorted(snapshot.holdings)}
        held = {c: _summary(conn, card) for c, card in held_cards.items()}
        for code, summary in held.items():
            if summary is not None:
                threshold = _add_threshold(held_cards[code], snapshot.as_of.date())
                summary |= dict(add_threshold=threshold, add_ready=threshold is not None and stance.within_distance(
                    snapshot.holdings[code].close, threshold, Decimal(0)))
        holding_report_ids = [card['report_id'] for card in held_cards.values() if card is not None]
        candidates, report_ids = [], []
        active = research_queries.active_research_codes(conn)
        now = db.now()
        for code in codes:
            if code in held or not boards.advisable(code, parameters.get('untradable_boards')):
                continue
            card = research_queries.card_or_none(conn, code, history=history)
            if card is None or card['status'] != '有效':
                continue
            evidence = ready_set.period_evidence(conn, card, snapshot.as_of.date())
            thresholds = [c['threshold'] for c in evidence.cards]
            close = snapshot.candidate_closes.get(code)
            candidate = dict(code=code, name=card['name'], card=_summary(conn, card),
                             ready=evidence.is_ready(close), thresholds=thresholds, confirmation=evidence.status)
            if evidence.needs_check(close):
                if code in active:
                    candidate['check_path'] = '研究在途'
                elif evidence.auto_check_key(conn, code, now):
                    candidate['check_path'] = '可自动二检'
                else:
                    candidate['check_path'] = '需逐股确认'
            if len(evidence.cards) == 2:
                candidate['period_cards'] = evidence.cards
            if close is not None:
                candidate['opening'] = _opening(code, close, snapshot.candidate_industries.get(code), snapshot.total_assets, parameters)
                if reason := research_cards._opportunity(research_cards._row(code, card), snapshot.as_of.date()):
                    candidate['reason'] = reason
            candidates.append(candidate)
            report_ids.extend([c['report_id'] for c in evidence.cards] or [card['report_id']])
        selected = {c['code'] for c in candidates}
        snapshot = replace(snapshot, ready_codes=tuple(c['code'] for c in candidates if c['ready']),
                           addable_codes=tuple(code for code, summary in held.items() if summary and summary['add_ready']),
                           candidate_closes={c: v for c, v in snapshot.candidate_closes.items() if c in selected},
                           evidence_refs=snapshot.evidence_refs | dict(report_ids=holding_report_ids,
                               candidate_report_ids=report_ids))
        public = capital_recommendations.SNAPSHOT.dump_python(snapshot, mode='json', include={
            'as_of', 'cash', 'total_assets', 'holdings', 'candidate_closes',
            'pool_high_water', 'pool_drawdown'})
        drawdown_limit = Decimal(str(parameters['drawdown_halt_amount']))
        drawdown_halted = snapshot.pool_drawdown >= drawdown_limit
        current = rule(snapshot, parameters, [])
        policy_constraints = dict(untradable_boards=parameters.get('untradable_boards', []), slippage_bps=parameters['slippage_bps'],
            drawdown_halt_amount=parameters['drawdown_halt_amount'], drawdown_halted=drawdown_halted,
            max_position_risk_pct=parameters['max_position_risk_pct'], max_portfolio_risk_pct=parameters['max_portfolio_risk_pct'],
            off_account_strategy_cash=parameters.get('off_account_strategy_cash', 0),
            note='原冻结政策硬约束：达到停买线禁止新增买入腿；新买入腿须满足单股与组合止损风险上限、可用现金、板块与开盘框架；'
                 '持仓加仓限 holding_cards 中 add_ready=true（收盘价不高于有效盲研卡买入门槛 add_threshold）。')
        position_references = dict(portfolio_risk_pct=round(current['total_stop_risk_pct'], 2),
            reference_reductions=current['reductions'], note='现有持仓仓位与止损预算超限仅作参考，不强迫卖出；但若要新增买入，须先满足政策止损风险上限且未触发停买线。')
        previous = capital_recommendations.previous_change(
            conn, snapshot.account_scope, capital_recommendations.SNAPSHOT.dump_python(snapshot, mode='json'))
        material = dict(close_day=close_day, snapshot=public, csi800_total_return_pct=snapshot.csi800_total_return_pct,
                        market_breadth=snapshot.market_breadth,
                        policy_constraints=policy_constraints,
                        position_references=position_references,
                        research_blocked=capital_recommendations.research_blocked(conn),
                        holding_names=snapshot.holding_names,
                        holding_cards=held, monitor=_monitor(conn, snapshot.evidence_refs['monitor_evaluation_ids']),
                        candidates=candidates,
                        comparisons=_material_comparisons(snapshot, parameters, held, candidates))
        # Only an unexecuted change on the same book bears on today's choice; it is not a reason to repeat it.
        if previous is not None:
            material['previous_change'] = {k: previous[k] for k in ('close_day', 'net_shares', 'valid_until')}
        return snapshot, parameters, material
