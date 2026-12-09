"""Replay captured monitor evidence for position sizing and scenario evaluation."""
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


def _position_bundle(snapshot, **proposal):
    return dict(risk_policy=deepcopy(snapshot['account']['risk_policy']), snapshot=deepcopy(snapshot),
                monitor_evaluation=dict(id=1),
                proposal=dict(code='600900', price=29.5, framework='A', cash=None) | proposal)


def _scenario_bundle(snapshot, **proposal):
    return dict(risk_policy=deepcopy(snapshot['account']['risk_policy']), snapshot=deepcopy(snapshot),
                monitor_evaluation=dict(id=1),
                proposal=dict(sales={'600000': 100}, fees=5., cash=None) | proposal)


def _eval_position(value):
    return derived.evaluate_position(value, value['risk_policy'])


def _eval_scenario(value):
    return derived.evaluate_scenario(value, value['risk_policy'])


def test_position_exact_stdout_and_immutability(snapshot):
    value = _position_bundle(snapshot)
    original = deepcopy(value)
    result = _eval_position(value)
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


def test_position_existing_risk_cash_and_board_lots(snapshot):
    existing = _eval_position(_position_bundle(snapshot, code='600000', price=12.3, framework='B'))['sizing']
    assert existing['existing_position_stop_risk'] == 300
    assert existing['limits']['single_stock_remaining'] == 1700
    assert existing['max_shares'] * existing['risk_per_share'] <= 1700
    assert _eval_position(_position_bundle(snapshot, code='688578', price=83.))['sizing']['max_shares'] == 0
    # Explicit policy/cash boundary variants of the recorded account.
    snapshot['account']['risk_policy'].update(policy_id='personal', max_position_risk_pct=6., max_portfolio_risk_pct=18.)
    star = _eval_position(_position_bundle(snapshot, code='688578', price=83.))['sizing']
    assert star['max_shares'] == 300
    assert [t['cumulative_shares'] for t in star['tranches']] == [0, 200, 300]
    cash = _eval_position(_position_bundle(snapshot, cash=5000.))['sizing']
    assert cash['binding_limit'] == 'cash' and cash['max_shares'] == 100
    assert [t['cumulative_shares'] for t in cash['tranches']] == [0, 0, 100]
    assert _eval_position(_position_bundle(snapshot, cash=0.))['sizing']['max_shares'] == 0


def test_position_portfolio_budget_below_one_lot(snapshot):
    snapshot['account'].update(total_stop_risk=7900., known_stop_risk_lower_bound=7900., total_stop_risk_pct=7.9)
    tight = _eval_position(_position_bundle(snapshot))['sizing']
    assert tight['binding_limit'] == 'budget_below_one_lot' and tight['max_shares'] == 0
    assert [t['cumulative_shares'] for t in tight['tranches']] == [0, 0, 0]


def test_position_incomplete_risk_cannot_clear_review_for_sizing(snapshot):
    snapshot['account'].update(total_stop_risk=None, total_stop_risk_pct=None, risk_budget_status=None)
    with pytest.raises(ValueError, match='unknown holding risk budget'):
        _eval_position(_position_bundle(snapshot))


def test_position_star_restriction_only_rejects_the_restricted_board(snapshot):
    policy = snapshot['account']['risk_policy']
    policy.update(policy_id='personal', max_position_risk_pct=6., max_portfolio_risk_pct=18.)
    policy['untradable_boards'] = ['STAR']
    policy['field_sources']['untradable_boards'] = 'policy_file'
    assert _eval_position(_position_bundle(snapshot))['sizing']['max_shares'] == 1000
    assert _eval_position(_position_bundle(snapshot, code='300750', price=380.))['sizing']['max_shares'] == 0
    blocked = _eval_position(_position_bundle(snapshot, code='688578', price=83.))
    assert blocked['status'] == 'unavailable' and blocked['sizing'] is None
    assert '科创板' in blocked['stderr']


@pytest.mark.parametrize('variant', ['denominator', 'rounded_stop'])
def test_position_valid_snapshot_unavailable(snapshot, variant):
    proposal = {}
    if variant == 'denominator':
        snapshot['account']['denominator_requires_review'] = True
    else:
        proposal = dict(price=0.001)
    result = _eval_position(_position_bundle(snapshot, **proposal))
    assert result['status'] == 'unavailable' and result['exit_code'] == 1
    assert result['stdout'] == '' and result['sizing'] is None
    assert result['stderr'].startswith('定仓不可计算：')


