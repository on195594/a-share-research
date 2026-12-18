"""Risk attribution, budget closure, feasibility adjudication, P3 liquidity shock, and guide contract."""
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import re
from unittest.mock import MagicMock

import httpx
import pandas as pd
import pytest

from a_share_research import api_keys, capital_material, capital_recommendations, capital_snapshot, db, market
from a_share_research.account import evidence, ledger
from a_share_research.account.reconciliation import Opening
from a_share_research.core import trading_costs
from a_share_research.core.providers import sina_quotes
from a_share_research.policy import monitor_engine, registry, risk
from a_share_research.policy.domain import PriceQuote
from a_share_research.policy.models import MonitorSnapshot
from a_share_research.policy.portfolio_scenario import Holding, Leg, adjudicate_plan
from policy.helpers import holding_facts, snapshot, stock
from support.policy import scoped_parameters, seed_baseline
from support.positions import initialize, seed

CST = timezone(timedelta(hours=8))
GUIDE_ROOT = Path(__file__).resolve().parents[2] / 'a_share_research/policy/guide/a-stock-monitor'
FIXTURES = Path(__file__).parent / 'fixtures'
SINA_CLOSE = (FIXTURES / 'sina' / '20261204-close-review.txt').read_text(encoding='utf-8')


def _adjudicate(*args, **kwargs):
    return adjudicate_plan(*args, **kwargs).to_dict()


# --- Skill & guide contract ---


def test_decision_table_rule_ids_and_priorities_are_unique():
    decisions = json.loads((GUIDE_ROOT / 'references' / 'decision-table.json').read_text(encoding='utf-8'))
    rules = decisions['rules']
    assert decisions['schema_version'] == 1
    assert len({rule['id'] for rule in rules}) == len(rules)
    assert len({rule['priority'] for rule in rules}) == len(rules)


def test_all_routed_reference_files_exist():
    skill = (GUIDE_ROOT / 'SKILL.md').read_text(encoding='utf-8')
    paths = set(re.findall(r'`(references/[^`]+)`', skill))
    assert paths
    for relative in paths:
        assert (GUIDE_ROOT / relative).exists(), relative


# --- Risk domain & closure contracts ---


@pytest.mark.parametrize('price,reference_cost,gain', [
    (29.41, 25.2014, 3366.88),
    (29.41, None, None),
    (20.665, 25.2014, 0.0),
    (19.0, 25.2014, 0.0),
])
def test_stop_risk_splits_into_principal_and_unrealized_gain(price, reference_cost, gain):
    result = risk.calculate_position_risk(800, price, 20.665, 75911.02, reference_cost)
    assert result['stop_risk'] == 800 * max(Decimal(str(price)) - Decimal('20.665'), 0)
    assert result['stop_risk_unrealized_gain'] == (None if gain is None else Decimal(str(gain)))


def test_breach_detail_reports_drivers_and_unknown_attribution():
    limits = dict(max_position_risk_pct=6, max_portfolio_risk_pct=18)
    positions = [
        {'code': '600900', 'stop_risk': 6996.0, 'stop_risk_unrealized_gain': 3366.88},
        {'code': '603606', 'stop_risk': 8000.0, 'stop_risk_unrealized_gain': None},
    ]
    breaches = risk.assess(positions, 75911.02, limits, denominator_source='ledger_cash_and_quotes')['breaches']
    by_code = {item['code']: item for item in breaches}
    assert by_code['600900']['principal'] == Decimal('3629.12')
    assert by_code['600900']['unrealized_gain'] == Decimal('3366.88')
    assert by_code['600900']['denominator_source'] == 'ledger_cash_and_quotes'
    assert by_code[None]['principal'] is by_code[None]['unrealized_gain'] is None

    partial = risk.assess([
        {'code': '600900', 'stop_risk': 9000.0, 'stop_risk_unrealized_gain': 3000.0},
        {'code': '603606', 'stop_risk': None, 'stop_risk_unrealized_gain': None},
    ], 100000, dict(max_position_risk_pct=10, max_portfolio_risk_pct=8))['breaches']
    assert [item['code'] for item in partial] == [None]
    assert partial[0]['principal'] is partial[0]['unrealized_gain'] is None


def test_untradable_boards_and_decision_parameter_validation():
    assert risk.untradable_boards(['STAR', 'BSE']) == ['STAR', 'BSE']
    risk.validate_decision_parameters({'drawdown_halt_amount': 15000, 'slippage_bps': 10})
    with pytest.raises(risk.RiskPolicyError, match='missing fund decision parameters'):
        risk.validate_decision_parameters({'drawdown_halt_amount': 15000})
    with pytest.raises(risk.RiskPolicyError, match='slippage_bps'):
        risk.validate_decision_parameters({'drawdown_halt_amount': 15000, 'slippage_bps': 10000})


@pytest.mark.parametrize('bad', ['STAR', ['CHINEXT'], ['STAR', 'STAR']])
def test_invalid_untradable_boards_fail_closed(bad):
    with pytest.raises(risk.RiskPolicyError, match='untradable_boards'):
        risk.untradable_boards(bad)


