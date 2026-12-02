"""v0 output parity using recorded canonical stop lines and explicit quote/time variants.

000963's 24.824/23.364 lines are the existing post-dividend fixture in
policy_v0/monitor/test_stop_alert.py. Prices and times below are boundary variants,
not new financial observations or a broker acceptance run.
"""
from copy import deepcopy
import subprocess
import sys

import pytest

from a_share_research.policy import stop_evaluation
from a_share_research.policy.stop_state import StopState, validate_state
from a_share_research.policy.v0 import domain, market_quotes, risk_budget
from support.evaluations import STOP1
from support.evaluations import stop_bundle as bundle


def evaluate(value):
    return stop_evaluation.evaluate(value, value['risk_policy'])


@pytest.mark.parametrize('price,level', [(26.21, None), (25.50, 'near'), (24.824, 'stop1'), (23.0, 'stop2')])
def test_canonical_stop_boundary_output_and_state(price, level):
    value = bundle(price)
    result = evaluate(value)
    assert result['exit_code'] == 0
    assert result['alerts'] == ([] if level is None else [dict(code='000963', level=level)])
    assert result['status'] == ('no_alerts' if level is None else 'alerts')


@pytest.mark.parametrize('now,quote_time,status', [
    ('2026-10-22T12:00:00+08:00', '10:30:00', 'outside_session'),
    ('2026-10-24T10:31:00+08:00', '10:30:00', 'outside_session'),
    ('2026-10-22T15:00:01+08:00', '15:00:00', 'outside_session'),
    ('2026-10-22T10:45:00+08:00', '10:30:00', 'alerts'),
    ('2026-10-22T10:45:01+08:00', '10:30:00', 'unavailable'),
    ('2026-10-22T10:15:00+08:00', '10:30:00', 'alerts'),
    ('2026-10-22T10:14:59+08:00', '10:30:00', 'unavailable'),
    ('2026-10-22T02:31:00+00:00', '10:30:00', 'alerts'),
])
def test_clock_and_absolute_fifteen_minute_window_semantics(now, quote_time, status):
    value = bundle(now=now, quote_time=quote_time)
    result = evaluate(value)
    assert result['status'] == status


@pytest.mark.parametrize('change', [dict(quote_date='2026-10-21'), dict(quote_time=None), dict(price=0.),
                                  dict(conflicted=True), dict(source=''), dict(quote_time='invalid')])
def test_unusable_quote_fails_visibly_without_advancing_state(change):
    value = bundle(state={'date': '2026-10-22', 'levels': {'000963': 'near'}})
    value['quotes']['000963'].update(change)
    result = evaluate(value)
    assert result['status'] == 'unavailable' and result['exit_code'] == 1
    assert result['state'] == {'date': '2026-10-22', 'levels': {'000963': 'near'}}


def test_duplicate_same_level_suppressed_but_worse_level_and_next_day_alert():
    near = evaluate(bundle(25.50))
    for price, day, expected in [(25.50, '2026-10-22', []), (24.0, '2026-10-22', ['stop1']),
                                 (25.50, '2026-10-23', ['near'])]:
        value = bundle(price, now=f'{day}T10:31:00+08:00', state=near['state'])
        value['quotes']['000963']['quote_date'] = day
        result = evaluate(value)
        assert [a['level'] for a in result['alerts']] == expected


def test_missing_empty_and_partial_quotes_and_duplicate_rows_preserve_semantics():
    for kind in ('empty', 'missing', 'partial', 'duplicate'):
        value = bundle()
        if kind == 'empty':
            value['holdings'] = []
        elif kind == 'missing':
            value['quotes'] = {}
        elif kind == 'partial':
            # Missing-quote structural variant; no new financial assertion.
            value['holdings'].append(value['holdings'][0] | {'code': '600036'})
        else:
            value['holdings'].append(value['holdings'][0] | {'stop_loss_15': STOP1 + 1})
        result = evaluate(value)
        assert result['exit_code'] == (1 if kind == 'missing' else 0)


@pytest.mark.parametrize('value', [None, [], {'date':None}, {'date':'2026-02-30'}, {'date':'20261022'},
                                  {'levels':None}, {'levels':{'':'near'}}, {'levels':{' ':'near'}},
                                  {'levels':{'000963':'invalid'}}, {'unknown':True}])
def test_state_strict_boundary_rejects_corruption(value):
    with pytest.raises(ValueError): validate_state(value)


def test_state_preserves_omitted_fields_and_copies_values():
    assert validate_state({}) == {}
    assert StopState().model_dump(mode='json',exclude_unset=True) == {}
    old = {'date':'2026-10-22','levels':{'000963':'stop1'}}
    result = validate_state(old)
    result['levels']['000963'] = 'stop2'
    assert old['levels']['000963'] == 'stop1'


@pytest.mark.parametrize('mutation', [
    lambda v: v.update(now='2026-10-22T10:31:00'),
    lambda v: v.update(extra=True),
    lambda v: v['holdings'][0].update(extra=True),
    lambda v: v['holdings'][0].update(stop_loss_15=True),
    lambda v: v['quotes']['000963'].update(price=float('nan')),
    lambda v: v['quotes']['000963'].update(price='24.0'),
])
def test_bundle_rejects_untyped_or_nonfinite_input(mutation):
    value = bundle()
    mutation(value)
    with pytest.raises(ValueError): evaluate(value)


def test_policy_identity_and_validity_window_are_checked():
    from support.policy import scoped_parameters
    value = bundle()
    with pytest.raises(ValueError,match='does not match'):
        stop_evaluation.evaluate(value,risk_budget.policy(3.0))
    for params in (scoped_parameters(effective_from='2026-11-01T00:00:00+08:00'),
                   scoped_parameters(confirmed_at='2026-11-01T00:00:00+08:00'),
                   scoped_parameters(effective_to='2026-10-01T00:00:00+08:00')):
        value['risk_policy'] = params
        with pytest.raises(ValueError,match='not effective'): evaluate(value)


def test_evaluation_does_not_read_a_clock_database_file_or_provider(monkeypatch):
    value = bundle()
    before = deepcopy(value)
    def forbidden(*args,**kwargs): pytest.fail('pure stop evaluation must not read outside its bundle')
    monkeypatch.setattr(domain,'cst_now',forbidden)
    monkeypatch.setattr(market_quotes,'fetch_current_price_quotes',forbidden)
    assert evaluate(value) == evaluate(value)
    assert value == before


def test_stop_state_import_does_not_load_policy_runtime():
    code = "from a_share_research.policy.stop_state import StopState; import sys; assert not any(m.startswith(('a_share_research.policy.v0','pandas','tushare')) for m in sys.modules)"
    result = subprocess.run([sys.executable,'-c',code],capture_output=True,text=True,timeout=10)
    assert result.returncode == 0, result.stderr
