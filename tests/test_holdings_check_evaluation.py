"""Holdings check and state-machine tests, not investment evidence.

The 500/501 values in ``market`` are explicitly synthetic boundaries; the archived
samples below are counts computed from real TuShare and Sina captures.
"""
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timezone
import json

import pytest

from a_share_research.policy import holdings_check
from a_share_research.policy.v0 import risk_budget
from a_share_research.policy.v0.market_quotes import PriceQuote

NOW = '2026-09-07T11:00:00+08:00'
START = '2026-09-07T10:00:00+08:00'
DUE = '2026-09-08T10:00:00+08:00'


def bundle(price=40.):
    return dict(risk_policy=risk_budget.policy(), now=NOW,
                holdings=[[1, '600036', '招商银行', 40., 34., 32.]], defers=[],
                quotes={'600036': asdict(PriceQuote(price, '2026-09-07', '11:00:00', 'sina', False, False, 'trading'))},
                market_snapshot=None)


def active(value):
    value['defers'] = [[1, json.dumps(dict(defer_started_at=START, review_due=DUE, original_price=31, original_stop_loss_20=32)), DUE]]
    return value


def evaluate(value):
    return holdings_check.evaluate(value, value['risk_policy'])


def market(value, count):
    value['market_snapshot'] = dict(limit_down_count=count, universe=5000, eligible_count=4800, unresolved_count=0,
                                  coverage='full', status='final', source='official exchange', as_of=value['now'], is_final=True)
    return value


@pytest.mark.parametrize('deferred', [False, True])
def test_normal_and_deferred_checks_use_the_captured_stop_lines(deferred):
    value = active(bundle(31.)) if deferred else bundle()
    original = deepcopy(value)
    result = evaluate(value)
    assert result['status'] == 'ready' and value == original
    check, = result['checks']
    assert check['is_alert'] is deferred
    assert check['p3']['status'] == ('deferred' if deferred else 'not_applicable')
    assert '招商银行(600036)' in result['stdout']
    assert ('暂不可执行' in result['stdout']) is deferred


def test_no_holdings_keeps_closed_defers_without_fetch_inputs():
    value = bundle()
    value.update(holdings=[], quotes={}, defers=[[99, 'malformed', DUE]])
    assert evaluate(value) == dict(status='no_holdings', exit_code=0, stdout='暂无持仓\n', stderr='', checks=[])


def test_old_timestamp_and_missing_quote_remain_observations():
    value = bundle(31.)
    value['quotes']['600036']['quote_date'] = '2026-09-04'
    result = evaluate(value)
    assert '上一交易日收盘价观察提醒' in result['stdout']
    assert result['checks'][0]['is_alert'] is False
    value['quotes']['600036'] = None
    result = evaluate(value)
    assert '无实时价格' in result['stdout'] and result['checks'][0]['is_alert'] is False
    assert evaluate(active(value))['checks'][0]['p3']['reason_code'] == 'quote_or_stop_line_missing'


@pytest.mark.parametrize('price,locked,reason', [(31., False, 'stop_loss_20_reconfirmed'),
    (33., False, 'stop_loss_20_recovered'), (31., True, 'review_quote_untradeable')])
def test_persisted_defer_at_24_hours(price, locked, reason):
    value = active(bundle(price))
    value['now'] = DUE
    value['quotes']['600036'].update(quote_date='2026-09-08', quote_time='10:00:00', limit_down_locked=locked)
    result = evaluate(value)['checks'][0]['p3']
    assert result['reason_code'] == reason
    assert result['defer_started_at'] == START
    assert result['action_eligible'] is (reason == 'stop_loss_20_reconfirmed')


def test_review_due_fallback_and_malformed_evidence(monkeypatch):
    from a_share_research.policy.v0 import risk_gates
    original = risk_gates.liquidity_shock_gate
    seen = []
    def record(payload):
        seen.append(payload['existing_defer'])
        return original(payload)
    monkeypatch.setattr(risk_gates, 'liquidity_shock_gate', record)
    value = bundle(31.)
    value['defers'] = [[1, json.dumps({'defer_started_at': START}), DUE]]
    assert evaluate(value)['checks'][0]['p3']['status'] == 'deferred'
    assert seen[-1] == dict(defer_started_at=START, review_due=DUE)
    for evidence in ('malformed', '[]', None):
        value['defers'] = [[1, evidence, DUE]]
        assert evaluate(value)['checks'][0]['p3']['status'] == 'incomplete'
    assert seen[-1] == {'review_due': DUE}


def test_structural_market_boundary_not_live_evidence():
    assert evaluate(market(bundle(31.), 500))['checks'][0]['p3']['status'] == 'clear'
    assert evaluate(market(bundle(31.), 501))['checks'][0]['p3']['status'] == 'deferred'
    assert evaluate(bundle(31.))['checks'][0]['p3']['status'] == 'incomplete'


def test_explicit_timezone_conversion():
    value = bundle()
    expected = evaluate(value)
    value['now'] = datetime.fromisoformat(NOW).astimezone(timezone.utc).isoformat()
    assert evaluate(value) == expected


@pytest.mark.parametrize('mutation', [
    lambda b: b.update(fundamentals={'600036': None}),
    lambda b: b['holdings'].append(deepcopy(b['holdings'][0])),
    lambda b: b['holdings'][0].__setitem__(3, float('nan')),
])
def test_invalid_boundary(mutation):
    value = bundle()
    mutation(value)
    with pytest.raises(ValueError):
        evaluate(value)


