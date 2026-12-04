"""Replay captured monitor evidence; boundary variants are not financial evidence."""
from copy import deepcopy
from datetime import date
import json
from pathlib import Path

import pytest

from a_share_research import gate
from a_share_research.policy import derived
from a_share_research.policy.v0 import monitor_research

FIXTURES = Path(__file__).parent / 'policy_v0/fixtures/monitor'


@pytest.fixture
def snapshot():
    return json.loads((FIXTURES / 'agent-behavior-snapshots.json').read_text())['no_action']


def bundle(snapshot, **proposal):
    return dict(risk_policy=deepcopy(snapshot['account']['risk_policy']), snapshot=deepcopy(snapshot),
                monitor_evaluation=dict(id=1, input_hash='a' * 64, result_hash=gate.digest(snapshot)),
                proposal=dict(code='600900', price=29.5, framework='A', cash=None) | proposal)


def evaluate(value):
    return derived.evaluate_position(value, value['risk_policy'])


def test_exact_stdout_and_immutability(snapshot):
    value = bundle(snapshot)
    original = deepcopy(value)
    result = evaluate(value)
    assert value == original
    assert result['status'] == 'ready' and result['exit_code'] == 0
    assert result['stderr'] == ''
    sizing = result['sizing']
    assert json.loads(result['stdout']) == sizing
    assert sizing['max_shares'] == 300
    assert sizing['risk_per_share'] == pytest.approx(29.5 - 23.6)
    assert sizing['limits'] == {'single_stock_remaining': 2000., 'portfolio_remaining': 7700.}
    assert sizing['binding_limit'] == 'single_stock_remaining'
    assert [(t['stage'], t['cumulative_shares']) for t in sizing['tranches']] == [
        ('1/3', 100), ('2/3', 200), ('1', 300)]
    assert sizing['action_status'] == 'not_formed' and sizing['execution_status'] == 'not_checked'


def test_existing_risk_cash_and_board_lots(snapshot):
    existing = evaluate(bundle(snapshot, code='600000', price=12.3, framework='B'))['sizing']
    assert existing['existing_position_stop_risk'] == 300
    assert existing['limits']['single_stock_remaining'] == 1700
    assert existing['max_shares'] * existing['risk_per_share'] <= 1700
    assert evaluate(bundle(snapshot, code='688578', price=83.))['sizing']['max_shares'] == 0
    # Explicit policy/cash boundary variants of the recorded account.
    snapshot['account']['risk_policy'].update(policy_id='personal', max_position_risk_pct=6., max_portfolio_risk_pct=18.)
    star = evaluate(bundle(snapshot, code='688578', price=83.))['sizing']
    assert star['max_shares'] == 300
    assert [t['cumulative_shares'] for t in star['tranches']] == [0, 200, 300]
    cash = evaluate(bundle(snapshot, cash=5000.))['sizing']
    assert cash['binding_limit'] == 'cash' and cash['max_shares'] == 100
    assert [t['cumulative_shares'] for t in cash['tranches']] == [0, 0, 100]
    assert evaluate(bundle(snapshot, cash=0.))['sizing']['max_shares'] == 0


def test_portfolio_budget_below_one_lot(snapshot):
    snapshot['account'].update(total_stop_risk=7900., known_stop_risk_lower_bound=7900., total_stop_risk_pct=7.9)
    tight = evaluate(bundle(snapshot))['sizing']
    assert tight['binding_limit'] == 'budget_below_one_lot' and tight['max_shares'] == 0
    assert [t['cumulative_shares'] for t in tight['tranches']] == [0, 0, 0]


def test_incomplete_risk_cannot_clear_review_for_sizing(snapshot):
    snapshot['account'].update(total_stop_risk=None, total_stop_risk_pct=None, risk_budget_status=None)
    with pytest.raises(ValueError, match='unknown holding risk budget'):
        evaluate(bundle(snapshot))


def test_star_restriction_only_rejects_the_restricted_board(snapshot):
    policy = snapshot['account']['risk_policy']
    policy.update(policy_id='personal', max_position_risk_pct=6., max_portfolio_risk_pct=18.)
    policy['untradable_boards'] = ['STAR']
    policy['field_sources']['untradable_boards'] = 'policy_file'
    assert evaluate(bundle(snapshot))['sizing']['max_shares'] == 1000
    assert evaluate(bundle(snapshot, code='300750', price=380.))['sizing']['max_shares'] == 0
    blocked = evaluate(bundle(snapshot, code='688578', price=83.))
    assert blocked['status'] == 'unavailable' and blocked['sizing'] is None
    assert '科创板' in blocked['stderr']


@pytest.mark.parametrize('variant', ['denominator', 'rounded_stop'])
def test_valid_snapshot_unavailable(snapshot, variant):
    proposal = {}
    if variant == 'denominator':
        snapshot['account']['denominator_requires_review'] = True
    else:
        proposal = dict(price=0.001)
    result = evaluate(bundle(snapshot, **proposal))
    assert result['status'] == 'unavailable' and result['exit_code'] == 1
    assert result['stdout'] == '' and result['sizing'] is None
    assert result['stderr'].startswith('定仓不可计算：')


@pytest.mark.parametrize('code', ['300750', '002946', '002648'])
def test_captured_research_checkpoint_semantics(snapshot, code):
    cards = json.loads((FIXTURES / 'reference-evidence-cards.json').read_text())
    card = next(c for c in cards['cards'] if c['code'] == code)
    research, prompts, _ = monitor_research.summarize({'status': 'ok', 'cards': [card], 'missing': []}, ['600000'], date(2026, 11, 4))
    snapshot.update(research=research, review_prompts=prompts)
    result = evaluate(bundle(snapshot, code=code, price=card['current']['last_close']))['sizing']
    if code == '002648':
        assert '加仓检查点' not in result['note']
    else:
        assert f"首批 tranches[0]：{result['tranches'][0]['cumulative_shares']} 股" in result['note']
        assert '参考，不阻止首批' in result['note']
        assert '更新的有效研究确认' in result['note']
        if code == '300750':
            assert result['tranches'][0]['cumulative_shares'] == 0


@pytest.mark.parametrize('proposal', [dict(code='１２３４５６'), dict(price=True), dict(cash=-1), dict(framework='X')])
def test_proposal_strict_boundary(snapshot, proposal):
    with pytest.raises(ValueError):
        evaluate(bundle(snapshot, **proposal))


def test_proposal_canonical_null_default():
    assert derived.validate_position_proposal(dict(code='600900', price=29.5, framework='A')) == dict(code='600900', price=29.5, framework='A', cash=None)


@pytest.mark.parametrize('mutation', [
    lambda b: b['monitor_evaluation'].update(id=True),
    lambda b: b['monitor_evaluation'].update(result_hash='b'*64),
    lambda b: b['snapshot']['account']['risk_policy'].update(policy_id='different'),
    lambda b: b['risk_policy'].update(policy_id='different'),
])
def test_tampering_rejected_before_sizing(snapshot, mutation):
    value = bundle(snapshot)
    mutation(value)
    with pytest.raises(ValueError):
        evaluate(value)


def test_parameters_must_match_registered_policy(snapshot):
    value = bundle(snapshot)
    parameters = deepcopy(value['risk_policy'])
    parameters['policy_id'] = 'other'
    with pytest.raises(ValueError, match='registered parameters'):
        derived.evaluate_position(value, parameters)