def _closure_snapshot(*, count=1, shares=100, **overrides):
    cycles = [stock(f'600{i:03d}', shares, **overrides) for i in range(count)]
    return snapshot(cycles, ledger_cash=100000 - count * shares * 100).model_dump()


@pytest.mark.parametrize('count,shares,status,codes', [
    (1, 101, 'over_budget', {'600000'}),
    (5, 100, 'over_budget', {None}),
    (4, 100, 'within_budget', set()),
    (1, 99, 'within_budget', set()),
])
def test_budget_controls_review(count, shares, status, codes):
    payload = _closure_snapshot(count=count, shares=shares)
    assert payload['account']['risk_budget_status'] == status
    assert {item['code'] for item in payload['escalations']} == codes
    assert payload['review_status'] == ('review_required' if codes else 'cleared')
    assert payload['action_status'] == ('review_candidate' if codes else 'no_action')
    assert payload['stop_reason'] == (None if codes else 'clean_fast_gate')
    assert payload['requires_user_confirmation'] is False
    assert payload['manifest']['writes'] is False
    for item in payload['escalations']:
        assert item['reason_code'] == 'risk_budget_exceeded'
        assert item['denominator'] == 100000
        assert item['denominator_source'] == 'ledger_cash_and_quotes'
        assert item['ratio_pct'] > item['limit_pct']


def test_budget_does_not_compare_rounded_percentages_and_handles_partial_risk():
    result = _closure_snapshot(stop_loss_20=Decimal('79.999999'))
    assert f"{result['holdings'][0]['stop_risk_pct']:.2f}" == '2.00'
    assert result['account']['risk_budget_status'] == 'over_budget'

    cycles = [stock(f'600{i:03d}') for i in range(6)]
    complete = {p.cycle.code: PriceQuote(price=100, quote_date='2026-11-02', quote_time='15:00:00',
                                        previous_close=100, source='fixture', industry_change_pct=0) for p in cycles}
    partial = snapshot(cycles, quotes=complete | {'600005': None}, valuation_quotes=complete, ledger_cash=40000)
    assert partial.account.total_stop_risk is partial.account.total_stop_risk_pct is None
    assert partial.account.known_stop_risk_lower_bound == 10000
    assert partial.account.risk_budget_status == 'over_budget'
    assert [e.code for e in partial.escalations if e.reason_code == 'risk_budget_exceeded'] == [None]


@pytest.mark.parametrize(('shares', 'mutate'), [
    (101, lambda p: p.update(review_status='cleared')),
    (101, lambda p: p.update(action_status='no_action')),
    (101, lambda p: (p.update(stop_reason='clean_fast_gate'), p['manifest'].update(stop_reason='clean_fast_gate'))),
    (101, lambda p: p.__setitem__('escalations', p['escalations'] * 2)),
    (101, lambda p: p.__setitem__('escalations', [])),
    (100, lambda p: p.__setitem__('account', {})),
    (100, lambda p: p['account'].update(risk_policy=None)),
    (100, lambda p: p['account'].update(risk_budget_status=None)),
    (100, lambda p: p['account'].update(total_stop_risk=None)),
    (100, lambda p: p['account'].update(portfolio_value=True)),
    (100, lambda p: p['quote_coverage'].update(active=2, priced=2)),
    (100, lambda p: p['holdings'][0].update(market_value=None)),
    (100, lambda p: p['holdings'][0].update(stop_risk=True)),
    (100, lambda p: p['holdings'][0].update(stop_risk_pct='0')),
    (100, lambda p: p['holdings'][0].update(portfolio_weight_pct=-1)),
    (100, lambda p: p['holdings'][0]['quote'].update(status='stale')),
    (100, lambda p: p['holdings'][0]['quote'].update(price=0)),
    (100, lambda p: p['holdings'][0]['quote'].update(source='')),
    (100, lambda p: p['holdings'][0]['quote'].update(as_of='invalid')),
    (100, lambda p: (p.update(stop_reason=None), p['manifest'].update(stop_reason=None), p['holdings'][0].update(quote={}))),
    (101, lambda p: (p['escalations'][0].update(code='600000'), p['account'].update(total_stop_risk=None, total_stop_risk_pct=None, known_stop_risk_lower_bound=None))),
    (101, lambda p: (p['escalations'][0].update(code=None), p['account'].update(total_stop_risk=None, total_stop_risk_pct=None), p['holdings'][0].update(stop_risk=None, stop_risk_pct=None))),
])
def test_snapshot_contract_rejects_tampered_safety_and_budget_evidence(shares, mutate):
    payload = _closure_snapshot(shares=shares)
    mutate(payload)
    with pytest.raises(ValueError):
        MonitorSnapshot.model_validate(payload)


# --- Portfolio feasibility adjudication ---