def test_policy_identity_effectiveness_and_holding_order():
    value = bundle()
    with pytest.raises(ValueError, match='registered parameters'):
        holdings_check.evaluate(value, value['risk_policy'] | {'policy_id':'other'})
    value['risk_policy'].update(effective_from='2026-09-08T00:00:00+08:00', confirmed_at=START)
    with pytest.raises(ValueError, match='not effective'):
        evaluate(value)
    value = bundle()
    value['holdings'].append([2,'000001',None,10.,8.5,8.])
    value['quotes']['000001'] = None
    with pytest.raises(ValueError, match='ordered'):
        evaluate(value)

@pytest.mark.parametrize('cost', [None, 0., -10.])
def test_unused_nullable_cost_preserves_output(cost):
    value = bundle()
    expected = evaluate(value)
    value['holdings'][0][3] = cost
    assert evaluate(value) == expected


def test_missing_quote_with_nullable_stops_preserves_legacy_observation():
    value = bundle()
    value['quotes']['600036'] = None
    expected = evaluate(value)
    value['holdings'][0][3:] = [None, None, None]
    assert evaluate(value) == expected
    assert '无实时价格' in expected['stdout']


@pytest.mark.parametrize('stop15,stop20', [(0., 0.), (-1., -2.)])
def test_zero_negative_stops_preserve_legacy_format(stop15, stop20):
    # Nullable/nonpositive stored fields are structural schema variants, not policy recommendations.
    value = bundle()
    value['holdings'][0][4:] = [stop15, stop20]
    result = evaluate(value)
    assert f'{stop15:.3f}' in result['stdout'] and f'{stop20:.3f}' in result['stdout']
    assert result['checks'][0]['is_alert'] is False


def test_fresh_quote_with_missing_stop_rejects_uncalculable_input():
    value = bundle()
    value['holdings'][0][4] = None
    with pytest.raises(ValueError, match='legacy calculation'):
        evaluate(value)


def test_json_evidence_nonfinite_result_rejected_at_evaluation_boundary():
    value = active(bundle(31.))
    value['defers'][0][1] = json.dumps(dict(defer_started_at=START, original_price=float('nan')))
    with pytest.raises(ValueError, match='finite JSON'):
        evaluate(value)


# Archived from real captures: market_quotes.fetch_stop_review over the TuShare
# stk_limit/daily/suspend_d samples in tests/policy_v0/fixtures/tushare, and the Sina
# close lines of 2026-12-04 in tests/policy_v0/fixtures/sina/20261204-close-review.txt.
def _final(day, count, universe, eligible):
    return dict(limit_down_count=count, universe=universe, eligible_count=eligible, unresolved_count=0,
                coverage='full', status='final', sources=['tushare.stk_limit', 'tushare.daily'],
                as_of=f'{day}T15:00:00+08:00', is_final=True)


CLOSE_20261204 = _final('2026-12-04', 67, 5582, 5578)
SHOCK_20250407 = _final('2025-04-07', 3038, 5406, 5391)
SINA_20261204 = {
    '600036': PriceQuote(42.18, '2026-12-04', '15:34:58', 'sina', False, False, 'trading', 42.05),
    '000530': PriceQuote(12.91, '2026-12-04', '15:35:15', 'sina', False, True, 'trading', 14.34),
    '603213': PriceQuote(14.75, '2026-12-04', '15:35:33', 'sina', True, False, 'suspended', 14.75),
}


def archived(now, code, stop_20, quote, snapshot):
    value = bundle()
    value.update(now=now, holdings=[[1, code, None, stop_20 * 1.25, stop_20 * 1.07, stop_20]],
                 quotes={code: asdict(quote)}, market_snapshot=snapshot)
    return evaluate(value)['checks'][0]


def test_archived_normal_close_keeps_the_stop_executable():
    check = archived('2026-12-04T16:00:00+08:00', '600036', 42.4, SINA_20261204['600036'], CLOSE_20261204)
    assert (check['p3']['status'], check['p3']['reason_code']) == ('clear', 'stop_loss_20_clear')
    assert '建议立即止损' in check['status'] and '暂不可执行' not in check['status']


def test_archived_2025_04_07_shock_defers_for_24_hours():
    # 600036 closed at 40.83 that day (TuShare daily).
    quote = PriceQuote(40.83, '2025-04-07', '15:00:00', 'sina', False, False, 'trading')
    check = archived('2025-04-07T16:00:00+08:00', '600036', 42.4, quote, SHOCK_20250407)
    assert (check['p3']['status'], check['p3']['review_due']) == ('deferred', '2025-04-08T16:00:00+08:00')
    assert 'P3:deferred(price_stop2_liquidity_defer)' in check['status'] and '建议立即止损' not in check['status']


@pytest.mark.parametrize('code,stop_20', [('000530', 13.), ('603213', 15.)])
def test_archived_locked_or_halted_holding_is_untradeable(code, stop_20):
    check = archived('2026-12-04T16:00:00+08:00', code, stop_20, SINA_20261204[code], CLOSE_20261204)
    assert (check['p3']['status'], check['p3']['action_eligible']) == ('untradeable', False)
    assert 'P3:untradeable(quote_untradeable)' in check['status']