@pytest.mark.parametrize('code', ['300750', '002946', '002648'])
def test_position_captured_research_checkpoint_semantics(snapshot, code):
    cards = json.loads((FIXTURES / 'reference-evidence-cards.json').read_text())
    card = next(c for c in cards['cards'] if c['code'] == code)
    research, prompts, _ = monitor_research.summarize({'status': 'ok', 'cards': [card], 'missing': []}, ['600000'], date(2026, 11, 4))
    snapshot.update(research=research, review_prompts=prompts)
    result = _eval_position(_position_bundle(snapshot, code=code, price=card['current']['last_close']))['sizing']
    if code == '002648':
        assert '加仓检查点' not in result['note']
    else:
        assert f"首批 tranches[0]：{result['tranches'][0]['cumulative_shares']} 股" in result['note']
        assert '参考，不阻止首批' in result['note']
        assert '更新的有效研究确认' in result['note']
        if code == '300750':
            assert result['tranches'][0]['cumulative_shares'] == 0


@pytest.mark.parametrize('proposal', [dict(code='１２３４５６'), dict(price=True), dict(cash=-1), dict(framework='X')])
def test_position_proposal_strict_boundary(snapshot, proposal):
    with pytest.raises(ValueError):
        _eval_position(_position_bundle(snapshot, **proposal))


def test_position_proposal_canonical_null_default():
    assert derived.validate_position_proposal(dict(code='600900', price=29.5, framework='A')) == dict(
        code='600900', price=29.5, framework='A', cash=None)


def test_scenario_exact_output_and_no_double_counting(snapshot):
    value = _scenario_bundle(snapshot, cash=500.)
    original = deepcopy(value)
    result = _eval_scenario(value)
    assert result['exit_code'] == 0
    assert result['stderr'] == ''
    assert value == original
    scenario = result['scenario']
    assert json.loads(result['stdout']) == scenario
    assert scenario['before']['portfolio_value'] == 100000
    assert scenario['after']['portfolio_value'] == 99995
    assert scenario['cash_delta'] == 1225 and scenario['cash_after'] == 1725
    assert scenario['after']['stock_market_value'] == 11070
    assert scenario['after']['total_stop_risk'] == pytest.approx(270)
    assert scenario['after']['total_stop_risk_pct'] == pytest.approx(270 / 99995 * 100)
    assert scenario['action_status'] == 'not_formed' and scenario['execution_status'] == 'not_checked'
    assert scenario['writes'] is False
    for field in ('denominator_components', 'portfolio_value_as_of', 'denominator_requires_review'):
        assert scenario['source_denominator'][field] == snapshot['account'][field]


def test_scenario_full_exit_unknown_cash_preserves_source_gaps(snapshot):
    snapshot.update(data_status='partial', action_status='review_candidate', review_status='review_required', stop_reason=None)
    snapshot['manifest']['stop_reason'] = None
    result = _eval_scenario(_scenario_bundle(snapshot, sales={'600000': 1000}, fees=0.))['scenario']
    assert result['after']['total_stop_risk'] == 0
    assert result['positions_after'][0]['shares'] == 0
    assert result['cash_before'] is None and result['cash_after'] is None
    assert result['source_data_status'] == 'partial'
    assert result['source_review_status'] == 'review_required'
    assert result['source_action_status'] == 'review_candidate'
    assert result['action_status'] == 'not_formed'
    assert result['source_data_gaps'] == snapshot['data_gaps']
    assert result['source_escalations'] == snapshot['escalations']


@pytest.mark.parametrize('proposal', [dict(sales={'600000': 1001}), dict(sales={'600001': 100}),
                                     dict(fees=1500.), dict(fees=100000.), dict(cash=100000.)])
def test_scenario_semantic_failures(snapshot, proposal):
    result = _eval_scenario(_scenario_bundle(snapshot, **proposal))
    assert result['status'] == 'unavailable' and result['exit_code'] == 1
    assert result['stdout'] == '' and result['scenario'] is None
    assert result['stderr'].startswith('情景不可计算：')