@pytest.fixture
def frozen():
    holdings = {
        '600981': Holding(900, 900, Decimal('17.50'), 'A'),
        '000981': Holding(800, 800, Decimal('22.75'), 'A'),
        '601982': Holding(1200, 1200, Decimal('7'), 'A'),
        '002982': Holding(600, 600, Decimal('18'), 'A'),
        '603983': Holding(500, 500, Decimal('18'), 'A'),
        '001983': Holding(400, 400, Decimal('26.50'), 'A'),
    }
    closes = {
        '600981': Decimal('25'), '000981': Decimal('23.75'), '601982': Decimal('10'),
        '002982': Decimal('20'), '603983': Decimal('24'), '001983': Decimal('30'),
        '688984': Decimal('42'), '605984': Decimal('16'),
    }
    policy = scoped_parameters(policy_id='fixture-policy', account_scope='fixture-account', confirmation_ref='fixture',
                               max_position_risk_pct=6.0, max_portfolio_risk_pct=18.0,
                               drawdown_halt_amount=15000.0, slippage_bps=10.0, untradable_boards=['STAR'])
    policy['field_sources'] |= {'drawdown_halt_amount': 'policy_file', 'slippage_bps': 'policy_file',
                                'untradable_boards': 'policy_file'}
    risk.validate_parameters(policy)
    return dict(holdings=holdings, closes=closes, cash=Decimal('1500'), total_assets=Decimal('91000'),
                risk_policy=policy, pool_drawdown=Decimal(0))


def test_minimum_reduction_and_partial_sale(frozen):
    first = _adjudicate(**frozen, legs=[Leg('sell', '600981', 100)])
    assert first['reductions'] == {'600981': {'required_shares': 200, 'executable_shares': 200}}
    sale = first['legs'][0]
    assert sale['status'] == 'executable' and sale['position_stop_risk_pct'] > 6
    restored = _adjudicate(**frozen, legs=[Leg('sell', '600981', 200)])['legs'][0]
    assert restored['position_stop_risk_pct'] == pytest.approx(5250 / Decimal('90987.45') * 100)
    assert restored['position_stop_risk_pct'] <= 6


def test_rotation_uses_net_proceeds_and_reports_in_execution_order(frozen):
    sale = Leg('sell', '600981', 700)
    result = _adjudicate(**frozen, legs=[Leg('buy', '000981', 700), sale])
    sold, bought = result['legs']
    assert [(r['index'], r['status']) for r in result['legs']] == [(1, 'executable'), (0, 'executable')]
    assert sold['cash_delta'] == Decimal('17468.59') and bought['cash_delta'] == Decimal('-16646.80')
    assert result['cash_after'] == Decimal('2321.79')
    assert result['total_assets_after'] == Decimal('90946.79')
    assert frozen['cash'] + 700 * frozen['closes']['600981'] >= 800 * frozen['closes']['000981']
    rejected = _adjudicate(**frozen, legs=[Leg('buy', '000981', 800), sale])['legs'][1]
    assert (rejected['reason_code'], rejected['executed_shares']) == ('insufficient_cash', 0)
    assert rejected['cash_after'] == sold['cash_after'] and '55.60' in rejected['detail']


def test_t_plus_one_limits_relief_and_cannot_fund_a_purchase(frozen):
    holding = frozen['holdings']['600981']
    frozen['holdings']['600981'] = replace(holding, sellable_shares=100)
    result = _adjudicate(**frozen, legs=[Leg('sell', '600981', 200), Leg('buy', '000981', 100)])
    assert result['reductions']['600981'] == {'required_shares': 200, 'executable_shares': 100}
    assert [r['reason_code'] for r in result['legs']] == ['insufficient_sellable', 'insufficient_cash']
    assert result['cash_after'] == 1500
    repeated = _adjudicate(**frozen, legs=[Leg('sell', '600981', 100)] * 2)
    assert [r['executed_shares'] for r in repeated['legs']] == [100, 0]


def test_board_and_lot_rules_on_frozen_candidates(frozen):
    result = _adjudicate(**frozen, legs=[Leg('sell', '600981', 900), Leg('buy', '688984', 200, 'F'),
                                         Leg('buy', '605984', 99, 'A'), Leg('buy', '605984', 199, 'A')])
    sale, star, small, rounded = result['legs']
    assert sale['cash_delta'] == Decimal('22460.42')
    assert star['reason_code'] == 'untradable_board' and '科创板' in star['detail']
    assert small['reason_code'] == 'below_lot'
    assert (rounded['status'], rounded['executed_shares'], rounded['reason_code']) == ('adjusted', 100, 'rounded_to_lot')
    assert rounded['position_stop_risk_pct'] > 0


def test_drawdown_halt_and_keep_without_forced_sell(frozen):
    frozen['pool_drawdown'] = Decimal('15000')
    result = _adjudicate(**frozen, legs=[Leg('buy', '605984', 100, 'A'), Leg('sell', '600981', 200)])
    sale, buy = result['legs']
    assert sale['status'] == 'executable' and buy['reason_code'] == 'drawdown_halt'
    assert buy['executed_shares'] == 0 and '15000' in buy['detail']

    keep = _adjudicate(**frozen, legs=[])
    assert keep['legs'] == [] and keep['cash_after'] == 1500 and keep['total_assets_after'] == 91000
    assert keep['reductions'] == {'600981': {'required_shares': 200, 'executable_shares': 200}}


