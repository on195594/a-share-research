"""Production captures remain in the private evidence directory. Replay each against the live pure engines."""
from datetime import date, datetime
from decimal import Decimal
import gzip
import json
import os
from pathlib import Path
import re

import pytest

from a_share_research.account.positions import Cycle
from a_share_research.account.reconciliation import Event
from a_share_research.core.market_data import MarketDataResult, SHANGHAI_TZ
from a_share_research.core.trading_costs import COMMISSION_RATE, STAMP_TAX_RATE
from a_share_research.policy import monitor_engine as engine
from a_share_research.policy.domain import PriceQuote
from a_share_research.policy.models import DailyDropEscalation, L3Escalation, StopState
from policy.helpers import holding_facts


SOURCE = Path(os.environ.get('POLICY_SAMPLES', Path.home() / '.local/share/a-share-research-evaluations/policy-samples/policy-evaluations-20261120.json.gz'))
if not SOURCE.exists() and not os.environ.get('REQUIRE_POLICY_SAMPLES'):
    pytest.skip(f'private policy samples not found: {SOURCE}', allow_module_level=True)
with gzip.open(SOURCE, 'rt', encoding='utf-8') as stream:
    SAMPLES = json.load(stream)


# Manually verified post-1bd3409/6d392ab wording for archived breached stop lines (never call production stop_phrase).
# 华东医药(000963) 2026-11-20 policy.stop_alert-447: (24.824 - 24.76) / 24.824 = 0.2578...% -> 0.3%.
ARCHIVED_BREACH_WORDING = {
    '现价24.76 已跌破第一档止损24.824': '现价24.76，跌破第一档止损（低于止损线 0.3%），止损线24.824',
}


def reword_stop_lines(stdout):
    """Archived stdout predates 1bd3409/6d392ab. Rewrite only stop fragments using fixed verified text."""
    stdout = re.sub(r'（止损15%:([\d.]+) 20%:([\d.]+)）', r'（第一档止损 \1，第二档 \2）', stdout)
    return re.sub(r'现价[\d.]+ 已跌破第.档止损[\d.]+', lambda m: ARCHIVED_BREACH_WORDING[m[0]], stdout)


def reword_checkpoint(prompt):
    """Archived prompts capped the first purchase; the checkpoint is now a pacing reference with the same threshold."""
    detail = re.sub(r'动作上限为首批（.*?）；加仓检查点：(.*?)（参考，不阻止首批）；.*?未披露不视为未达到。',
                    r'加仓检查点（分批参考）：\1，未披露不视为未达到。', prompt['detail'])
    return prompt | {'detail': detail}


def assert_values(current, archived):
    """Compare nested evidence including list cardinality; allow float-to-Decimal arithmetic roundoff only."""
    if isinstance(archived, dict):
        assert current.keys() == archived.keys()
        for key, value in archived.items():
            assert_values(current[key], value)
    elif isinstance(archived, list):
        for actual, expected in zip(current, archived, strict=True):
            assert_values(actual, expected)
    elif isinstance(archived, bool):
        assert current is archived
    elif isinstance(archived, (float, int)):
        assert not isinstance(current, bool)
        assert float(current) == pytest.approx(archived, rel=1e-13, abs=1e-10)
    elif isinstance(archived, str) and archived.endswith('+00:00') and isinstance(current, str):
        assert datetime.fromisoformat(current) == datetime.fromisoformat(archived)
    else:
        assert current == archived


def assert_account_evidence(current, recorded, bundle, cash, quotes):
    evidence = bundle['denominator_evidence']
    archived = recorded['account']
    assert_values({k: archived[k] for k in evidence}, evidence)
    assert_values(bundle['portfolio_value'], archived['portfolio_value'])
    # These undated account totals are replayed as cash plus timestamped position quotes.
    assert evidence['portfolio_value_as_of'] is None
    assert (evidence['denominator_freshness_status'], evidence['denominator_requires_review']) == ('unknown', True)
    source = {'account_observation': 'ledger_cash_and_quotes',
              'account_batch': 'ledger_cash_and_quotes'}[evidence['portfolio_value_source']]
    quote_time = max(datetime.fromisoformat(quotes[h['code']].quote_as_of).replace(tzinfo=SHANGHAI_TZ)
                     for h in bundle['local']['holdings'])
    mapped = archived | dict(portfolio_value_source=source, portfolio_value_as_of=quote_time.isoformat(),
                             portfolio_value_recorded_at=bundle['now'], denominator_freshness_status='as_of_provided',
                             denominator_requires_review=False)
    account = current.account.model_dump(mode='json')
    assert_values({k: account[k] for k in mapped}, mapped)
    assert current.account.ledger_cash == cash

    manifest = recorded['manifest']
    suffix = '+policy_file' if evidence['denominator_components']['off_account_strategy_cash'] else ''
    assert manifest['denominator_source'] == evidence['portfolio_value_source'] + suffix
    assert manifest['sources']['local_state'] == 'sqlite_read_only'
    sources = manifest['sources'] | {'local_state': 'account_ledger'}
    # Subagent count, fallback, owners and timings belonged to the old runner.
    expected = {k: v for k, v in manifest.items()
                if k not in ('research_subagents', 'fallback_reason', 'owners', 'stage_timings_ms')}
    assert_values(current.manifest, expected | dict(denominator_source=source + suffix, sources=sources))


