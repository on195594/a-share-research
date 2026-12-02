"""Freeze the decision author's evidence and the host's corresponding feasibility inputs."""
from dataclasses import replace
from datetime import date
from decimal import Decimal
import json
import sqlite3

from a_share_research import capital_recommendations, capital_snapshot, db, scans, stock_codes
from a_share_research.capital_recommendations import Snapshot
from a_share_research.core import boards, trading_costs
from a_share_research.policy.v0 import (
    commands_holdings, domain, monitor_research, portfolio_scenario, risk_policy,
)


def rule(snapshot: Snapshot, parameters: dict, legs: list[portfolio_scenario.Leg]) -> dict:
    closes = {code: holding.close for code, holding in snapshot.holdings.items()} | snapshot.candidate_closes
    return portfolio_scenario.adjudicate(
        snapshot.holdings, closes, legs, cash=snapshot.cash, total_assets=snapshot.total_assets,
        risk_policy=parameters, pool_drawdown=snapshot.pool_drawdown)


def _mechanical(conn) -> tuple[list[int], dict[str, dict]]:
    # Whole frozen pools: backtested Q5 trailed Q20 (6m -1.05, 12m -2.06 points).
    batch = conn.execute('SELECT id,q20,s10 FROM batches WHERE q20 IS NOT NULL '
                         'ORDER BY as_of DESC,id DESC LIMIT 1').fetchone()
    if batch is None:
        return [], {}
    companies = {}
    for group in ('q20', 's10'):
        for rank, row in enumerate(json.loads(batch[group] or '[]'), 1):
            screen = dict(group=group.upper(), rank=rank)
            if 'cycle_peak' in row:
                screen['cycle_peak'] = row['cycle_peak']
            companies[stock_codes.normalize_key(row['code'])] = dict(
                name=row['name'], screen=screen)
    return [batch['id']], companies


def _monitor(conn, ids):
    row = conn.execute('SELECT result FROM policy_evaluations WHERE id IN (SELECT value FROM json_each(?))',
                       (json.dumps(ids),)).fetchone()
    if row is None:
        return None
    result = json.loads(row['result'])
    day = date.fromisoformat(result['as_of'][:10])
    prompts = {p['code'] for p in result['review_prompts'] if p['kind'] == 'research_opportunity'}
    account = result['account']
    risk_pct = {h['code']: h['stop_risk_pct'] for h in result['holdings']} | {None: account['total_stop_risk_pct']}
    over_budget = []
    for e in result['escalations']:
        if e['reason_code'] == 'risk_budget_exceeded':
            code = e['code']
            limit = 'max_portfolio_risk_pct' if code is None else 'max_position_risk_pct'
            over_budget.append(dict(code=code, risk_pct=risk_pct[code], limit_pct=account['risk_policy'][limit]))
    return dict(as_of=result['as_of'], over_budget=over_budget,
        at_wait_price=[{k: c[k] for k in ('code', 'close_date', 'close', 'stance_price', 'stance_valid_until')}
                       for c in result['research']['candidates'] if c['code'] in prompts
                       and monitor_research.at_wait_price(c, day)],
        alerts=[dict(code=h['code'], **{k: a[k] for k in ('level', 'category', 'reason_code', 'status', 'review_due')})
                for h in result['holdings'] for a in h['alerts']])


def _opening(code, close, industry, total_assets, parameters):
    # The ruling's own arithmetic for the smallest buy, so a candidate's risk is read, not re-derived.
    framework, confirmed = domain.infer_framework(industry)
    _, shares = commands_holdings._a_share_board(code)
    fill = trading_costs.fill_price('buy', close, Decimal(str(parameters['slippage_bps'])))
    delta = trading_costs.cash_delta('buy', shares, fill)
    if not confirmed:
        # A missing or unsupported industry only defaults to A通用; no framework means no new position.
        return dict(framework=None, shares=shares, cash_needed=float(-delta))
    stop, risk = portfolio_scenario.opening_risk(framework, close, fill, shares)
    return dict(framework=framework, shares=shares, cash_needed=float(-delta), stop_loss_20=float(stop),
                position_risk_pct=round(float(risk * 100 / (total_assets + delta + close * shares)), 2))