def test_swap_buys_are_bounded_by_cash_and_risk_only(frozen):
    result = _adjudicate(**frozen, legs=[Leg('sell', '600981', 200), Leg('buy', '000981', 100), Leg('buy', '000981', 100)])
    assert [leg['status'] for leg in result['legs']] == ['executable'] * 3
    assert 'trial_principal_after' not in result


@pytest.mark.parametrize(('legs', 'reason'), [
    ([Leg('buy', '601982', 100)], 'position_risk_limit'),
    ([Leg('sell', '600981', 200), Leg('buy', '600981', 200)], 'position_risk_limit'),
    ([Leg('sell', '600981', 200), Leg('sell', '000981', 600), Leg('buy', '002982', 800)], 'portfolio_risk_limit'),
])
def test_buy_requires_both_post_trade_risk_limits(frozen, legs, reason):
    result = _adjudicate(**frozen, legs=legs)
    last = result['legs'][-1]
    assert last['reason_code'] == reason and last['executed_shares'] == 0
    assert '上限' in last['detail']


def test_suspended_holding_retains_risk_at_last_valid_close(frozen):
    frozen['holdings']['600981'] = replace(frozen['holdings']['600981'], sellable_shares=0)
    result = _adjudicate(**frozen, legs=[Leg('sell', '600981', 100)])
    sale = result['legs'][0]
    assert (sale['reason_code'], sale['executed_shares']) == ('insufficient_sellable', 0)
    assert sale['position_stop_risk_pct'] == pytest.approx(6750 / Decimal(91000) * 100)
    assert result['total_stop_risk_pct'] == pytest.approx(16750 / Decimal(91000) * 100)


def test_off_account_strategy_cash_enlarges_risk_denominator_but_is_not_buyable(frozen):
    policy = frozen['risk_policy'] | dict(off_account_strategy_cash=100000.0)
    policy['field_sources'] = frozen['risk_policy']['field_sources'] | {'off_account_strategy_cash': 'policy_file'}
    risk.validate_parameters(policy)
    holdings = {'600981': Holding(4000, 4000, Decimal('18'), 'A')}
    closes = {'600981': Decimal('20'), '605984': Decimal('20')}

    idle = _adjudicate(holdings, closes, [], cash=Decimal('20000'), total_assets=Decimal('100000'),
                       risk_policy=policy, pool_drawdown=Decimal(0))
    assert idle['reductions'] == {} and idle['total_assets_after'] == Decimal('100000.0')
    assert idle['total_stop_risk_pct'] == pytest.approx(4.0)

    over_cash = _adjudicate(holdings, closes, [Leg('buy', '605984', 1500, 'A')], cash=Decimal('20000'),
                            total_assets=Decimal('100000'), risk_policy=policy, pool_drawdown=Decimal(0))
    assert over_cash['legs'][0]['reason_code'] == 'insufficient_cash'
    assert over_cash['legs'][0]['total_stop_risk_pct'] == pytest.approx(4.0)

    breached = {'600981': Holding(4000, 4000, Decimal('16.50'), 'A')}
    reduced = _adjudicate(breached, closes, [], cash=Decimal('20000'), total_assets=Decimal('100000'),
                          risk_policy=policy, pool_drawdown=Decimal(0))
    assert reduced['reductions'] == {'600981': {'required_shares': 600, 'executable_shares': 600}}
    assert reduced['total_stop_risk_pct'] == pytest.approx(7.0)


def test_adjudicate_plan_matches_shared_settlement(frozen):
    holdings = frozen['holdings'] | {'515800': Holding(5000, 5000, None, None)}
    closes = frozen['closes'] | {'515800': Decimal('1.106')}
    legs = [Leg('sell', '515800', 2000), Leg('sell', '600981', 200), Leg('buy', '605984', 100, 'A'),
            Leg('buy', '688984', 200, 'F')]
    plan = adjudicate_plan(holdings, closes, legs, cash=frozen['cash'], total_assets=frozen['total_assets'],
                           risk_policy=frozen['risk_policy'], pool_drawdown=frozen['pool_drawdown'])
    slippage = Decimal(str(frozen['risk_policy']['slippage_bps']))
    for ruled in plan.legs:
        if ruled.executed_shares:
            assert ruled.settlement is not None
            expected = trading_costs.settle(ruled.side, ruled.code, ruled.executed_shares, closes[ruled.code], slippage)
            assert ruled.settlement == expected and ruled.cash_delta == expected.cash_delta
            assert expected.fees + expected.slippage_yuan == expected.known_cost
            if ruled.code == '515800':
                assert expected.transfer_fee == Decimal(0) and expected.stamp_tax == Decimal(0)
        else:
            assert ruled.settlement is None