def test_scenario_unconfirmed_denominator_and_inconsistent_totals_unavailable(snapshot):
    snapshot['account']['denominator_status'] = 'market_value_fallback'
    with pytest.raises(ValueError, match='denominator_status'):
        _eval_scenario(_scenario_bundle(snapshot))
    snapshot['account'].update(denominator_status='explicit', denominator_requires_review=True)
    assert '分母' in _eval_scenario(_scenario_bundle(snapshot))['stderr']
    snapshot['account'].update(denominator_requires_review=False, total_stop_risk=500,
                               known_stop_risk_lower_bound=500, total_stop_risk_pct=0.5)
    result = _eval_scenario(_scenario_bundle(snapshot))
    assert result['status'] == 'unavailable' and '汇总' in result['stderr']


def test_scenario_snapshot_time_preserved_stale_quote_rejected(snapshot):
    result = _eval_scenario(_scenario_bundle(snapshot))['scenario']
    assert result['snapshot_as_of'] == snapshot['as_of']
    snapshot['holdings'][0]['quote']['status'] = 'stale'
    # This minimal corruption leaves clean_fast_gate inconsistent with quote freshness.
    with pytest.raises(ValueError, match='fresh holding quotes'):
        _eval_scenario(_scenario_bundle(snapshot))


@pytest.mark.parametrize('proposal', [
    dict(sales={}), dict(sales={'600000': True}), dict(sales={'600000': 1.5}),
    dict(fees=-1), dict(fees=float('nan')), dict(cash=float('inf')),
])
def test_scenario_strict_proposal(snapshot, proposal):
    with pytest.raises(ValueError):
        _eval_scenario(_scenario_bundle(snapshot, **proposal))


def test_scenario_fees_explicit_and_cash_default_null():
    with pytest.raises(ValueError):
        derived.validate_scenario_proposal(dict(sales={'600000': 100}))
    assert derived.validate_scenario_proposal(dict(sales={'600000': 100}, fees=0.)) == dict(
        sales={'600000': 100}, fees=0., cash=None)


def test_scenario_prior_close_snapshot_is_compared_but_cannot_keep_the_clean_gate(snapshot):
    # Weekend variant of the captured fixture: same prices, labelled as the prior session's close.
    for holding in snapshot['holdings']:
        holding['quote']['status'] = 'prior_close'
    with pytest.raises(ValueError, match='fresh holding quotes'):
        _eval_scenario(_scenario_bundle(snapshot))
    snapshot.update(review_status='review_required', action_status='review_candidate', stop_reason=None)
    snapshot['manifest']['stop_reason'] = None
    result = _eval_scenario(_scenario_bundle(snapshot))
    assert result['status'] == 'ready'
    assert result['scenario']['after']['portfolio_value'] == 99995
    assert result['scenario']['source_review_status'] == 'review_required'


@pytest.mark.parametrize(('builder', 'evaluator'), [
    (_position_bundle, derived.evaluate_position),
    (_scenario_bundle, derived.evaluate_scenario),
], ids=['position', 'scenario'])
@pytest.mark.parametrize('mutation', [
    lambda b: b.update(extra=True),
    lambda b: b['monitor_evaluation'].update(id=True),
    lambda b: b['monitor_evaluation'].update(input_hash='A' * 64),
    lambda b: b['monitor_evaluation'].update(result_hash='b' * 64),
    lambda b: b['snapshot'].update(schema_version='wrong'),
    lambda b: (b['monitor_evaluation'].update(result_hash=gate.digest(b['snapshot'])),
               b['snapshot']['account'].update(portfolio_value=123456.)),
    lambda b: b['snapshot']['account']['risk_policy'].update(policy_id='different'),
    lambda b: b['risk_policy'].update(policy_id='different'),
])
def test_bad_provenance_rejected(snapshot, builder, evaluator, mutation):
    value = builder(snapshot)
    mutation(value)
    with pytest.raises(ValueError):
        evaluator(value, value['risk_policy'])


@pytest.mark.parametrize(('builder', 'evaluator'), [
    (_position_bundle, derived.evaluate_position),
    (_scenario_bundle, derived.evaluate_scenario),
], ids=['position', 'scenario'])
def test_registered_parameters_must_match(snapshot, builder, evaluator):
    value = builder(snapshot)
    parameters = deepcopy(value['risk_policy']) | {'policy_id': 'other'}
    with pytest.raises(ValueError, match='registered parameters'):
        evaluator(value, parameters)


def test_optional_legacy_reference_hashes_accepted_when_matching(snapshot):
    value = _position_bundle(snapshot)
    value['monitor_evaluation'] = dict(id=1, input_hash='a' * 64, result_hash=gate.digest(snapshot))
    assert _eval_position(value)['status'] == 'ready'