def assert_snapshot(current, recorded):
    view = current.model_dump(mode='json')
    for k in ('action_status', 'review_status', 'data_status', 'valuation_status', 'stop_reason',
              'requires_user_confirmation', 'as_of', 'quote_coverage', 'industry_context'):
        assert_values(view[k], recorded[k])
    for signal, old in zip(current.escalations, recorded['escalations'], strict=True):
        assert (signal.code, signal.reason_code, signal.candidate) == (old['code'], old['reason_code'], old['candidate'])
        if isinstance(signal, DailyDropEscalation):
            detail = f"daily change {signal.change_pct:.2f}% is at or below -3%"
        elif isinstance(signal, L3Escalation) and signal.reason_code == 'l3_watch':
            detail = (f"L3 condition {signal.condition_id} is watch (as_of {signal.as_of}, "
                      f"next_review {signal.next_review}); no new risk")
            assert signal.evidence_cadence == old['evidence_cadence']
        else:
            assert isinstance(signal, L3Escalation) and signal.reason_code == 'l3_candidate'
            detail = f"L3 state requires verification ({signal.contract})"
        assert detail == old['detail']
    for gap, old in zip(current.data_gaps, recorded['data_gaps'], strict=True):
        original_action = {'supply_industry_comparison': 'supply a same-day industry comparison',
                           'supply_active_thesis': 'active thesis version missing',
                           'repair_l3_contract': f'L3 condition {gap.condition_id} contract invalid'}
        assert (gap.code, gap.field, original_action[gap.action_code]) == (old['code'], old['field'], old['minimum_action'])
    for row, expected in zip(view['holdings'], recorded['holdings'], strict=True):
        assert row['cycle_id'] == f"legacy:{expected['id']}"
        assert row['valuation_framework'] == expected.get('valuation_framework', expected['framework'])
        for key in expected.keys() - {'id', 'tier'}:
            assert_values(row[key], expected[key])
        assert_values({k: row['tier'][k] for k in expected['tier']}, expected['tier'])
    assert_values(view['research'], recorded['research'])
    assert_values(view['review_prompts'], [reword_checkpoint(p) for p in recorded['review_prompts']])


def assert_card_comparisons(research, card_result):
    # Raw cards contain scenario returns. The engine derives opportunity costs and prompts.
    cards = {card['code']: card for card in card_result.get('cards', [])}
    for comparison in research['opportunity_costs']:
        holding = cards[comparison['holding']['code']]['current']['valuation']
        candidate = cards[comparison['candidate']['code']]['current']['valuation']
        annual_cost = (STAMP_TAX_RATE + 2 * COMMISSION_RATE) / candidate['horizon']
        advantage = candidate['neutral_return_without_dividends'] - holding['annual_returns']['中性'] - annual_cost
        assert_values(comparison['annual_switch_cost'], annual_cost)
        assert_values(comparison['net_advantage'], advantage)


def dividend_history_cycle(facts, recorded):
    assert (facts.cycle.code, facts.cycle.shares) == (recorded['code'], recorded['current_shares'])
    shares = 0
    steps = []
    for index, (kind, day, quantity, price, fees, tax, cash, _) in enumerate(recorded['events']):
        if kind == 'adjustment' and not quantity:
            continue  # Archived cost corrections have no share or cash effect on entitlement.
        event = Event(kind=kind, code=facts.cycle.code, occurred_at=day + 'T00:00:00+08:00',
                      shares=quantity or 0, price=price or 0, cash=cash or 0, fees=fees or 0, tax=tax or 0)
        step = engine.CycleEvent(event=event, business_id=str(index), before_shares=shares,
                                 before_cost=facts.cycle.cost_price)
        steps.append(step)
        shares = step.after_shares
    return engine.CycleFacts(cycle=facts.cycle, analysis=facts.analysis, events=steps)