# --- P3 liquidity shock gate & real market replay ---


def _market_snap(now, count=501, **extra):
    return {
        'limit_down_count': count, 'universe': 5000, 'eligible_count': 4800, 'unresolved_count': 0,
        'coverage': 'full', 'status': 'final', 'source': 'official exchange', 'as_of': now.isoformat(),
        'is_final': True, **extra,
    }


def _shock_quote(price=8.0, **extra):
    return {'price': price, 'source': 'sina', 'suspended': False, 'limit_down_locked': False, 'trading_status': 'trading', **extra}


def test_snapshot_boundary_and_freshness():
    now = datetime(2026, 9, 7, 10, 0, tzinfo=CST)
    assert risk.market_snapshot_status(_market_snap(now, 500), now)['complete']
    assert not risk.market_snapshot_status(_market_snap(now, 501, source='search result'), now)['lower_bound_confirmed']
    assert not risk.market_snapshot_status(_market_snap(now - timedelta(seconds=121), 500, is_final=False), now)['complete']
    assert risk.market_snapshot_status(_market_snap(now, 501), now)['limit_down_count'] == 501


@pytest.mark.parametrize('bad_snapshot', [
    lambda now: {'limit_down_count': 500, 'as_of': now.isoformat()},
    lambda now: _market_snap(now, source='news search'),
    lambda now: _market_snap(now - timedelta(seconds=121), is_final=False),
])
def test_untrusted_or_stale_501_cannot_start_defer(bad_snapshot):
    now = datetime(2026, 9, 7, 10, 0, tzinfo=CST)
    result = risk.liquidity_shock_gate({
        'stop_loss_triggered': True, 'stop_loss_20': 8, 'quote': _shock_quote(),
        'market_snapshot': bad_snapshot(now), 'now': now,
    })
    assert result['status'] == 'incomplete' and result['reason_code'] == 'market_snapshot_incomplete'


@pytest.mark.parametrize(('count', 'triggered', 'status'), [(500, True, 'clear'), (501, True, 'deferred'), (501, False, 'not_applicable')])
def test_only_second_stop_with_more_than_500_limit_downs_defers(count, triggered, status):
    now = datetime(2026, 9, 7, 10, 0, tzinfo=CST)
    result = risk.liquidity_shock_gate({
        'stop_loss_triggered': triggered, 'stop_loss_20': 8, 'quote': _shock_quote(),
        'market_snapshot': _market_snap(now, count), 'now': now,
    })
    assert result['status'] == status


def test_defer_is_one_shot_and_due_rechecks_price_and_recovery():
    now = datetime(2026, 9, 7, 10, 0, tzinfo=CST)
    first = risk.liquidity_shock_gate({
        'stop_loss_triggered': True, 'stop_loss_20': 8, 'quote': _shock_quote(),
        'market_snapshot': _market_snap(now), 'now': now,
    })
    assert first['status'] == 'deferred'
    due = now + timedelta(hours=24)
    done = risk.liquidity_shock_gate({
        'stop_loss_triggered': True, 'stop_loss_20': 8, 'quote': _shock_quote(7.9),
        'market_snapshot': _market_snap(due), 'now': due, 'existing_defer': first,
    })
    assert done['status'] == 'clear' and done['reason_code'] == 'stop_loss_20_reconfirmed'
    assert done['defer_started_at'] == first['defer_started_at']
    suspended = risk.liquidity_shock_gate({
        'stop_loss_triggered': True, 'stop_loss_20': 8, 'quote': _shock_quote(suspended=True),
        'market_snapshot': _market_snap(due), 'now': due, 'existing_defer': first,
    })
    assert suspended['status'] == 'untradeable' and suspended['defer_started_at'] == first['defer_started_at']
    recovered = risk.liquidity_shock_gate({
        'stop_loss_triggered': True, 'stop_loss_20': 8, 'quote': _shock_quote(8.01),
        'market_snapshot': _market_snap(due), 'now': due, 'existing_defer': {'defer_started_at': now.isoformat()},
    })
    assert (recovered['status'], recovered['action_eligible'], recovered['reason_code']) == ('clear', False, 'stop_loss_20_recovered')


@pytest.mark.parametrize('count', [500, 501])
@pytest.mark.parametrize('price', [8.5, 7.9])
def test_outstanding_defer_requires_a_verifiable_start(count, price):
    now = datetime(2026, 9, 7, 10, 0, tzinfo=CST)

    def gate(**existing):
        return risk.liquidity_shock_gate({'stop_loss_triggered': True, 'stop_loss_20': 8, 'quote': _shock_quote(price),
                                          'market_snapshot': _market_snap(now, count), 'now': now, **existing})

    starts = (None, 'bad', '2026-09-06', '20260906', '2026-09-06T10+08:00',
              '2026-09-07T10:01:00+08:00', '9999-12-31T00:00:00+08:00')
    for existing in ({}, {'original_stop_loss_20': 8}, *({'defer_started_at': start} for start in starts)):
        assert gate(existing_defer=existing) == dict(status='incomplete', action_eligible=False,
                                                    reason_code='defer_start_invalid')
    legacy = gate(existing_defer={'defer_started_at': '2026-09-06T10:00:00'})
    assert (legacy['status'], legacy['action_eligible']) == ('clear', price <= 8)
    assert gate(existing_defer={'defer_started_at': '2026-09-06T10:00:01'})['status'] == 'deferred'
    if price < 8:
        assert gate()['reason_code'] == ('price_stop2_liquidity_defer' if count > 500 else 'stop_loss_20_clear')
        assert gate(existing_defer=None) == gate()