def _summary(card):
    if card is None:
        return None
    row = monitor_research._row(card['code'], card)
    # Holding and buying share one yardstick: returns rolled to the frozen close, not the cost basis.
    # A card under review suspends its range reading, so it carries the reason instead of returns.
    paused = row['card_status'] != '有效'
    returns = {k: None if paused or row[k] is None else round(row[k], 4) for k in ('expected_return', 'conservative_return')}
    return {k: row[k] for k in ('card_status', 'verdict', 'stance_action', 'stance_price', 'stance_valid_until')} | returns | (
        {'note': row['note']} if paused else {}) | {
        'summary': card['summary'], 'first_risk': next(iter(card['risks']), None),
        'hurdle_price': card['valuation_calc']['v2']['support_below']
        if card['valuation_calc'] is not None and 'v2' in card['valuation_calc'] else None}


def prepare(conn: sqlite3.Connection) -> tuple[Snapshot, dict, dict]:
    with db.transaction(conn, immediate=False):
        batch_ids, mechanical = _mechanical(conn)
        researched = {row[0] for row in conn.execute(
            f'SELECT DISTINCT r.company_key FROM reports r JOIN runs u ON u.id=r.run_id WHERE {db.BLIND_FORMAL_REPORT}')}
        codes = sorted(researched | mechanical.keys())
    snapshot = capital_snapshot.freeze(conn, candidate_codes=tuple(codes))
    with db.transaction(conn, immediate=False):
        parameters = capital_snapshot.decision_parameters(conn, snapshot)
        history = scans.ScanHistory(conn)
        close_day = snapshot.close_day.isoformat()
        closes = snapshot.candidate_closes | {code: h.close for code, h in snapshot.holdings.items()}
        # Only frozen closes: an older scan or subscription close would present stale returns as current.
        history.closes = {code: dict(last_close=float(close), last_close_date=close_day) for code, close in closes.items()}
        held_cards = {c: scans.card_or_none(conn, c, history=history) for c in sorted(snapshot.holdings)}
        held = {c: _summary(card) for c, card in held_cards.items()}
        holding_report_ids = [card['report_id'] for card in held_cards.values() if card is not None]
        candidates, report_ids = [], []
        for code in codes:
            if code in held or not boards.advisable(code, parameters.get('untradable_boards')):
                continue
            card = scans.card_or_none(conn, code, history=history)
            candidate = dict(code=code, name=card['name'] if card else mechanical[code]['name'], card=_summary(card))
            if code in mechanical:
                candidate['screen'] = mechanical[code]['screen']
            if code in snapshot.candidate_closes:
                # Pool and researched candidates share the policy monitor's industry map, not the pool's SW level 1.
                candidate['opening'] = _opening(code, snapshot.candidate_closes[code], snapshot.candidate_industries.get(code),
                                                snapshot.total_assets, parameters)
            if code in snapshot.candidate_closes and (reason := monitor_research._opportunity(
                    monitor_research._row(code, card), snapshot.as_of.date())) is not None:
                candidate['reason'] = reason
            elif code not in mechanical:
                continue
            candidates.append(candidate)
            if card is not None:
                report_ids.append(card['report_id'])
        selected = {c['code'] for c in candidates}
        snapshot = replace(snapshot, candidate_closes={c: v for c, v in snapshot.candidate_closes.items() if c in selected},
                           evidence_refs=snapshot.evidence_refs | dict(report_ids=holding_report_ids,
                               candidate_report_ids=report_ids, screening_batch_ids=batch_ids))
        public = capital_recommendations._SNAPSHOT.dump_python(snapshot, mode='json', include={
            'as_of', 'cash', 'total_assets', 'holdings', 'candidate_closes',
            'pool_high_water', 'pool_drawdown'})
        limits = {'max_position_risk_pct', 'max_portfolio_risk_pct', 'untradable_boards'} | risk_policy.DECISION_FIELDS
        current = rule(snapshot, parameters, [])
        material = dict(close_day=close_day, snapshot=public, limits={k: parameters[k] for k in limits & parameters.keys()},
                        active_research=capital_recommendations.active_research(conn), holding_names=snapshot.holding_names,
                        holding_cards=held, monitor=_monitor(conn, snapshot.evidence_refs['monitor_evaluation_ids']),
                        portfolio_risk_pct=round(current['total_stop_risk_pct'], 2),
                        reductions=current['reductions'], candidates=candidates)
        return snapshot, parameters, material
