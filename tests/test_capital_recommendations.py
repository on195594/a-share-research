"""Pre-trade records for an inline fictional account."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
import sqlite3

import pytest
from pydantic import ValidationError

from a_share_research import api_keys, capital_recommendations as ledger, db, gate
from a_share_research.policy import registry
from a_share_research.policy.v0.portfolio_scenario import Leg, adjudicate
from a_share_research.policy.v0.risk_budget import policy


PARAMETERS = policy(6, 18) | dict(max_trial_principal=20000, drawdown_halt_amount=15000, slippage_bps=10)


@pytest.fixture
def account(tmp_path):
    with closing(db.connect(tmp_path / 'app.db')) as conn:
        owner = api_keys.authenticate(conn, api_keys.create(conn, 'fixture', role='owner'))
        manifest = registry.register(conn, owner, PARAMETERS)
        active = registry.activate(conn, owner, manifest['identity'], expected_id=0, request_id='fixture-policy',
                                   reason='fictional account')
        snapshot = ledger.Snapshot(
            as_of=datetime.fromisoformat('2026-11-27T15:00:00+08:00'), account_scope='fixture-pool',
            cash=Decimal('5000'), total_assets=Decimal('13000'),
            holdings={'600981': ledger.PricedHolding(400, 300, Decimal('18'), 'A', Decimal('20'))},
            candidate_closes={'000982': Decimal('10.25')}, trial_principal=Decimal('500'),
            pool_high_water=Decimal('13150'), pool_drawdown=Decimal('150'),
            identity=manifest['identity'], activation_id=active['id'],
            evidence_refs={'report_ids': [11], 'monitor_evaluation_ids': [23]},
        )
        yield conn, owner.key_id, snapshot


def rotation():
    return dict(decision='change', holdings={'600981': dict(action='reduce', reason='降低单股止损风险')},
                changes=[dict(legs=[dict(side='sell', code='600981', shares=100),
                                    dict(side='buy', code='000982', shares=100, framework='A通用')],
                              funding_source='减持回款', destination='候选股与剩余现金',
                              reason_vs_keep='降险后可用部分回款试仓', invalidating_evidence='候选股订单被取消',
                              valid_until='2026-12-01')])


def ruling(snapshot, proposal):
    closes = {code: holding.close for code, holding in snapshot.holdings.items()} | snapshot.candidate_closes
    legs = [Leg(**leg) for change in proposal['changes'] for leg in change['legs']]
    return adjudicate(snapshot.holdings, closes, legs, cash=snapshot.cash, total_assets=snapshot.total_assets,
                      risk_policy=PARAMETERS, trial_principal=snapshot.trial_principal, pool_drawdown=snapshot.pool_drawdown)


def test_frozen_record_idempotency_and_immutability(account):
    conn, creator, snapshot = account
    proposal = rotation()
    result = ruling(snapshot, proposal)
    args = dict(request_id='rotation', created_by=creator, snapshot=snapshot, proposal=proposal, ruling=result)
    first = ledger.save(conn, **args)
    assert first['proposal'] == proposal and first['ruling'] == result
    assert first['snapshot'] == dict(
        as_of='2026-11-27T15:00:00+08:00', account_scope='fixture-pool', cash='5000', total_assets='13000',
        holdings={'600981': dict(shares=400, sellable_shares=300, stop_loss_20='18', framework='A', close='20')},
        candidate_closes={'000982': '10.25'}, trial_principal='500', pool_high_water='13150', pool_drawdown='150',
        identity=snapshot.identity, activation_id=snapshot.activation_id, evidence_refs=snapshot.evidence_refs)
    assert first['content_hash'] == gate.digest({k: first[k] for k in ('snapshot', 'proposal', 'ruling')})
    assert (first['request_id'], first['created_by']) == ('rotation', creator)
    assert ledger.save(conn, **(args | dict(proposal=dict(reversed(proposal.items()))))) == first
    for changed in (dict(snapshot=replace(snapshot, evidence_refs={'report_ids': [12]})),
                    dict(proposal=proposal | dict(holdings={'600981': dict(action='reduce', reason='依据改变')})),
                    dict(ruling=ruling(snapshot, dict(changes=[])))):
        with pytest.raises(ValueError, match='request_id'):
            ledger.save(conn, **(args | changed))

    for sql in ("UPDATE capital_recommendations SET ruling='{}'", 'DELETE FROM capital_recommendations',
                """INSERT OR REPLACE INTO capital_recommendations
                   (request_id,created_at,created_by,content_hash,snapshot,proposal,ruling)
                   SELECT request_id,created_at,created_by,content_hash,snapshot,proposal,'{}' FROM capital_recommendations"""):
        with pytest.raises(sqlite3.IntegrityError, match='append-only'):
            conn.execute(sql)
    assert ledger.get(conn, first['id']) == ledger.latest(conn, snapshot.account_scope) == first


def test_latest_keep_is_scoped_and_uses_append_order(account):
    conn, creator, snapshot = account
    assert ledger.latest(conn, snapshot.account_scope) is None and ledger.get(conn, 1) is None
    keep = dict(decision='keep', holdings={'600981': dict(action='keep', reason='缺下一期订单数据')},
                changes=[], keep_reason='等待订单数据披露')
    for request_id, scope, proposal in [('first', 'fixture-pool', rotation()), ('second', 'fixture-pool', keep),
                                        ('third', 'other-pool', keep)]:
        frozen = replace(snapshot, account_scope=scope)
        ledger.save(conn, request_id=request_id, created_by=creator, snapshot=frozen, proposal=proposal,
                    ruling=ruling(frozen, proposal))
    latest = ledger.latest(conn, 'fixture-pool')
    assert latest['request_id'] == 'second' and latest['proposal'] == keep
    assert ledger.latest(conn, 'other-pool')['request_id'] == 'third'


def test_proposal_reports_field_paths_before_writing(account):
    conn, creator, snapshot = account
    proposal = rotation()
    result = ruling(snapshot, proposal)
    change = proposal['changes'][0]
    del change['funding_source']
    change['legs'][0]['shares'] = True
    change['valid_until'] = '2026-02-30'
    with pytest.raises(ValidationError) as error:
        ledger.save(conn, request_id='fixable', created_by=creator, snapshot=snapshot, proposal=proposal, ruling=result)
    assert {e['loc'] for e in error.value.errors()} == {
        ('changes', 0, 'funding_source'), ('changes', 0, 'legs', 0, 'shares'), ('changes', 0, 'valid_until')}
    assert ledger.latest(conn, snapshot.account_scope) is None
    proposal = rotation()
    del proposal['changes'][0]['legs'][1]['framework']
    with pytest.raises(ValueError, match=r'changes\[0\]\.legs\[1\]\.framework'):
        ledger.validate_proposal(proposal, snapshot)
    with pytest.raises(ValueError, match='holdings.*600981'):
        ledger.validate_proposal(proposal | dict(holdings={}), snapshot)
    with pytest.raises(ValueError, match='keep_reason'):
        ledger.validate_proposal(dict(decision='keep', holdings={'600981': dict(action='keep', reason='等待订单')},
                                      changes=[]), snapshot)