def test_untradeable_never_becomes_a_sell_quantity():
    now = datetime(2026, 9, 7, 10, 0, tzinfo=CST)
    result = risk.liquidity_shock_gate({
        'stop_loss_triggered': True, 'stop_loss_20': 8, 'quote': _shock_quote(suspended=True),
        'market_snapshot': _market_snap(now, 500), 'now': now,
    })
    assert result['status'] == 'untradeable' and result['action_eligible'] is False and 'shares' not in result


def test_unresolved_stocks_that_could_cross_the_threshold_keep_the_snapshot_incomplete():
    now = datetime(2026, 9, 7, 10, 0, tzinfo=CST)
    assert risk.market_snapshot_status(_market_snap(now, 450, unresolved_count=50), now)['complete']
    assert not risk.market_snapshot_status(_market_snap(now, 450, unresolved_count=51), now)['complete']
    assert risk.market_snapshot_status(_market_snap(now, 501, unresolved_count=200), now)['lower_bound_confirmed']
    missing = _market_snap(now, 0)
    del missing['unresolved_count']
    for bad in (missing, _market_snap(now, 0, unresolved_count=201), _market_snap(now, 0, unresolved_count=-1)):
        assert not risk.market_snapshot_status(bad, now)['complete']


def test_computed_snapshot_sources_are_admitted_only_as_declared():
    def computed(ts, sources, final):
        value = _market_snap(ts, 10, is_final=final)
        del value['source']
        return value | {'sources': list(sources)}

    now = datetime(2026, 12, 4, 10, 0, tzinfo=CST)
    live, final = ('tushare.stk_limit', 'sina.hq'), ('tushare.stk_limit', 'tushare.daily')
    status = risk.market_snapshot_status
    assert status(computed(now - timedelta(seconds=120), live, False), now)['complete']
    assert status(computed(now + timedelta(seconds=5), live, False), now)['complete']
    assert status(computed(now.replace(hour=15), final, True), now.replace(hour=16))['complete']
    for bad in (
        computed(now, live, True),
        computed(now - timedelta(seconds=121), live, False),
        computed(now + timedelta(seconds=31), live, False),
        computed(now, live[::-1], False),
        computed(now, ('sina.hq',), False),
        computed(now, (*live, 'news'), False),
        computed(now - timedelta(days=1), final, True),
    ):
        assert not status(bad, now)['complete'], bad


def serve_day(monkeypatch, day, sina_text='', *, partial_halt=None):
    tables = {api: pd.read_csv(FIXTURES / 'tushare' / f'{day}-{api}.csv.gz', index_col='ts_code')
              for api in ('stk_limit', 'daily')}
    halts = pd.read_csv(FIXTURES / 'tushare' / f'{day}-suspend_d.csv', dtype=str)
    if partial_halt:
        halts.loc[halts.ts_code == partial_halt, 'suspend_timing'] = '13:00-13:30'
    monkeypatch.setattr(market, 'client', lambda: object())

    def full_table(pro, api, *, trade_date, fields):
        assert trade_date == day and set(fields.split(',')) - {'ts_code'} <= set(tables[api].columns)
        return tables[api]

    def retrying_query(pro, api, *, trade_date, suspend_type):
        assert (api, trade_date, suspend_type) == ('suspend_d', day, 'S')
        return halts

    monkeypatch.setattr(market, 'full_table', full_table)
    monkeypatch.setattr(market, 'retrying_query', retrying_query)
    request = MagicMock(return_value=httpx.Response(200, content=sina_text.encode('gbk')))
    monkeypatch.setattr(sina_quotes._CLIENT, 'get', request)
    return request


@pytest.mark.parametrize(('day', 'count', 'universe', 'eligible', 'shock'), [
    ('20261204', 67, 5582, 5578, False),
    ('20250407', 3038, 5406, 5391, True),
])
def test_published_close_sample_counts(monkeypatch, day, count, universe, eligible, shock):
    serve_day(monkeypatch, day)
    now = datetime.strptime(day + '16', '%Y%m%d%H').replace(tzinfo=CST)
    _, value = market.fetch_stop_review([], {}, now)
    assert (value['limit_down_count'], value['universe'], value['eligible_count']) == (count, universe, eligible)
    assert value['unresolved_count'] == 0 and value['is_final'] is True
    assert value['sources'] == ['tushare.stk_limit', 'tushare.daily']
    status = risk.market_snapshot_status(value, now)
    assert status['complete'] and status['lower_bound_confirmed'] is shock