@pytest.mark.parametrize('sample', SAMPLES, ids=lambda row: f"{row['action']}-{row['id']}")
def test_policy_sample(sample):
    action, bundle, expected = sample['action'], sample['input'], sample['result']
    now = datetime.fromisoformat(bundle['now'])
    quotes = {k: PriceQuote.model_validate(q) if q else None for k, q in bundle['quotes'].items()}
    if action == 'policy.stop_alert':
        cycles = [holding_facts(h, now.date()) for h in bundle['holdings']]
        result = engine.evaluate_stop_alert(cycles, quotes, now=now,
                                            previous_state=StopState.model_validate(bundle['previous_state']))
        assert result.status == expected['status']
        assert result.text == reword_stop_lines(expected['stdout'])
        assert result.state.model_dump(mode='json') == StopState.model_validate(expected['state']).model_dump(mode='json')
        assert [a.model_dump() for a in result.alerts] == expected['alerts']
    elif action == 'policy.holdings_check':
        fields = ('id', 'code', 'name', 'cost_price', 'stop_loss_15', 'stop_loss_20')
        cycles = [holding_facts(dict(zip(fields, h, strict=True)), now.date()) for h in bundle['holdings']]
        result = engine.evaluate_holdings_check(cycles, quotes, now=now, market_snapshot=bundle['market_snapshot'])
        assert result.status == expected['status']
        assert result.text == reword_stop_lines(expected['stdout'])
        assert_values(result.checks, [{k: v for k, v in h.items() if k != 'holding_id'}
                                     | {'cycle_id': f"legacy:{h['holding_id']}", 'status': reword_stop_lines(h['status'])}
                                     for h in expected['checks']])
    else:
        assert action in ('policy.monitor', 'policy.daily_brief')
        cycles = [holding_facts(h, now.date()) for h in bundle['local']['holdings']]
        # Archived inputs froze the account value, modern inputs freeze cash and prices.
        investments = sum(f.cycle.shares * quotes[f.cycle.code].price for f in cycles)
        cash = Decimal(str(bundle['denominator_evidence']['denominator_components']['account_value'])) - investments
        # The capture recorded only the number of closed positions. Their identities never enter valuation.
        closed = [engine.CycleFacts(cycle=Cycle(cycle_id=f'closed:{i}', code=cycles[0].cycle.code, shares=0,
                  cost_price=1, buy_date=now.date(), exit_date=now.date())) for i in range(bundle['local']['closed_count'])]
        current = engine.evaluate_monitor([*cycles, *closed], quotes, ledger_cash=cash, risk_policy=bundle['risk_policy'],
                                          account_scope=bundle['denominator_evidence']['account_scope'], now=now,
                                          industry_result=MarketDataResult(**engine.drop_retired_result_fields(bundle['industry_result'])),
                                          research_result=bundle['research_result'])
        recorded = expected.get('snapshot', expected)
        assert_snapshot(current, recorded)
        assert_account_evidence(current, recorded, bundle, cash, quotes)
        assert_card_comparisons(current.research, bundle['research_result'])
        if action == 'policy.daily_brief':
            histories = {d['code']: engine.DividendHistory.model_validate(d['provider']) for d in bundle['dividends']}
            by_code = {f.cycle.code: f for f in cycles}
            histories_and_events = [dividend_history_cycle(by_code[d['code']], d) for d in bundle['dividends']]
            dividends = engine.check_unrecorded_dividends(histories_and_events, histories,
                                                          today=date.fromisoformat(bundle['dividend_today']))
            assert_values(dividends.model_dump(mode='json', exclude={'checked_through'}), expected['dividends'])
            brief = engine.evaluate_daily_brief(current, dividends, today=date.fromisoformat(bundle['brief_today']))
            assert brief.status == expected['status']
            assert bool(brief.text) == bool(expected['stdout'])


def test_stop_alert_447_huadong_2402_variant_catches_price_denominator():
    # Minimal marked variant of archived policy.stop_alert-447 (华东医药 000963, stop1=24.824):
    # substitute only quote price 24.76 -> 24.02 (from 2026-12-03 evaluation 1316, also in test_overview.py)
    # because 24.76/24.824 rounds to 0.3% under both /stop and /price, whereas 24.02/24.824 gives 3.2% vs 3.3%.
    sample = next(row for row in SAMPLES if row['action'] == 'policy.stop_alert' and row['id'] == 447)
    bundle, expected = sample['input'], sample['result']
    now = datetime.fromisoformat(bundle['now'])
    cycles = [holding_facts(h, now.date()) for h in bundle['holdings']]
    quotes = {k: PriceQuote.model_validate(q) if q else None for k, q in bundle['quotes'].items()}
    quotes['000963'] = quotes['000963'].model_copy(update={'price': Decimal('24.02')})
    result = engine.evaluate_stop_alert(cycles, quotes, now=now,
                                        previous_state=StopState.model_validate(bundle['previous_state']))
    assert result.status == expected['status']
    assert result.state.model_dump(mode='json') == StopState.model_validate(expected['state']).model_dump(mode='json')
    assert [a.model_dump() for a in result.alerts] == expected['alerts']
    assert result.text == (
        '🚨 止损预警 华东医药(000963) 现价24.02，跌破第一档止损（低于止损线 3.2%），止损线24.824（10:10:51，sina）\n'
        '按 a-share 的生效政策复核止损与 L3；预警不等于自动卖出。\n'
    )