def test_sina_close_lines_establish_tradability(monkeypatch):
    request = serve_day(monkeypatch, '20261204', SINA_CLOSE)
    now = datetime(2026, 12, 4, 16, 0, tzinfo=CST)
    codes = ['000530', '002717', '600036', '603213']
    quotes, _ = market.fetch_stop_review(codes, dict.fromkeys(codes), now)
    assert request.call_count == 1
    assert {code: (q.price, q.suspended, q.limit_down_locked, q.trading_status) for code, q in quotes.items()} == {
        '000530': (12.91, False, True, 'trading'),
        '002717': (0.45, True, False, 'suspended'),
        '600036': (42.18, False, False, 'trading'),
        '603213': (14.75, True, False, 'suspended'),
    }


@pytest.mark.parametrize('state,full_day,expected', [
    ('03', True, True),
    ('03', False, True),
    ('00', True, True),
    ('00', False, False),
    ('99', False, None),
])
def test_same_close_drives_stop_review_and_capital_ruling(tmp_path, monkeypatch, state, full_day, expected):
    code = '603213'
    now = datetime(2026, 12, 4, 16, tzinfo=CST)
    lines = SINA_CLOSE.replace('15:35:33,03,', f'15:35:33,{state},').replace('15:35:15,00,', '15:35:15,99,')
    serve_day(monkeypatch, '20261204', lines, partial_halt=None if full_day else '603213.SH')
    monkeypatch.setattr(db, 'now', lambda: now.isoformat())
    monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda *args: {now.date()})
    monkeypatch.setattr(capital_snapshot, 'market_breadth', lambda *args: None)
    quotes = sina_quotes.fetch_current_price_quotes([code])
    reviewed, _ = market.fetch_stop_review([code], quotes, now)
    assert reviewed[code].suspended is expected

    conn = db.migrate_database(tmp_path / 'app.db')
    try:
        principal = api_keys.authenticate(conn, api_keys.create(conn, 'structural-cost'))
        directory = tmp_path / 'account-evidence'
        sha = evidence.store(directory, b'fictional opening')
        book = conn, principal, directory, sha
        ledger.initialize(conn, principal, 'a', Opening(positions={code: 100}, cash='10000'),
                          now.replace(hour=9), directory, sha, tolerance=0)
        initialize(book, seeds=[seed(code=code)])
        ledger.bind_account(conn, 'a')
        seed_baseline(book)
        params = scoped_parameters(drawdown_halt_amount=15000, slippage_bps=10)
        manifest = registry.register(conn, params)
        registry.activate(conn, manifest['identity'], expected_id=0, request_id='fixture-policy', reason='test')
        snap = capital_snapshot.freeze(conn, candidate_codes=('002717', '600036', '000530'))
        codec = capital_recommendations.SNAPSHOT
        frozen = codec.validate_json(codec.dump_json(snap))
        holding = frozen.holdings[code]
        assert holding.close == 14.75 and holding.suspended is expected
        assert holding.sellable_shares == (100 if expected is False else 0)
        assert set(snap.candidate_closes) == {'600036'}
        sale = capital_material.rule(frozen, params, [Leg('sell', code, 100)])['legs'][0]
        assert sale['executed_shares'] == holding.sellable_shares
        if expected is not False:
            assert sale['reason_code'] == ('insufficient_sellable' if expected else 'tradability_unknown')
            assert ('停牌' if expected else '交易状态未确认') in sale['detail']
            buy = capital_material.rule(frozen, params, [Leg('buy', code, 100)])['legs'][0]
            assert buy['executed_shares'] == 0
            assert buy['reason_code'] == ('suspended' if expected else 'tradability_unknown')
    finally:
        conn.close()


def test_live_count_uses_fresh_trading_lines_only():
    floors = {'600036': 37.85, '000530': 12.91, '603213': 13.28, '002717': 0.43}
    lines = {line.split('=')[0][-6:]: line for line in SINA_CLOSE.splitlines() if 'hq_str_' in line}
    as_of = datetime(2026, 12, 4, 15, 35, 30, tzinfo=CST)
    prices, halted = market.live_prices(lines, as_of)
    assert prices == {'600036': 42.18, '000530': 12.91} and halted == {'603213', '002717'}
    value = market.limit_down_snapshot(floors, prices, halted, as_of=as_of, final=False)
    assert (value['limit_down_count'], value['eligible_count'], value['unresolved_count']) == (1, 2, 0)
    assert risk.market_snapshot_status(value, as_of)['complete']
    late = as_of + timedelta(seconds=100)
    prices, _ = market.live_prices(lines, late)
    assert set(prices) == {'000530'}
    assert market.limit_down_snapshot(floors, prices, halted, as_of=late, final=False)['unresolved_count'] == 1


def check_rows(rows, quotes, market_snapshot, now, defers=()):
    fields = ('id', 'code', 'name', 'cost_price', 'stop_loss_15', 'stop_loss_20')
    positions = [dict(zip(fields, row, strict=True)) for row in rows]
    for hid, ev, due in defers:
        row = next(p for p in positions if p['id'] == hid)
        row['alerts'] = [dict(opened_at=now, updated_at=now, reason_code='price_stop2_liquidity_defer',
                              reason='P3', evidence=ev, review_due=due, category='holding_deterioration',
                              level='red', status='active')]
    parsed = {code: PriceQuote(**asdict(q)) if q is not None else None for code, q in quotes.items()}
    return monitor_engine.evaluate_holdings_check([holding_facts(p, now.date()) for p in positions], parsed,
                                                  now=now, market_snapshot=market_snapshot).model_dump()


def review_and_evaluate(rows, now, defers=()):
    codes = [row[1] for row in rows]
    initial_quotes = sina_quotes.fetch_current_price_quotes(codes)
    quotes, value = market.fetch_stop_review(codes, initial_quotes, now)
    return check_rows(rows, quotes, value, now, defers)


def test_second_stop_on_a_normal_close_is_executable(monkeypatch):
    serve_day(monkeypatch, '20261204', SINA_CLOSE)
    result = review_and_evaluate([[1, '600036', '招商银行', 53.0, 45.0, 42.4]], datetime(2026, 12, 4, 16, 0, tzinfo=CST))
    check, = result['checks']
    assert check['p3']['status'] == 'clear' and check['p3']['action_eligible'] is True
    assert '建议立即止损' in check['status'] and '暂不可执行' not in check['status']


def test_second_stop_on_the_2025_04_07_shock_defers(monkeypatch):
    serve_day(monkeypatch, '20250407')
    close = float(pd.read_csv(FIXTURES / 'tushare' / '20250407-daily.csv.gz', index_col='ts_code').at['600036.SH', 'close'])
    now = datetime(2025, 4, 7, 16, 0, tzinfo=CST)
    q = sina_quotes.PriceQuote(close, '2025-04-07', '15:00:00', 'sina')
    _, value = market.fetch_stop_review(['600036'], {'600036': q}, now)
    rows = [[1, '600036', '招商银行', close * 1.3, close * 1.1, close * 1.05]]
    result = check_rows(rows, {'600036': q}, value, now)
    check, = result['checks']
    assert check['p3']['status'] == 'deferred' and check['p3']['reason_code'] == 'price_stop2_liquidity_defer'
    assert check['p3']['market_snapshot']['limit_down_count'] == 3038
    assert '暂不可执行' in check['status'] and 'P3:deferred' in check['status']


def test_locked_or_halted_holdings_are_untradeable(monkeypatch):
    serve_day(monkeypatch, '20261204', SINA_CLOSE)
    now = datetime(2026, 12, 4, 16, 0, tzinfo=CST)
    started = now - timedelta(hours=25)
    defer = json.dumps({'defer_started_at': started.isoformat(), 'original_price': 0.46, 'original_stop_loss_20': 0.5})
    rows = [[1, '000530', '冰山冷热', 17.0, 14.0, 13.0], [2, '002717', '*ST岭南', 0.7, 0.55, 0.5],
            [3, '603213', '镇洋发展', 19.0, 16.0, 15.0]]
    result = review_and_evaluate(rows, now, defers=[[2, defer, (started + timedelta(hours=24)).isoformat()]])
    assert {c['code']: (c['p3']['status'], c['p3']['reason_code']) for c in result['checks']} == {
        '000530': ('untradeable', 'quote_untradeable'),
        '002717': ('untradeable', 'review_quote_untradeable'),
        '603213': ('untradeable', 'quote_untradeable'),
    }
    assert all('暂不可执行' in c['status'] for c in result['checks'])


def test_a_bid_in_the_book_variant_is_not_locked_and_unpublished_limits(monkeypatch):
    variant = SINA_CLOSE.replace('0.000,12.910,180992513,2415721851.630,0,0.000,',
                                 '0.000,12.910,180992513,2415721851.630,100,12.900,')
    assert variant != SINA_CLOSE
    serve_day(monkeypatch, '20261204', variant)
    result = review_and_evaluate([[1, '000530', '冰山冷热', 17.0, 14.0, 13.0]], datetime(2026, 12, 4, 16, 0, tzinfo=CST))
    assert result['checks'][0]['p3']['status'] == 'clear'

    monkeypatch.setattr(market, 'client', lambda: object())
    monkeypatch.setattr(market, 'full_table', lambda *a, **kw: pd.DataFrame(columns=['down_limit']))
    monkeypatch.setattr(sina_quotes._CLIENT, 'get', lambda *a, **kw: pytest.fail('no quote request'))
    q = sina_quotes.PriceQuote(42.0, '2026-12-07', '08:50:00', 'sina')
    assert market.fetch_stop_review(['600036'], {'600036': q}, datetime(2026, 12, 7, 8, 50, tzinfo=CST)) == ({'600036': q}, None)
