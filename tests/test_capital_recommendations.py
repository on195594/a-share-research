"""Pre-trade records for an inline fictional account."""
import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
import re
import sqlite3

import jsonschema
import pytest
from bs4 import BeautifulSoup
from pydantic import ValidationError

from a_share_research import api_keys, capital_material, capital_recommendations as ledger, db, gate, model_profile, overview
from a_share_research.account import evidence, ledger as account_ledger
from a_share_research.policy import registry
from a_share_research.policy.portfolio_scenario import Leg
from support.policy import scoped_parameters as policy
from support.batches import groups
from support.mcp import tool_data


@pytest.fixture
def mcp_http(tmp_path, mcp_app):
    from fastapi.testclient import TestClient
    from a_share_research.tools.control import Gate
    from support.mcp import ORIGIN

    gate_limit = Gate(limit=1)
    with TestClient(mcp_app(tmp_path / "app.db", gate=gate_limit), base_url=ORIGIN) as client:
        yield client, gate_limit


PARAMETERS = policy(max_position_risk_pct=6, max_portfolio_risk_pct=18) | dict(drawdown_halt_amount=15000, slippage_bps=10)


@pytest.fixture
def account(tmp_path):
    with closing(db.migrate_database(tmp_path / 'app.db')) as conn:
        owner = api_keys.authenticate(conn, api_keys.create(conn, 'fixture', role='owner'))
        manifest = registry.register(conn, PARAMETERS)
        active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='fixture-policy',
                                   reason='fictional account')
        snapshot = ledger.Snapshot(
            as_of=datetime.fromisoformat('2026-11-27T15:00:00+08:00'), account_scope='fixture-pool',
            cash=Decimal('5000'), total_assets=Decimal('13000'),
            holdings={'600981': ledger.PricedHolding(400, 300, Decimal('18'), 'A', Decimal('20'))},
            candidate_closes={'000982': Decimal('10.25')}, ready_codes=('000982',), addable_codes=('600981',),
            pool_high_water=Decimal('13150'), pool_drawdown=Decimal('150'),
            identity=manifest['identity'], activation_id=active['id'],
            evidence_refs={'report_ids': [11], 'monitor_evaluation_ids': [23]},
        )
        yield conn, owner.key_id, snapshot


def rotation():
    return dict(decision='change', holdings={'600981': dict(reason='降低单股止损风险')},
                changes=[dict(legs=[dict(side='sell', code='600981', shares=100),
                                    dict(side='buy', code='000982', shares=100, framework='A通用')],
                              funding_source='减持回款', destination='候选股与剩余现金',
                              reason_vs_keep='降险后可用部分回款试仓', invalidating_evidence='候选股订单被取消',
                              valid_until='2026-12-01')])


def ruling(snapshot, proposal):
    legs = [Leg(**leg) for change in proposal['changes'] for leg in change['legs']]
    return capital_material.rule(snapshot, PARAMETERS, legs)


def test_frozen_record_idempotency_and_immutability(account, monkeypatch):
    conn, creator, snapshot = account
    proposal = rotation()
    parsed = ledger.validate_proposal(proposal, snapshot, snapshot.candidate_closes)
    result = ruling(snapshot, proposal)
    args = dict(request_id='rotation', created_by=creator, snapshot=snapshot, proposal=proposal, ruling=result,
                candidate_codes=snapshot.candidate_closes, close_day='2026-11-27')
    first = ledger.save(conn, **args, parsed=parsed)
    assert first['proposal'] == proposal | dict(holdings={
        '600981': dict(reason='降低单股止损风险', proposed_action='reduce', action='reduce')})
    assert first['ruling'] == result | {'origin': 'ai'}
    assert 'origin' not in result  # save() does not mutate caller's ruling dict
    assert first['snapshot'] == dict(
        as_of='2026-11-27T15:00:00+08:00', account_scope='fixture-pool', cash='5000', total_assets='13000',
        holdings={'600981': dict(shares=400, sellable_shares=300, stop_loss_20='18', framework='A', suspended=False, close='20')},
        candidate_closes={'000982': '10.25'}, ready_codes=['000982'], addable_codes=['600981'], pool_high_water='13150', pool_drawdown='150',
        identity=snapshot.identity, activation_id=snapshot.activation_id, evidence_refs=snapshot.evidence_refs)
    assert 'content_hash' not in first
    assert (first['request_id'], first['account_scope'], first['close_day'], first['ledger_version'], first['created_by']) == (
        'rotation', 'fixture-pool', '2026-11-27', None, creator)
    monkeypatch.setattr(model_profile, 'load_active', lambda: pytest.fail('frozen retries must not read the profile'))
    assert ledger.save(conn, **(args | dict(proposal=dict(reversed(proposal.items()))))) == first
    legacy = ledger.SNAPSHOT.validate_python(first['snapshot'])
    assert legacy.holdings['600981'].stop_loss_15 is None and not legacy.review_ids
    assert ledger.save(conn, **(args | dict(snapshot=legacy))) == first
    for changed in (dict(snapshot=replace(snapshot, evidence_refs={'report_ids': [12]})),
                    dict(proposal=proposal | dict(holdings={'600981': dict(reason='依据改变')})),
                    dict(ruling=ruling(snapshot, dict(changes=[]))),
                    dict(close_day='2026-11-28'),
                    dict(ledger_version=1)):
        with pytest.raises(ValueError, match='request_id'):
            ledger.save(conn, **(args | changed))

    for sql in ("UPDATE capital_recommendations SET ruling='{}'", 'DELETE FROM capital_recommendations',
                """INSERT OR REPLACE INTO capital_recommendations
                   (request_id,created_at,created_by,snapshot,proposal,ruling)
                   SELECT request_id,created_at,created_by,snapshot,proposal,'{}' FROM capital_recommendations"""):
        with pytest.raises(sqlite3.IntegrityError, match='append-only'):
            conn.execute(sql)
    assert ledger.get(conn, first['id']) == first


def _latest(conn, scope):
    row = conn.execute('SELECT id FROM capital_recommendations WHERE account_scope=? ORDER BY id DESC LIMIT 1',
                       (scope,)).fetchone()
    return ledger.get(conn, row[0]) if row is not None else None


def test_frozen_old_proposal_is_read_without_revalidation(account):
    conn, creator, snapshot = account
    proposal = rotation() | dict(research=[
        dict(code='600981', gap_index=0),
        dict(code='600981', question='利润是否转化为现金流？'),
        dict(target=dict(kind='preset_question', code='600981', index=1)),
    ])
    proposal['holdings']['600981']['action'] = 'exit'  # Historical, even if inconsistent with the legs.
    frozen = dict(snapshot=ledger.SNAPSHOT.dump_python(snapshot, mode='json', exclude_none=True), proposal=proposal,
                  ruling=ruling(snapshot, proposal))
    fields = [gate.canonical(frozen[key]) for key in ('snapshot', 'proposal', 'ruling')]
    record_id, = conn.execute("""INSERT INTO capital_recommendations
        (request_id, created_at, created_by, snapshot, proposal, ruling)
        VALUES ('historical', ?, ?, ?, ?, ?) RETURNING id""", (db.now(), creator, *fields)).fetchone()
    read = ledger.get(conn, record_id)
    assert {k: read[k] for k in frozen} == frozen


def test_prevalidated_proposal_cannot_gain_research_at_freeze(account):
    conn, creator, snapshot = account
    proposal = rotation()
    parsed = ledger.validate_proposal(proposal, snapshot, snapshot.candidate_closes)
    with pytest.raises(ValueError, match='入账内容须与已校验提案一致'):
        ledger.save(conn, request_id='mismatched', created_by=creator, snapshot=snapshot,
                    proposal=proposal | dict(research=[]), parsed=parsed, ruling=ruling(snapshot, proposal),
                    candidate_codes=snapshot.candidate_closes, close_day='2026-11-27')
    assert _latest(conn, snapshot.account_scope) is None


def test_latest_keep_is_scoped_and_uses_append_order(account):
    conn, creator, snapshot = account
    assert _latest(conn, snapshot.account_scope) is None and ledger.get(conn, 1) is None
    keep = dict(decision='keep', holdings={'600981': dict(reason='缺下一期订单数据')},
                changes=[], keep_reason='等待订单数据披露')
    for request_id, scope, version, proposal in [
        ('first', 'fixture-pool', None, rotation()),
        ('second', 'fixture-pool', 1, keep),
        ('third', 'other-pool', None, keep),
    ]:
        frozen = replace(snapshot, account_scope=scope)
        ledger.save(conn, request_id=request_id, created_by=creator, snapshot=frozen, proposal=proposal,
                    ruling=ruling(frozen, proposal), candidate_codes=frozen.candidate_closes,
                    close_day='2026-11-27', ledger_version=version)
    first = conn.execute("SELECT id FROM capital_recommendations WHERE request_id='first'").fetchone()
    assert 'origin' in ledger.get(conn, first[0])['ruling']
    latest = _latest(conn, 'fixture-pool')
    assert latest['request_id'] == 'second'
    assert 'origin' not in latest['ruling']
    assert latest['proposal']['holdings']['600981'] == dict(action='keep', proposed_action='keep', reason='缺下一期订单数据')
    assert _latest(conn, 'other-pool')['request_id'] == 'third'


def test_proposal_reports_field_paths_before_writing(account):
    conn, creator, snapshot = account
    proposal = rotation()
    result = ruling(snapshot, proposal)
    change = proposal['changes'][0]
    with pytest.raises(ValidationError, match='changes'):
        ledger.save(conn, request_id='missing-changes', created_by=creator, snapshot=snapshot,
                    proposal={}, ruling=result, candidate_codes=snapshot.candidate_closes, close_day='2026-11-27')
    del change['funding_source']
    change['legs'][0]['shares'] = True
    change['valid_until'] = '2026-02-30'
    with pytest.raises(ValidationError) as error:
        ledger.save(conn, request_id='fixable', created_by=creator, snapshot=snapshot, proposal=proposal, ruling=result,
                    candidate_codes=snapshot.candidate_closes, close_day='2026-11-27')
    assert {e['loc'] for e in error.value.errors()} == {
        ('changes', 0, 'funding_source'), ('changes', 0, 'legs', 0, 'shares'), ('changes', 0, 'valid_until')}
    assert _latest(conn, snapshot.account_scope) is None
    proposal = rotation()
    del proposal['changes'][0]['legs'][1]['framework']
    with pytest.raises(ValueError, match=r'changes\[0\]\.legs\[1\]\.framework'):
        ledger.validate_proposal(proposal, snapshot, snapshot.candidate_closes)
    with pytest.raises(ValueError, match='holdings.*600981'):
        ledger.validate_proposal(proposal | dict(holdings={}), snapshot, snapshot.candidate_closes)
    with pytest.raises(ValueError, match='keep_reason'):
        ledger.validate_proposal(dict(decision='keep', holdings={'600981': dict(reason='等待订单')},
                                      changes=[]), snapshot, snapshot.candidate_closes)
    keep = dict(decision='keep', holdings={'600981': dict(reason='等待订单')}, changes=[])
    # Recommendation #5 (close 2026-12-03) restated five plans' amounts in a 593-character keep_reason.
    limit = ledger.KEEP_REASON_CHARS
    with pytest.raises(ValueError, match=rf'keep_reason 共 {limit + 1} 字.*{limit}'):
        ledger.validate_proposal(keep | dict(keep_reason='等' * (limit + 1)), snapshot, snapshot.candidate_closes)
    ledger.validate_proposal(keep | dict(keep_reason='等' * limit), snapshot, snapshot.candidate_closes)
    with pytest.raises(ValueError, match=r'alternatives\[0\]\.legs\[0\]\.code'):
        ledger.validate_proposal(keep | dict(keep_reason='等待订单', alternatives=[
            dict(legs=[dict(side='buy', code='600999', shares=100, framework='A')], verdict='不在材料中')]),
            snapshot, snapshot.candidate_closes)


@pytest.mark.parametrize('legs, proposed, executable', [
    ([('sell', 100)], 'reduce', 'reduce'),
    ([('sell', 400)], 'exit', 'keep'),  # 300 sellable; the entire leg is rejected.
    ([('sell', 300), ('sell', 100)], 'exit', 'reduce'),
    ([('sell', 100), ('buy', 100)], 'keep', 'reduce'),  # Buy fails the frozen risk budget.
    ([('sell', 101)], 'reduce', 'reduce'),
])
def test_holding_actions_follow_requested_and_executed_quantities(account, legs, proposed, executable):
    conn, creator, snapshot = account
    proposal = rotation()
    proposal['changes'][0]['legs'] = [dict(side=side, code='600981', shares=n) for side, n in legs]
    jsonschema.validate(proposal, ledger.Proposal.model_json_schema())
    record = ledger.save(conn, request_id='resolved', created_by=creator, snapshot=snapshot, proposal=proposal,
                         ruling=ruling(snapshot, proposal), candidate_codes=snapshot.candidate_closes,
                         close_day='2026-11-27')
    holding = record['proposal']['holdings']['600981']
    assert (holding['proposed_action'], holding['action']) == (proposed, executable)
    if legs == [('sell', 400)]:
        leg, = record['ruling']['legs']
        assert (leg['requested_shares'], leg['executed_shares'], leg['reason_code']) == (400, 0, 'insufficient_sellable')


def test_evidence_compares_executed_shares_and_accepts_portfolio_review(account):
    conn, creator, snapshot = account
    prior = ledger.PreviousDecision(1, '2026-11-26', 'change', {'600981': -300}, True, '2026-11-26', True)
    evidence = ledger.DecisionEvidence('R1', None, '组合止损参考风险超过上限', True)
    snapshot = replace(snapshot, previous_decision=prior, citable_evidence=(evidence,))
    proposal = rotation()
    change, = proposal['changes']
    change['legs'] = [dict(side='sell', code='600981', shares=n) for n in (300, 100)]
    # Only the first leg can execute, so the prior 300-share sale needs no new evidence.
    args = dict(created_by=creator, snapshot=snapshot, proposal=proposal, candidate_codes=(), close_day='2026-11-27')
    ledger.save(conn, request_id='same', ruling=ruling(snapshot, proposal), **args)
    change['legs'] = [dict(side='sell', code='600981', shares=100)]
    cards = {'600981': dict(expected_return=0.05, conservative_return=-0.14, horizon_years=3)}
    result = capital_material.rule(snapshot, PARAMETERS, [Leg('sell', '600981', 100)], cards=cards)
    with pytest.raises(ledger.ProposalError, match='代价超过误差.*换案'):
        ledger.save(conn, request_id='changed', ruling=result, **args)
    change['evidence_ids'] = ['R1']
    ledger.save(conn, request_id='changed', ruling=result, **args)


def test_evidence_rule_ignores_sleeve_lots_and_accepts_a_standing_plan(account):
    _, _, snapshot = account

    def check(legs, *, net=None, checked=True, tradeoff='代价超过误差', evidence=(), available=()):
        prior = net and ledger.PreviousDecision(1, '2026-11-26', 'change', net, True, '2026-11-26', checked)
        change = rotation()['changes'][0] | dict(legs=[dict(side=s, code=c, shares=n) for s, c, n in legs],
                                                 evidence_ids=[e.id for e in evidence])
        for leg in change['legs']:
            if leg['side'] == 'buy':
                leg['framework'] = 'A通用'
        proposal = ledger.Proposal.model_validate(rotation() | dict(changes=[change]))
        frozen = replace(snapshot, previous_decision=prior, citable_evidence=tuple(available or evidence))
        ruling = dict(comparison=dict(proposed=dict(tradeoff=tradeoff)),
                      legs=[dict(side=s, code=c, executed_shares=n) for s, c, n in legs])
        ledger._validate_decision_evidence(frozen, proposal, ruling)
        return ledger.evidence_requirements(frozen, ruling)

    # The funding lots of the sleeve follow prices; the stock plan is unchanged.
    assert check([('sell', '515800', 2900), ('buy', '000982', 100)], net={'515800': -2800, '000982': 100}) == []
    check([('sell', '515800', 2900)])
    # A standing plan needs no new case, unless it was proposed before evidence was required.
    sale = [('sell', '600981', 300)]
    assert check(sale, net={'600981': -300}) == []
    with pytest.raises(ledger.ProposalError, match='代价超过误差'):
        check(sale, net={'600981': -300}, checked=False)
    old_stop = ledger.DecisionEvidence('R1', '600981', '触及第一档', False)
    assert check(sale, net={'600981': -300}, checked=False, evidence=[old_stop]) == [
        dict(reason='cost_exceeds_error', codes=['600981'], new_only=False, satisfied_by=['R1'])]
    # A repeated ID resolves to its last entry in both the requirement and the citation check.
    shadowed = ledger.DecisionEvidence('R1', '000982', '他股', False)
    with pytest.raises(ledger.ProposalError, match='代价超过误差'):
        check(sale, net={'600981': -300}, checked=False, evidence=[old_stop], available=[old_stop, shadowed])
    # Changing the plan on the same ledger needs new evidence; trial and submit agree on which IDs qualify.
    other = ledger.DecisionEvidence('E1', '000982', '新报告', True)
    portfolio = ledger.DecisionEvidence('E2', None, '组合回撤', True)
    pool = [old_stop, other, portfolio]
    resized = [('sell', '600981', 200)]
    with pytest.raises(ledger.ProposalError, match=r"换案须引用净股数变化标的 \['600981'\]"):
        check(resized, net={'600981': -300}, evidence=[old_stop], available=pool)
    assert check(resized, net={'600981': -300}, evidence=[portfolio], available=pool) == [
        dict(reason='cost_exceeds_error', codes=['600981'], new_only=False, satisfied_by=['R1', 'E2']),
        dict(reason='plan_changed_same_ledger', codes=['600981'], new_only=True, satisfied_by=['E2'])]


def test_new_positions_keep_the_material_framework(account):
    _, _, snapshot = account
    # A new position takes the framework its material opening priced; aliases of it are accepted.
    with pytest.raises(ValueError, match=r'legs\[1\]\.framework 须为 C资源'):
        ledger.validate_proposal(rotation(), snapshot, snapshot.candidate_closes, frameworks={'000982': 'C资源'})
    swapped = rotation()
    swapped['changes'][0]['legs'][1]['framework'] = 'C'
    ledger.validate_proposal(swapped, snapshot, snapshot.candidate_closes, frameworks={'000982': 'C资源'})
    # A previous request for the same stock is not proof of execution, even across changes.
    swapped['changes'].append(rotation()['changes'][0])
    with pytest.raises(ledger.ProposalError, match=r'changes\[1\]\.legs\[1\]\.framework 须为 C资源'):
        ledger.validate_proposal(swapped, snapshot, snapshot.candidate_closes, frameworks={'000982': 'C资源'})
    with pytest.raises(ledger.ProposalError, match='行业未确认'):
        ledger.validate_proposal(rotation(), snapshot, snapshot.candidate_closes, frameworks={})
    # An unconfirmed industry gives no framework, so no framework opens the position.
    for framework in ('A通用', 'C'):
        unconfirmed = rotation()
        unconfirmed['changes'][0]['legs'][1]['framework'] = framework
        with pytest.raises(ValueError, match=r'legs\[1\]\.code 000982 的行业未确认'):
            ledger.validate_proposal(unconfirmed, snapshot, snapshot.candidate_closes, frameworks={'000982': None})


@pytest.fixture
def bound_snapshot(account, bind_account, monkeypatch, tmp_path):
    conn, creator, snapshot = account
    monkeypatch.setattr(db, 'now', lambda: '2026-11-30T00:01:00+08:00')
    token = api_keys.create(conn, 'fixture assistant')
    assistant = api_keys.authenticate(conn, token)
    sha = evidence.store(tmp_path, b'fictional opening and trade')
    account_ledger.initialize(conn, assistant, 'book', dict(positions={'600981': 400, '000980': 100}, cash=5000),
                              snapshot.as_of.replace(hour=9), tmp_path, sha, tolerance=Decimal(0))
    bind_account(conn, 'book')
    batch, = conn.execute("""INSERT INTO batches(status,created_at,as_of,rule,groups)
        VALUES ('researching',?,'20261127','{}',?) RETURNING id""",
        (db.now(), gate.canonical(groups([dict(code='600981.SH', name='甲公司'), dict(code='000980.SZ', name='乙公司')],
                                         small=[dict(code='000982.SZ', name='丙公司')])))).fetchone()
    frozen = replace(snapshot, account_scope='real', total_assets=Decimal('14000'),
                     holdings=snapshot.holdings | {'000980': ledger.PricedHolding(100, 100, Decimal('10'), 'A', Decimal('10'))},
                     evidence_refs={'screening_batch_ids': [batch], 'report_ids': [], 'candidate_report_ids': []})
    return conn, creator, frozen, token, sha


def save_for_close(conn, creator, snapshot, day, proposal):
    return ledger.save(conn, request_id=ledger.task_key(snapshot.account_scope, day), created_by=creator,
                       snapshot=snapshot, proposal=proposal, ruling=ruling(snapshot, proposal),
                       candidate_codes=snapshot.candidate_closes, close_day=day)


def test_old_snapshot_compares_each_posting_at_its_recorded_precision(bound_snapshot):
    conn, creator, snapshot, _, _ = bound_snapshot
    proposal = rotation()
    proposal['holdings']['000980'] = dict(reason='订单仍按期交付')
    saved = save_for_close(conn, creator, snapshot, '2026-11-26', proposal)
    assert 'posted_batch_id' not in saved['snapshot']
    # Explicit valuations keep microseconds; the following ordinary batch only records seconds.
    for i, stamp in enumerate((snapshot.as_of.replace(microsecond=500000), snapshot.as_of)):
        conn.execute("INSERT INTO account_batches(account_id,request_hash,status,created_at,receipt,request) "
                     "VALUES ('book',?,'posted',?,?, '{}')", (str(i), stamp.isoformat(), gate.canonical({'added': 1})))
    assert overview.capital_recommendation(conn, snapshot.account_scope)['recommendation']['trade_notice']


@pytest.mark.parametrize('proposed', ['exit', 'keep'])
def test_rejected_legs_are_shown_as_a_proposal_not_a_reason_to_keep(bound_snapshot, web, owner_request, mcp_http, proposed):
    conn, creator, snapshot, token, _ = bound_snapshot
    proposal = rotation()
    proposal['holdings']['000980'] = dict(reason='订单仍按期交付')
    proposal['changes'][0]['legs'] = [dict(side='sell', code='600981', shares=400)]
    if proposed == 'keep':  # A suspended stock: both directions rejected, even though the requested net is zero.
        held = replace(snapshot.holdings['600981'], suspended=True, sellable_shares=0)
        snapshot = replace(snapshot, holdings=snapshot.holdings | {'600981': held})
        proposal['changes'][0]['legs'].append(dict(side='buy', code='600981', shares=400))
    saved = save_for_close(conn, creator, snapshot, '2026-11-26', proposal)
    rec = tool_data(mcp_http[0], token, 'capital_recommendation')['data']['recommendation']
    page = web.home(owner_request('/'))
    assert page.context['view']['recommendation'] == rec
    holding = next(h for h in rec['holdings'] if h['code'] == '600981')
    assert (holding['proposed_action'], holding['action']) == (proposed, 'keep')
    assert all(leg['status'] == 'rejected' for leg in rec['changes'][0]['legs'])
    assert holding['reason'] == saved['proposal']['holdings']['600981']['reason']
    text = page.body.decode()
    assert '裁决后维持，原提案理由：降低单股止损风险' in text
    assert text.count('裁决后维持，原提案理由：') == 1  # No trading legs for 000980.


def test_home_and_mcp_show_adjudicated_change_and_late_posting(bound_snapshot, web, owner_request, mcp_http, tmp_path, monkeypatch):
    conn, creator, snapshot, token, sha = bound_snapshot
    proposal = rotation()
    proposal['holdings']['000980'] = dict(reason='订单仍按期交付')
    change, = proposal['changes']
    change['valid_until'] = '2026-11-29'
    sell, buy = change['legs']
    change['legs'] = [buy | dict(shares=10000), sell | dict(shares=101)]
    proposal['changes'].append(change | dict(legs=[sell], valid_until='2026-11-30'))
    saved = save_for_close(conn, creator, snapshot, '2026-11-26', proposal)
    # The sale occurred before the snapshot but was posted afterwards, alongside a non-trade.
    trade_time = '2026-11-27T14:00:00+08:00'
    posted = account_ledger.submit(conn, api_keys.authenticate(conn, token), 'book', dict(
        expected_version=0, evidence_hashes=[sha],
        events=[dict(kind='sell', occurred_at=trade_time, code='600981', shares=100, price=20),
                dict(kind='deposit', occurred_at=trade_time, cash=1)],
        snapshot=dict(positions={'600981': 300, '000980': 100}, cash=7001, market_values={'600981': 6000, '000980': 1000},
                      total_assets=14001)), tmp_path)
    assert posted['status'] == 'posted'
    read = overview.capital_recommendation(conn, snapshot.account_scope)
    assert read['task'] is None
    rec = read['recommendation']
    assert (rec['id'], rec['close_day'], rec['created_at']) == (saved['id'], '2026-11-26', db.now())
    assert (rec['cash_after'], rec['total_stop_risk_pct']) == (saved['ruling']['cash_after'], saved['ruling']['total_stop_risk_pct'])
    first, second = rec['changes']
    rejected, adjusted = first['legs']
    assert (rejected['name'], rejected['executed_shares'], rejected['status']) == ('丙公司', 0, 'rejected')
    assert (adjusted['name'], adjusted['requested_shares'], adjusted['executed_shares'], adjusted['status']) == ('甲公司', 101, 100, 'adjusted')
    assert first['expired'] and not second['expired'] and 'detail' not in second['legs'][0]
    assert rec['applicability']['status'] == 'ledger_changed'
    assert [h['code'] for h in rec['holdings']] == ['600981', '000980']

    response = web.home(owner_request('/'))
    assert response.context['view']['recommendation'] == rec
    html = BeautifulSoup(response.body, 'html.parser')
    panel = html.find('section', attrs={'aria-labelledby': 'decision-title'})
    text = panel.get_text(' ', strip=True)
    assert '买入 丙公司 10000 股（已拒绝）' in text
    assert '卖出 甲公司 100 股' in text and '已调整，原申请 101 股' in text
    assert adjusted['detail'] in text and rejected['detail'] in text and text.count('已过有效期') == 1
    assert '快照后已入账 1 笔成交，本建议未计入，下次资金决定按最新账本计算' in text
    assert panel.find('form', action='/capital/decision') is None
    assert all(change[field] in text for field in ('funding_source', 'destination', 'reason_vs_keep', 'invalidating_evidence'))
    history = panel.find('summary', string='当时的建议').parent
    assert not history.has_attr('open') and '卖出 甲公司 100 股' in history.get_text(' ', strip=True)
    assert '订单仍按期交付' in history.get_text()
    history.decompose()
    assert '这份建议已不适用' in panel.get_text() and '卖出 甲公司' not in panel.get_text(' ', strip=True)
    assert json.loads(web.home(owner_request('/', accept='application/json')).body)['recommendation'] == rec
    nav = asyncio.run(web.account_nav(owner_request('/account/nav')))
    scored = BeautifulSoup(nav.body, 'html.parser').select_one('td[data-label="改变"]').get_text(' ', strip=True)
    assert '买入 000982 10000 股（已拒绝）' in scored and '卖出 600981 100 股' in scored and '101 股' not in scored

    client, _ = mcp_http
    foreign = save_for_close(conn, creator, replace(snapshot, account_scope=snapshot.account_scope + ':secondary'),
                             '2026-11-27', proposal)
    assert tool_data(client, token, 'capital_recommendation')['data'] == read
    assert tool_data(client, token, 'capital_recommendation', {'recommendation_id': saved['id']})['data'] == read
    missing = tool_data(client, token, 'capital_recommendation', {'recommendation_id': 999})['data']
    assert tool_data(client, token, 'capital_recommendation', {'recommendation_id': foreign['id']})['data'] == missing
    assert missing['recommendation'] is None
    assert read['recommendation']['comparison'] is None and read['recommendation']['policy_notice'] is None
    assert 'risk_advisories' not in read['recommendation']

    api_keys.enable_web_proxy(conn)
    proxy_panel = BeautifulSoup(web.home(owner_request('/')).body, 'html.parser').find('section', attrs={'aria-labelledby': 'decision-title'})
    assert proxy_panel.find('form', action='/capital/decision') is None

    later_snapshot = replace(snapshot, as_of=datetime.fromisoformat('2026-11-30T15:00:00+08:00'))
    later_keep = dict(decision='keep', changes=[], keep_reason='等待披露',
                      holdings={c: dict(reason='观察') for c in later_snapshot.holdings})
    non_trade_saved = save_for_close(conn, creator, later_snapshot, '2026-11-27', later_keep)
    assert non_trade_saved['id'] != saved['id']
    monkeypatch.setattr(db, 'now', lambda: '2026-11-30T16:00:00+08:00')
    deposit = account_ledger.submit(conn, api_keys.authenticate(conn, token), 'book', dict(
        expected_version=1, evidence_hashes=[sha],
        events=[dict(kind='deposit', occurred_at='2026-11-30T16:00:00+08:00', cash=100)],
        snapshot=dict(positions={'600981': 300, '000980': 100}, cash=7101, market_values={'600981': 6000, '000980': 1000},
                      total_assets=14101)), tmp_path)
    assert deposit['status'] == 'posted'
    deposit_read = overview.capital_recommendation(conn, snapshot.account_scope)
    assert deposit_read['recommendation']['trade_notice'] == '快照后账本有新入账变动，本建议未计入，下次资金决定按最新账本计算'
    assert deposit_read['recommendation']['applicability']['status'] == 'ledger_changed'


@pytest.mark.parametrize(('deadlines', 'status'), [
    (('2026-11-28', '2026-11-29'), 'expired'),
    (('2026-11-29', '2026-11-30'), 'partially_expired'),
    (('2026-11-30', '2026-12-01'), 'current'),
])
def test_home_expiry_of_frozen_changes(bound_snapshot, web, owner_request, deadlines, status):
    conn, creator, snapshot, _, _ = bound_snapshot
    proposal = rotation()
    proposal['holdings']['000980'] = dict(reason='订单仍按期交付')
    change, = proposal['changes']
    proposal['changes'] = [change | dict(legs=[leg], valid_until=deadline, reason_vs_keep=reason)
                           for leg, deadline, reason in zip(change['legs'], deadlines, ('降低持仓风险', '候选股价格合适'), strict=True)]
    save_for_close(conn, creator, snapshot, '2026-11-26', proposal)

    page = web.home(owner_request('/'))
    rec = page.context['view']['recommendation']
    assert rec['applicability']['status'] == status
    panel = BeautifulSoup(page.body, 'html.parser').find('section', attrs={'aria-labelledby': 'decision-title'})
    # Each visible action carries its own window, even when the two legs expire on different days.
    assert [t['datetime'] for t in panel.select('.decision-calls time')] == [
        day for day in deadlines if day >= '2026-11-30']
    for fold in panel.find_all('details'):
        fold.decompose()
    visible = panel.get_text(' ', strip=True)
    assert ('降低持仓风险' in visible, '候选股价格合适' in visible, '这份建议已不适用' in visible) == (
        status == 'current', status != 'expired', status == 'expired')
    if status == 'current':
        assert 'review_items' not in rec and 'evidence' not in rec['changes'][0]


@pytest.mark.parametrize('scenario', ['switch', 'reactivate', 'unavailable'])
def test_published_change_requires_its_effective_activation(bound_snapshot, web, owner_request, mcp_http, monkeypatch, scenario):
    from a_share_research.policy import account_view

    conn, creator, snapshot, token, _ = bound_snapshot
    proposal = rotation()
    proposal['holdings']['000980'] = dict(reason='订单稳定')
    saved = save_for_close(conn, creator, snapshot, '2026-11-27', proposal)
    assert overview.home_overview(conn)['recommendation']['applicability']['status'] == 'current'
    if scenario == 'unavailable':
        monkeypatch.setattr(account_view, 'active_activation', lambda conn: None)
    else:
        identity = snapshot.identity
        if scenario == 'switch':
            identity = registry.register(conn, PARAMETERS | dict(drawdown_halt_amount=100))['identity']
        registry.activate(conn, identity, expected_id=snapshot.activation_id, request_id='change', reason='fixture')

    page = web.home(owner_request('/'))
    panel = BeautifulSoup(page.body, 'html.parser').find('section', attrs={'aria-labelledby': 'decision-title'})
    history = panel.find('summary', string='当时的建议').parent
    assert '买入 丙公司 100 股' in history.get_text(' ', strip=True)
    history.decompose()
    assert '这份建议已不适用' in panel.get_text() and '买入 丙公司' not in panel.get_text(' ', strip=True)
    rec = page.context['view']['recommendation']
    assert rec['applicability']['status'] == ('policy_unavailable' if scenario == 'unavailable' else 'policy_changed')
    assert '政策' in rec['applicability']['reason']
    assert json.loads(web.home(owner_request('/', accept='application/json')).body)['recommendation'] == rec
    assert tool_data(mcp_http[0], token, 'capital_recommendation')['data']['recommendation'] == rec
    assert ledger.get(conn, saved['id']) == saved


def test_capital_review_does_not_reconstruct_missing_inputs(bound_snapshot, tmp_path):
    from support import offline_scoring

    conn, creator, snapshot, _, _ = bound_snapshot
    proposal = rotation()
    proposal['holdings']['000980'] = dict(reason='订单稳定')
    saved = save_for_close(conn, creator, snapshot, '2026-11-27', proposal)
    result = offline_scoring.load().capital_review(tmp_path / 'app.db')
    assert result['rows'] == [] and [r['id'] for r in result['missing_decisions']] == [saved['id']]


def test_home_and_mcp_project_comparison_and_drawdown_policy_notice(bound_snapshot, web, owner_request, mcp_http):
    from a_share_research import capital_material
    conn, creator, snapshot, token, _ = bound_snapshot
    proposal = rotation()
    snapshot = replace(snapshot, citable_evidence=(ledger.DecisionEvidence('E1', '600981', '新正式报告 #19', True),))
    proposal['changes'][0]['evidence_ids'] = ['E1']
    proposal['holdings']['000980'] = dict(reason='订单稳定')
    cards = {
        '600981': {'card_status': '有效', 'expected_return': 0.0435, 'conservative_return': -0.02, 'horizon_years': 2.41},
        '000982': {'card_status': '有效', 'expected_return': 0.1085, 'conservative_return': 0.01, 'horizon_years': 2.41},
    }
    legs = [Leg(**leg) for change in proposal['changes'] for leg in change['legs']]
    ruled = capital_material.rule(snapshot, PARAMETERS, legs, cards=cards)
    proposal['alternatives'] = [dict(legs=[dict(side='sell', code='600981', shares=100)], verdict='留现预期少于持有'),
                                dict(legs=[dict(side='sell', code='000980', shares=100)], verdict='缺估值')]
    alternative = capital_material.rule(snapshot, PARAMETERS, [Leg('sell', '600981', 100)], cards=cards)
    unvalued = capital_material.rule(snapshot, PARAMETERS, [Leg('sell', '000980', 100)], cards=cards)
    ruled['alternatives'] = [dict(legs=r['legs'], comparison=r['comparison']) for r in (alternative, unvalued)]
    saved = ledger.save(conn, request_id=ledger.task_key(snapshot.account_scope, '2026-11-28'),
                        created_by=creator, snapshot=snapshot, proposal=proposal, ruling=ruled,
                        candidate_codes=snapshot.candidate_closes, close_day='2026-11-28')
    read = overview.capital_recommendation(conn, snapshot.account_scope)
    assert read['recommendation']['id'] == saved['id']
    assert read['recommendation']['comparison'] == ruled['comparison']
    assert read['recommendation']['changes'][0]['evidence'] == saved['snapshot']['citable_evidence']
    assert alternative['comparison']['proposed']['tradeoff'] == '代价超过误差'
    assert unvalued['comparison']['proposed']['tradeoff'] == '未知'
    alt, _ = read['recommendation']['alternatives']
    assert alt['verdict'] == '留现预期少于持有' and alt['plan'] == alternative['comparison']['proposed']
    assert [(leg['side'], leg['code'], leg['executed_shares']) for leg in alt['legs']] == [('sell', '600981', 100)]
    # The unvalued alternative's caveat belongs to that plan, not to the shared list read as the proposal's.
    caveat, = [u for u in unvalued['comparison']['proposed']['unknowns'] if u.startswith('000980 ')]
    assert read['recommendation']['unknowns'] and caveat not in read['recommendation']['unknowns']
    assert read['recommendation']['policy_notice'] is None
    assert 'risk_advisories' not in read['recommendation']
    assert tool_data(mcp_http[0], token, 'capital_recommendation')['data'] == read

    response = web.home(owner_request('/'))
    html = BeautifulSoup(response.body, 'html.parser')
    panel = html.find('section', attrs={'aria-labelledby': 'decision-title'})
    text = panel.get_text(' ', strip=True)
    assert [p.find('p').get_text(' ', strip=True) for p in panel.find_all('div', class_='plan')] == [
        '本建议', '仅卖留现 （同样卖出，不买入）', '卖出 甲公司 100 股', '卖出 乙公司 100 股']
    folded = panel.find('details', class_='decision-alternatives')
    assert not folded.has_attr('open') and folded.summary.get_text(strip=True) == '比较过而未采纳的方案 · 2 个'
    plans = panel.find('details', class_='decision-plans')
    assert not plans.has_attr('open') and '方案对照' in plans.summary.get_text()
    assert caveat in folded.find_all('div', class_='plan')[1].get_text() and caveat not in plans.get_text()
    assert '未采纳 · 留现预期少于持有' in folded.get_text(' ', strip=True)
    proposed = ruled['comparison']['proposed']
    assert plans.find('dl').find('dd').get_text(strip=True) == f"{proposed['expected_net_diff_yuan']:+,.2f}元"
    assert '组合止损风险' in text and '组合止损风险参考' not in text
    reason = proposal['changes'][0]['reason_vs_keep']
    assert text.index(reason) < text.index('E1 · 600981 · 新正式报告 #19') < text.index('资金去向')
    assert '仓位/风控参考' not in text
    for detail in panel.find_all('details'):
        detail.decompose()
    visible = panel.get_text(' ', strip=True)
    assert '裁决后现金' in visible and '裁决后组合止损风险' in visible and '推翻证据' in visible
    # The head sets the ruled cash against keeping everything, and the body opens with why these stocks.
    before = ruled['comparison']['keep']['cash_yuan']
    assert re.search(rf'{before:,.0f}% 变为 → {ruled["cash_after"]:,.0f} 元'.replace('%', ''), visible)
    assert f"{proposed['expected_net_diff_yuan']:+,.0f} 元" in visible
    assert proposal['holdings']['600981']['reason'] in visible
    assert '维持 1 只' in text and '测算口径与未知项' in text

    halted_snapshot = replace(snapshot, pool_high_water=snapshot.total_assets + Decimal('15000'),
                              pool_drawdown=Decimal('15000'))
    keep = dict(decision='keep', changes=[], keep_reason='已达回撤停买线，现有持仓不强迫卖出',
                holdings={code: dict(reason='继续观察') for code in snapshot.holdings},
                alternatives=proposal['alternatives'][:1])
    halted_ruled = capital_material.rule(halted_snapshot, PARAMETERS, [])
    halted_alt = capital_material.rule(halted_snapshot, PARAMETERS, [Leg('sell', '600981', 100)], cards=cards)
    halted_ruled['alternatives'] = [dict(legs=halted_alt['legs'], comparison=halted_alt['comparison'])]
    ledger.save(conn, request_id=ledger.task_key(snapshot.account_scope, '2026-11-29'),
                created_by=creator, snapshot=halted_snapshot, proposal=keep, ruling=halted_ruled,
                candidate_codes=halted_snapshot.candidate_closes, close_day='2026-11-29')
    halted_read = overview.capital_recommendation(conn, snapshot.account_scope)
    notice = halted_read['recommendation']['policy_notice']
    assert notice is not None and '停买线' in notice and '禁止新增买入' in notice and '不强迫卖出' in notice
    assert tool_data(mcp_http[0], token, 'capital_recommendation')['data'] == halted_read
    halted_text = BeautifulSoup(web.home(owner_request('/')).body, 'html.parser').find('section', attrs={'aria-labelledby': 'decision-title'}).get_text(' ', strip=True)
    assert notice in halted_text and '维持现状' in halted_text
    # A keep shows the alternatives the author weighed but not the per-holding reasons or the ruled cash line.
    assert '比较过而未采纳的方案 · 1 个' in halted_text and '未采纳 · 留现预期少于持有' in halted_text
    assert '方案对照' not in halted_text and '本建议' not in halted_text
    assert '继续观察' not in halted_text and '裁决后现金' not in halted_text and '测算口径与未知项' in halted_text


def test_home_empty_failed_newer_task_and_keep(bound_snapshot, web, owner_request):
    conn, creator, snapshot, _, _ = bound_snapshot
    assert '尚未生成' in web.home(owner_request('/')).body.decode()
    def task(scope, day, status, error):
        conn.execute("""INSERT INTO capital_decision_tasks(request_id,scope,close_day,created_by,created_at,status,calls,error)
                        VALUES (?,?,?,?,?,?,'[]',?)""", (ledger.task_key(scope, day), scope, day, creator, db.now(), status, error))

    task(snapshot.account_scope, '2026-11-27', 'failed', '收盘价缺失')
    task(snapshot.account_scope + ':secondary', '2026-11-30', 'failed', '其他账户的失败')
    response = web.home(owner_request('/'))
    assert '收盘价缺失' in response.body.decode() and '其他账户的失败' not in response.body.decode()
    keep = dict(decision='keep', changes=[], keep_reason='等待订单数据披露',
                holdings={code: dict(reason='逐股维持理由') for code in snapshot.holdings})
    save_for_close(conn, creator, snapshot, '2026-11-26', keep)
    response = web.home(owner_request('/'))
    html = response.body.decode()
    assert '维持现状' in html and keep['keep_reason'] in html and '逐股维持理由' not in html
    assert response.context['view']['task'] == dict(status='failed', error='收盘价缺失', close_day='2026-11-27')
    task(snapshot.account_scope, '2026-11-30', 'done', None)
    assert overview.capital_recommendation(conn, snapshot.account_scope)['task'] is None


def test_nav_scores_scoped_changes_and_mcp_shares_the_frozen_checkpoints(bound_snapshot, web, owner_request, mcp_http):
    conn, creator, snapshot, token, _ = bound_snapshot
    proposal = rotation()
    proposal['holdings']['000980'] = dict(reason='订单稳定')
    proposal['changes'][0]['legs'] = proposal['changes'][0]['legs'][:1]
    first_fill = '2026-05-29'
    mark = dict(date='2026-11-30', adopt_assets='14020.30', hold_assets='14000.00', difference='20.30')
    checkpoints = {'3m': dict(date='2026-08-31', adopt_assets='14005.20', hold_assets='14000.00', difference='5.20'),
                   '6m': mark}
    fill = dict(index=0, code='600981', shares=100, side='sell', valid_until='2026-12-01', status='filled',
                reason=None, date=first_fill, price='20.00', cash_delta='1993.98')
    point = dict(date='2026-11-30', stock='0.1234', pool='0.0500', top='0.0800', excess='0.0734')
    bought = dict(fill, code='000982', side='buy', peers=dict(batch_id=7, group='S10', pool=['000982'], top=['000982']),
                  selection=dict(date=first_fill, base={}, ratios={}, checkpoints={'6m': point}, mark=point))
    result = dict(legs=[fill, bought], trades=[dict(path='adopt', source='recommendation', **fill)], mark=mark,
                  checkpoints=checkpoints, finished=False, first_fill=first_fill)
    # 05-28 repeats the unexecuted 05-27 sale on unchanged shares. 05-29 sells within the host's over-budget reduction.
    over_budget = snapshot.holdings | {'600981': ledger.PricedHolding(600, 600, Decimal('17'), 'A', Decimal('20'))}
    for day, scope, holdings in [('2026-05-27', snapshot.account_scope, snapshot.holdings),
                                 ('2026-05-28', snapshot.account_scope, snapshot.holdings),
                                 ('2026-05-29', snapshot.account_scope, over_budget),
                                 ('2026-05-26', 'other-pool', snapshot.holdings)]:
        frozen = replace(snapshot, account_scope=scope, holdings=holdings,
                         as_of=snapshot.as_of.replace(month=5, day=int(day[-2:])))
        saved = save_for_close(conn, creator, frozen, day, proposal)
        conn.execute('INSERT INTO capital_simulations(recommendation_id,state) VALUES(?,?)',
                     (saved['id'], gate.canonical(dict(result=result))))
    data = tool_data(mcp_http[0], token, 'capital_recommendation')['data']['recommendation']
    assert data['simulation'] == result | {'error': None}
    assert '建议增值' not in web.home(owner_request('/')).body.decode()


def test_home_and_mcp_compare_a_change_with_the_unexecuted_one_before_it(bound_snapshot, web, owner_request, mcp_http):
    # Close days 2026-12-07 to 12-11: the book did not change while each day trimmed different holdings.
    conn, creator, snapshot, token, _ = bound_snapshot
    proposal = rotation()
    proposal['holdings']['000980'] = dict(reason='订单仍按期交付')
    first = save_for_close(conn, creator, snapshot, '2026-11-25', proposal)
    trimmed = rotation()
    trimmed['holdings']['000980'] = dict(reason='回款放缓')
    trimmed['changes'][0]['legs'] = [dict(side='sell', code='600981', shares=200),
                                     dict(side='sell', code='000980', shares=100),
                                     dict(side='buy', code='000982', shares=100, framework='A通用')]
    save_for_close(conn, creator, snapshot, '2026-11-26', trimmed)
    rec = tool_data(mcp_http[0], token, 'capital_recommendation')['data']['recommendation']
    assert rec['versus_previous'] == dict(
        recommendation_id=first['id'], close_day='2026-11-25', decision='change', same_book=True,
        ledger_status='unknown',
        net_shares={'000982': 100, '600981': -100}, valid_until='2026-12-01',
        changes=[dict(code='000980', name='乙公司', previous=0, current=-100),
                 dict(code='600981', name='甲公司', previous=-100, current=-200)])
    text = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', '', web.home(owner_request('/')).body.decode()))
    assert '相对 2026-11-25 的建议（持仓与现金相同，但缺少完整账本水位记录，无法确认期间变动）： 乙公司：不动 → 卖出 100 股' in text
    assert '上次未执行' not in text and '尚未执行' not in text
    assert '甲公司：卖出 100 股 → 卖出 200 股' in text

    # The same trades again read as a repeat; once the owner posts, the book differs and nothing is compared.
    save_for_close(conn, creator, snapshot, '2026-11-27', trimmed)
    again = overview.capital_recommendation(conn, snapshot.account_scope)['recommendation']['versus_previous']
    assert again['same_book'] and again['changes'] == []
    page = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', '', web.home(owner_request('/')).body.decode()))
    assert '与 2026-11-26 的建议净股数相同；持仓与现金相同，但缺少完整账本水位记录，无法确认期间变动。' in page
    # Same-close reruns still compare against the earlier close day rather than the superseded same-day record.
    ledger.save(conn, request_id=ledger.task_key(snapshot.account_scope, '2026-11-27', version=1),
                created_by=creator, snapshot=snapshot, proposal=proposal, ruling=ruling(snapshot, proposal),
                candidate_codes=snapshot.candidate_closes, close_day='2026-11-27', ledger_version=1)
    same_day = overview.capital_recommendation(conn, snapshot.account_scope)['recommendation']['versus_previous']
    assert same_day['close_day'] == '2026-11-26'

    # Stepping back to keep shows the withdrawn trades; a change after keep (or after a fully rejected change) is not "unexecuted".
    keep = dict(decision='keep', changes=[], keep_reason='等待下一期订单验证',
                holdings={code: dict(reason='维持观察') for code in snapshot.holdings})
    save_for_close(conn, creator, snapshot, '2026-11-28', keep)
    withdrawn = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', '', web.home(owner_request('/')).body.decode()))
    assert '相对 2026-11-27 的建议（持仓与现金相同，但缺少完整账本水位记录，无法确认期间变动）： 丙公司：买入 100 股 → 不动' in withdrawn
    assert '甲公司：卖出 100 股 → 不动' in withdrawn
    save_for_close(conn, creator, snapshot, '2026-11-29', trimmed)
    assert overview.capital_recommendation(conn, snapshot.account_scope)['recommendation']['versus_previous'] is None
    assert 'versus-previous' not in web.home(owner_request('/')).body.decode()

    rejected = rotation()
    rejected['holdings']['000980'] = dict(reason='订单仍按期交付')
    rejected['changes'][0]['legs'] = [dict(side='buy', code='000982', shares=10000, framework='A通用')]
    save_for_close(conn, creator, snapshot, '2026-11-30', rejected)
    save_for_close(conn, creator, snapshot, '2026-12-01', keep)
    assert overview.capital_recommendation(conn, snapshot.account_scope)['recommendation']['versus_previous'] is None
    assert 'versus-previous' not in web.home(owner_request('/')).body.decode()

    moved = replace(snapshot, cash=snapshot.cash + 1)
    save_for_close(conn, creator, moved, '2026-12-02', trimmed)
    save_for_close(conn, creator, replace(moved, cash=moved.cash + 1), '2026-12-03', trimmed)
    latest = overview.capital_recommendation(conn, snapshot.account_scope)['recommendation']
    assert latest['versus_previous'] is None
    assert 'versus-previous' not in web.home(owner_request('/')).body.decode()


def test_home_and_mcp_show_add_trigger_reference_and_benchmark_breakeven_with_legacy_compat(bound_snapshot, web, owner_request, mcp_http):
    from support.continuation import insert_captured_report
    from a_share_research import research_queries
    from a_share_research.policy import research_cards

    conn, creator, snapshot, token, _ = bound_snapshot
    trigger = {'metric': 'T.op_cash', 'period': '2026-12-31', 'op': '>=', 'value': 200}
    run_h = db.create_run(conn, '600981', status='done')
    insert_captured_report(conn, run_h, '600981', '甲公司', '2026-09-30', True, '值得继续研究',
                           dict(summary='持仓检查点', stance_calc=dict(action='现在分批', add_trigger=trigger)))
    report_h, = conn.execute('SELECT id FROM reports WHERE run_id=?', (run_h,)).fetchone()
    conn.execute("""
        INSERT INTO disclosure_checks(report_id, code, item_ref, kind, metric, period, source,
                                      source_identity, announced, observed, outcome, reason, checked_at)
        VALUES (?, '600981', 'add_trigger', 'add_trigger', 'T.op_cash', '2026-12-31', 'periodic',
                'ann-h', '2026-11-26', '{"low":"120","high":"120"}', 'missed', NULL, ?)
    """, (report_h, db.now()))
    run_c = db.create_run(conn, '000982', status='done')
    insert_captured_report(conn, run_c, '000982', '丙公司', '2026-09-30', True, '值得继续研究',
                           dict(summary='开仓检查点', stance_calc=dict(action='现在分批', add_trigger=trigger)))
    report_c, = conn.execute('SELECT id FROM reports WHERE run_id=?', (run_c,)).fetchone()

    sleeve = ledger.PricedHolding(5000, 5000, None, None, Decimal('1.106'))
    with_sleeve = replace(
        snapshot,
        cash=Decimal('500'),
        total_assets=Decimal('15030'),
        holdings=snapshot.holdings | {'515800': sleeve},
        evidence_refs=snapshot.evidence_refs | {'report_ids': [report_h], 'candidate_report_ids': [report_c]},
    )
    cards = {
        '600981': {'card_status': '有效', 'expected_return': 0.14, 'conservative_return': 0.02, 'horizon_years': 2.0},
        '000982': {'card_status': '有效', 'expected_return': 0.16, 'conservative_return': 0.04, 'horizon_years': 2.0},
    }
    proposal = dict(
        decision='change',
        holdings={'600981': dict(reason='价格达门槛，结合检查点权衡'), '000980': dict(reason='维持'),
                  '515800': dict(reason='卖出基准仓筹资')},
        changes=[dict(
            legs=[dict(side='sell', code='515800', shares=3000),
                  dict(side='buy', code='600981', shares=100),
                  dict(side='buy', code='000982', shares=100, framework='A通用')],
            funding_source='账户现金与释放 515800', destination='加仓甲公司并开仓丙公司',
            reason_vs_keep='扣费后预期收益为正', invalidating_evidence='经营现金流继续恶化', valid_until='2026-12-05',
        )],
    )
    for code, rid, held in [('600981', report_h, snapshot.holdings['600981'].shares), ('000982', report_c, None)]:
        check = research_cards.add_trigger_check_summary(research_queries.card_checks(conn, rid))
        cards[code]['add_trigger_reference'] = research_cards.add_trigger_reference(
            trigger, check, report_id=rid, held_shares=held)
    legs = [Leg(**leg) for leg in proposal['changes'][0]['legs']]
    ruled = capital_material.rule(with_sleeve, PARAMETERS | {'max_position_risk_pct': 20, 'max_portfolio_risk_pct': 30},
                                  legs, cards=cards)
    ledger.save(conn, request_id=ledger.task_key(with_sleeve.account_scope, '2026-11-28'),
                created_by=creator, snapshot=with_sleeve, proposal=proposal, ruling=ruled,
                candidate_codes=with_sleeve.candidate_closes, close_day='2026-11-28')

    read = overview.capital_recommendation(conn, with_sleeve.account_scope)
    assert tool_data(mcp_http[0], token, 'capital_recommendation')['data'] == read
    rec = read['recommendation']
    sell_sleeve, add_held, open_cand = rec['changes'][0]['legs']
    assert 'add_trigger_reference' not in sell_sleeve
    assert add_held['add_trigger_reference']['mode'] == 'holding_add'
    assert add_held['add_trigger_reference']['check']['status'] == 'missed'
    assert open_cand['add_trigger_reference']['mode'] == 'opening_buy'
    assert open_cand['add_trigger_reference']['check']['status'] == 'pending'
    breakeven = rec['comparison']['proposed']['benchmark_breakeven_annual_return']
    assert breakeven is not None and breakeven > 0

    text = BeautifulSoup(web.home(owner_request('/')).body, 'html.parser').find('section', attrs={'aria-labelledby': 'decision-title'}).get_text(' ', strip=True)
    assert '检查点参考 · 冻结检查点：2026-12-31 经营现金流 ≥ 200 亿元（已披露未达标' in text
    assert '按政策定仓指南，检查点不阻止首批开仓' in text
    assert f'基准盈亏平衡年化 {breakeven * 100:+.2f}%' in text and '515800 低于此值本方案预期跑赢维持' in text

    # A later disclosure has a separate timestamp; never attribute it to the earlier decision.
    conn.execute("""
        INSERT INTO disclosure_checks(report_id, code, item_ref, kind, metric, period, source,
                                      source_identity, announced, observed, outcome, reason, checked_at)
        VALUES (?, '000982', 'add_trigger', 'add_trigger', 'T.op_cash', '2026-12-31', 'periodic',
                'ann-c', '2027-03-01', '{"low":"220","high":"220"}', 'met', NULL, ?)
    """, (report_c, '2027-03-01T10:00:00+08:00'))
    updated = overview.capital_recommendation(conn, with_sleeve.account_scope)
    assert tool_data(mcp_http[0], token, 'capital_recommendation')['data'] == updated
    opening = updated['recommendation']['changes'][0]['legs'][-1]
    assert opening['add_trigger_reference'] == open_cand['add_trigger_reference']
    assert opening['latest_check']['status'] == 'met'
    assert '后续披露 · 2027-03-01 · 已披露达标' in web.home(owner_request('/')).body.decode()

    # Pre-feature receipts have neither frozen references nor the benchmark comparison.
    legacy_ruled = ruled | {'legs': [{k: v for k, v in leg.items() if k != 'add_trigger_reference'}
                                     for leg in ruled['legs']]}
    legacy_proposed = {k: v for k, v in ruled['comparison']['proposed'].items() if k != 'benchmark_breakeven_annual_return'}
    legacy_ruled['comparison'] = ruled['comparison'] | {'proposed': legacy_proposed}
    legacy_snapshot = ledger.SNAPSHOT.dump_python(
        replace(with_sleeve, evidence_refs={'report_ids': [99999], 'candidate_report_ids': []}), mode='json', exclude_none=True)
    legacy_proposal = ledger._resolved(with_sleeve, proposal, legacy_ruled)
    legacy_id, = conn.execute("""
        INSERT INTO capital_recommendations(request_id, close_day, created_at, created_by, snapshot, proposal, ruling)
        VALUES ('legacy-no-breakeven', '2026-11-29', ?, ?, ?, ?, ?) RETURNING id
    """, (db.now(), creator, gate.canonical(legacy_snapshot),
          gate.canonical(legacy_proposal), gate.canonical(legacy_ruled))).fetchone()
    legacy_read = overview.capital_recommendation(conn, with_sleeve.account_scope, recommendation_id=legacy_id)
    assert tool_data(mcp_http[0], token, 'capital_recommendation', {'recommendation_id': legacy_id})['data'] == legacy_read
    assert 'benchmark_breakeven_annual_return' not in legacy_read['recommendation']['comparison']['proposed']
    assert all('add_trigger_reference' not in leg for leg in legacy_read['recommendation']['changes'][0]['legs'])
    legacy_html = web.home(owner_request('/')).body.decode()
    assert '基准盈亏平衡年化' not in legacy_html and '检查点参考' not in legacy_html


def test_attribution_edge_cases_and_legacy_compatibility(tmp_path):
    from a_share_research import capital_material
    from a_share_research.policy import portfolio_scenario as ps

    with closing(db.migrate_database(tmp_path / 'm2_edges.db')) as conn:
        owner = api_keys.authenticate(conn, api_keys.create(conn, 'fixture', role='owner'))
        params = policy(max_position_risk_pct=9, max_portfolio_risk_pct=25) | dict(
            drawdown_halt_amount=15000, slippage_bps=10, off_account_strategy_cash=0)
        manifest = registry.register(conn, params)
        active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='m2-edge-policy', reason='m2')

        def make_snapshot(scope: str, day: str, holdings: dict, *, addable: tuple[str, ...] = ()) -> ledger.Snapshot:
            return ledger.Snapshot(
                as_of=datetime.fromisoformat(f'{day}T15:00:00+08:00'), account_scope=scope,
                cash=Decimal('5000'), total_assets=Decimal('15000'),
                holdings=holdings, candidate_closes={'000982': Decimal('10')},
                ready_codes=('000982',), addable_codes=addable,
                pool_high_water=Decimal('15000'), pool_drawdown=Decimal('0'),
                identity=manifest['identity'], activation_id=active['id'],
                evidence_refs={'report_ids': [], 'monitor_evaluation_ids': []},
            )

        def freeze(scope: str, day: str, holdings: dict, changes: list[dict], *, addable: tuple[str, ...] = ()) -> dict:
            snap = make_snapshot(scope, day, holdings, addable=addable)
            proposal = dict(
                decision='change',
                holdings={code: dict(reason='调整') for code in holdings},
                changes=changes,
            )
            legs = [Leg(**leg) for ch in changes for leg in ch['legs']]
            ruled = capital_material.rule(snap, params, legs)
            return ledger.save(
                conn, request_id=ledger.task_key(scope, day), created_by=owner.key_id,
                snapshot=snap, proposal=proposal, ruling=ruled,
                candidate_codes=snap.candidate_closes, close_day=day,
            )

        base_holding = {'600001': ledger.PricedHolding(500, 500, Decimal('7'), 'A', Decimal('10'))}
        mk_change = lambda legs: dict(
            legs=legs, funding_source='减持', destination='现金',
            reason_vs_keep='示例', invalidating_evidence='无', valid_until='2026-12-31',
        )

        # 0. Reject retired `research` field and conflicting explicit holding action direction.
        edge_snap = make_snapshot('reject-edges', '2026-12-01', base_holding)
        edge_prop = dict(
            decision='change',
            holdings={'600001': dict(reason='调整')},
            changes=[mk_change([dict(side='sell', code='600001', shares=100)])],
        )
        for bad_research in ([], [dict(code='600001', gap_index=0)]):
            bad_prop = edge_prop | dict(research=bad_research)
            with pytest.raises(ValidationError, match='research'):
                ledger.save(conn, request_id='bad-research', created_by=owner.key_id, snapshot=edge_snap,
                            proposal=bad_prop, ruling=ruling(edge_snap, bad_prop),
                            candidate_codes=edge_snap.candidate_closes, close_day='2026-12-01')
        assert _latest(conn, 'reject-edges') is None
        bad_dir = dict(edge_prop, holdings={'600001': dict(reason='调整', action='exit')})
        with pytest.raises(ValueError, match='action'):
            ledger.validate_proposal(bad_dir, edge_snap, edge_snap.candidate_closes)

        # 0b. Split-sell attribution follows cumulative executed shares against host reduction budget.
        split_params = policy(max_position_risk_pct=9, max_portfolio_risk_pct=20) | dict(
            drawdown_halt_amount=15000, slippage_bps=10, off_account_strategy_cash=0)
        split_snap = ledger.Snapshot(
            as_of=datetime.fromisoformat('2026-12-01T15:00:00+08:00'), account_scope='m2-exp',
            cash=Decimal('5000'), total_assets=Decimal('10000'),
            holdings={'600001': ledger.PricedHolding(500, 500, Decimal('8'), 'A', Decimal('10'))},
            candidate_closes={}, ready_codes=(), addable_codes=(),
            pool_high_water=Decimal('10000'), pool_drawdown=Decimal('0'),
            identity=manifest['identity'], activation_id=active['id'],
            evidence_refs={'report_ids': [], 'monitor_evaluation_ids': []},
        )

        def run_split(day: str, raw_legs: list[dict]) -> tuple[ps.Adjudication, dict]:
            snap_day = replace(split_snap, as_of=datetime.fromisoformat(f'{day}T15:00:00+08:00'))
            prop = dict(decision='change', holdings={'600001': dict(reason='控制单股止损风险')},
                        changes=[mk_change(raw_legs)])
            parsed = ledger.validate_proposal(prop, snap_day, snap_day.candidate_closes)
            adj = ps.adjudicate_plan(
                snap_day.holdings, {'600001': Decimal('10')}, [Leg(**leg) for leg in raw_legs],
                cash=snap_day.cash, total_assets=snap_day.total_assets,
                risk_policy=split_params, pool_drawdown=snap_day.pool_drawdown,
            )
            ruled = capital_material.rule(snap_day, split_params, [Leg(**leg) for leg in raw_legs])
            saved = ledger.save(
                conn, request_id=ledger.task_key('m2-exp', day), created_by=owner.key_id,
                snapshot=snap_day, proposal=prop, ruling=ruled,
                candidate_codes=snap_day.candidate_closes, close_day=day, parsed=parsed,
            )
            conn.execute('INSERT INTO capital_simulations(recommendation_id, state) VALUES (?, ?)',
                         (saved['id'], gate.canonical(dict(result=dict(
                             legs=[], trades=[], first_fill=day, finished=False, checkpoints={},
                             mark=dict(date=day, adopt_assets='10000.00', hold_assets='10000.00', difference='10.00'))))))
            return adj, saved

        adj_200, saved_200 = run_split('2026-12-01', [dict(side='sell', code='600001', shares=200)])
        adj_split, saved_split = run_split('2026-12-02', [
            dict(side='sell', code='600001', shares=100),
            dict(side='sell', code='600001', shares=100),
        ])
        adj_100, saved_100 = run_split('2026-12-03', [dict(side='sell', code='600001', shares=100)])
        assert adj_200.reductions['600001']['required_shares'] == 100
        assert [leg.settlement.fees for leg in adj_200.legs] == [Decimal('6.02')]
        assert [leg.settlement.fees for leg in adj_split.legs] == [Decimal('5.51'), Decimal('5.51')]
        assert [leg.settlement.fees for leg in adj_100.legs] == [Decimal('5.51')]
        assert (saved_200['ruling']['origin'], saved_split['ruling']['origin'], saved_100['ruling']['origin']) == ('ai', 'ai', 'host')
        split_rows = {r['close_day']: r['origin'] for r in overview.capital_scores(conn, 'm2-exp')['rows']}
        assert split_rows == {'2026-12-01': 'ai', '2026-12-02': 'ai', '2026-12-03': 'host'}

        # 1. Cross-changes split exceeds required_shares -> ai, net_trades=-200, action='reduce'.
        cross = freeze('cross', '2026-12-01', base_holding, [
            mk_change([dict(side='sell', code='600001', shares=100)]),
            mk_change([dict(side='sell', code='600001', shares=100)]),
        ])
        assert cross['ruling']['reductions']['600001']['required_shares'] == 100
        assert cross['ruling']['origin'] == 'ai'
        assert ledger.net_trades(cross['ruling']['legs']) == {'600001': -200}
        assert cross['proposal']['holdings']['600001']['action'] == 'reduce'

        # 2. Mixed buy+sell on the same stock (net sell 200 <= required_shares 200) must NOT net out to 'host'.
        mixed = freeze('mixed', '2026-12-01',
                       {'600001': ledger.PricedHolding(600, 600, Decimal('7'), 'A', Decimal('10'))},
                       [mk_change([dict(side='sell', code='600001', shares=300),
                                   dict(side='buy', code='600001', shares=100)])],
                       addable=('600001',))
        assert mixed['ruling']['reductions']['600001']['required_shares'] == 200
        assert all(leg['status'] == 'executable' for leg in mixed['ruling']['legs'])
        assert ledger.net_trades(mixed['ruling']['legs']) == {'600001': -200}
        assert mixed['proposal']['holdings']['600001']['action'] == 'reduce'
        assert mixed['ruling']['origin'] == 'ai'
        assert mixed['ruling']['origin'] == ledger.derive_origin(
            list(reversed(mixed['ruling']['legs'])), mixed['ruling']['reductions'])

        # 3. Partial rejection leaves only a qualifying host sell -> still 'host'.
        partial = freeze('partial', '2026-12-01',
                         {'600001': ledger.PricedHolding(500, 200, Decimal('7'), 'A', Decimal('10'))},
                         [mk_change([dict(side='sell', code='600001', shares=100),
                                     dict(side='sell', code='600001', shares=400),
                                     dict(side='buy', code='000982', shares=10000, framework='A')])])
        assert [leg['executed_shares'] for leg in partial['ruling']['legs']] == [100, 0, 0]
        assert partial['ruling']['origin'] == 'host'

        # 4. All-rejected change -> origin='ai', action='keep', proposed_action='exit', contributes no totals.
        all_rej = freeze('all-rejected', '2026-12-01',
                         {'600001': ledger.PricedHolding(500, 100, Decimal('7'), 'A', Decimal('10'))},
                         [mk_change([dict(side='sell', code='600001', shares=500)])])
        assert all_rej['ruling']['origin'] == 'ai'
        assert all_rej['proposal']['holdings']['600001']['proposed_action'] == 'exit'
        assert all_rej['proposal']['holdings']['600001']['action'] == 'keep'
        scores_rej = overview.capital_scores(conn, 'all-rejected')
        assert [(r['origin'], r['status']) for r in scores_rej['rows']] == [('ai', '无可执行交易')]
        assert scores_rej['totals'] == {} and scores_rej['weighted_mean_pct'] == {}

        # 5. Multi-stock: both within limit -> 'host'; one within & one over / unreduced / None -> 'ai'.
        two = {
            '600001': ledger.PricedHolding(500, 500, Decimal('7'), 'A', Decimal('10')),
            '600002': ledger.PricedHolding(500, 500, Decimal('7'), 'A', Decimal('10')),
        }
        both_ok = freeze('multi-ok', '2026-12-01', two, [mk_change([
            dict(side='sell', code='600001', shares=100),
            dict(side='sell', code='600002', shares=100),
        ])])
        assert both_ok['ruling']['origin'] == 'host'
        one_over = freeze('multi-over', '2026-12-01', two, [mk_change([
            dict(side='sell', code='600001', shares=100),
            dict(side='sell', code='600002', shares=200),
        ])])
        assert one_over['ruling']['origin'] == 'ai'
        assert ledger.derive_origin(one_over['ruling']['legs'], {'600001': {'required_shares': 100},
                                                                  '600002': {'required_shares': None}}) == 'ai'

        # 6. Reject external ruling['origin'] on both change and keep.
        snap_ext = make_snapshot('ext', '2026-12-01', base_holding)
        change_prop = dict(decision='change', holdings={'600001': dict(reason='调整')},
                           changes=[mk_change([dict(side='sell', code='600001', shares=100)])])
        change_rule = capital_material.rule(snap_ext, params, [Leg('sell', '600001', 100)])
        keep_prop = dict(decision='keep', holdings={'600001': dict(reason='等待')}, changes=[], keep_reason='等待')
        keep_rule = capital_material.rule(snap_ext, params, [])
        for bad_origin in ('host', 'ai', None):
            for req_suffix, prop, ruled in (('chg', change_prop, change_rule), ('keep', keep_prop, keep_rule)):
                with pytest.raises(ValueError, match='ruling.origin'):
                    ledger.save(conn, request_id=f'ext-{req_suffix}-{bad_origin}', created_by=owner.key_id,
                                snapshot=snap_ext, proposal=prop, ruling=ruled | {'origin': bad_origin},
                                candidate_codes=snap_ext.candidate_closes, close_day='2026-12-01')
        assert conn.execute("SELECT count(*) FROM capital_recommendations WHERE account_scope='ext'").fetchone()[0] == 0

        # 7. Legacy pre-M2 split-sell without ruling.origin + idempotent retry + mixed DB read.
        legacy_snap = make_snapshot('legacy-mix', '2026-12-01', base_holding)
        legacy_legs = [dict(side='sell', code='600001', shares=100), dict(side='sell', code='600001', shares=100)]
        legacy_prop = dict(decision='change', holdings={'600001': dict(reason='减仓')}, changes=[mk_change(legacy_legs)],
                           research=[dict(code='600001', gap_index=0)])
        legacy_ruling = capital_material.rule(legacy_snap, params, [Leg(**leg) for leg in legacy_legs])
        assert 'origin' not in legacy_ruling
        frozen_snap = ledger.SNAPSHOT.dump_python(legacy_snap, mode='json', exclude_none=True)
        frozen_prop = ledger._resolved(legacy_snap, legacy_prop, legacy_ruling)
        legacy_req = ledger.task_key('legacy-mix', '2026-12-01')
        conn.execute("""INSERT INTO capital_recommendations
            (request_id, close_day, ledger_version, created_at, created_by, snapshot, proposal, ruling)
            VALUES (?, '2026-12-01', NULL, ?, ?, ?, ?, ?)""",
            (legacy_req, db.now(), owner.key_id, gate.canonical(frozen_snap),
             gate.canonical(frozen_prop), gate.canonical(legacy_ruling)))
        # Idempotent retry against legacy record succeeds without adding origin or rewriting the record.
        retried = ledger.save(conn, request_id=legacy_req, created_by=owner.key_id, snapshot=legacy_snap,
                              proposal=legacy_prop, ruling=legacy_ruling,
                              candidate_codes=legacy_snap.candidate_closes, close_day='2026-12-01')
        assert retried['ruling'] == legacy_ruling and 'origin' not in retried['ruling']
        assert retried['proposal']['research'] == legacy_prop['research']
        assert not conn.execute("SELECT 1 FROM runs WHERE intent='capital_followup'").fetchone()
        with pytest.raises(ValueError, match='request_id'):
            ledger.save(conn, request_id=legacy_req, created_by=owner.key_id, snapshot=legacy_snap,
                        proposal=legacy_prop | {'holdings': {'600001': {'reason': '修改'}}},
                        ruling=legacy_ruling, candidate_codes=legacy_snap.candidate_closes, close_day='2026-12-01')
        # Save a new post-M2 split-sell on the same mixed scope.
        new_split = freeze('legacy-mix', '2026-12-02', base_holding, [mk_change(legacy_legs)])
        assert new_split['ruling']['origin'] == 'ai'
        mix_rows = {r['close_day']: r['origin'] for r in overview.capital_scores(conn, 'legacy-mix')['rows']}
        assert mix_rows == {'2026-12-01': 'host', '2026-12-02': 'ai'}

        # 8. Corrupted frozen origin is rejected cleanly rather than falling back.
        for bad in ('invalid', None):
            with pytest.raises(ValueError, match='归因无效'):
                ledger.recommendation_origin({'origin': bad, 'legs': [], 'reductions': {}})
        conn.execute("DROP TRIGGER capital_recommendations_no_update")
        conn.execute("UPDATE capital_recommendations SET ruling=json_set(ruling, '$.origin', NULL) WHERE id=?",
                     (new_split['id'],))
        with pytest.raises(ValueError, match='归因无效'):
            overview.capital_scores(conn, 'legacy-mix')


def test_candidate_evidence_freezing_and_invariant_validation(account):
    conn, creator, snapshot = account
    keep = dict(decision='keep', holdings={'600981': dict(reason='等待')}, changes=[], keep_reason='等待订单')
    keep_ruling = ruling(snapshot, keep)

    # Extra far-away closes in candidate_closes are allowed while candidate_evidence covers only visible subset.
    ready_item = ledger.CandidateEvidence(
        code='000982', name='丙公司', ready=True, thresholds=[11.0, 11.5],
        stance_actions=['等价格', '等价格'], confirmation='已独立二检', trial='executable', blocker_code=None,
    )
    extra_close_snap = replace(
        snapshot,
        candidate_closes={'000982': Decimal('10.25'), '600999': Decimal('50.00')},
        ready_codes=('000982',),
        candidate_evidence=(ready_item,),
    )
    saved = ledger.save(conn, request_id='cand-ev-valid', created_by=creator, snapshot=extra_close_snap,
                        proposal=keep, ruling=keep_ruling, candidate_codes=extra_close_snap.candidate_closes,
                        close_day='2026-11-27')
    assert saved['snapshot']['candidate_evidence'] == [ready_item.model_dump()]

    # Explicit empty tuple serializes [] (distinct from None which omits the key).
    empty_snap = replace(snapshot, ready_codes=(), candidate_evidence=())
    saved_empty = ledger.save(conn, request_id='cand-ev-empty', created_by=creator, snapshot=empty_snap,
                              proposal=keep, ruling=keep_ruling, candidate_codes=empty_snap.candidate_closes,
                              close_day='2026-11-28')
    assert saved_empty['snapshot']['candidate_evidence'] == []

    # Invalid structured candidate evidence payloads rejected on validate / save.
    with pytest.raises(ValueError, match='ready_codes'):
        ledger.save(conn, request_id='cand-ev-mismatch', created_by=creator,
                    snapshot=replace(snapshot, ready_codes=('000982',), candidate_evidence=()),
                    proposal=keep, ruling=keep_ruling, candidate_codes=snapshot.candidate_closes,
                    close_day='2026-11-29')
    base_frozen = dict(
        holdings=saved['snapshot']['holdings'],
        candidate_closes={'000982': '10.25'},
        ready_codes=['000982'],
        ruling_legs=[],
    )
    valid_raw = ready_item.model_dump()
    for invalid_raw in (
        None,
        {},
        [valid_raw | {'code': 'bad'}],
        [valid_raw, valid_raw],  # duplicate code
        [valid_raw | {'code': '600981'}],  # already held
        [valid_raw | {'thresholds': [11.0], 'stance_actions': ['等价格']}],  # 已独立二检 requires 2 cards
        [valid_raw | {'ready': False, 'trial': 'not_ready', 'confirmation': '缺独立二检', 'thresholds': [11.0], 'stance_actions': ['等价格']}],
        [valid_raw | {'ready': False, 'trial': 'not_ready', 'confirmation': '单卡待二检'}],  # 单卡待二检 requires 1 card
        [valid_raw | {'thresholds': [11.0, 11.5, 12.0], 'stance_actions': ['等价格', '等价格', '等价格']}],
        [valid_raw | {'thresholds': [11.0]}],  # stance_actions length mismatch
        [valid_raw | {'trial': 'blocked', 'blocker_code': None}],
        [valid_raw | {'thresholds': [9.0, 11.5]}],  # close > threshold for ready=True
        [valid_raw | {'stance_actions': ['回避', '等价格']}],  # unsupported stance for ready=True
        [valid_raw | {'confirmation': '缺独立二检'}],
        [valid_raw | {'trial': 'not_ready'}],
    ):
        with pytest.raises(ValueError):
            ledger.validate_candidate_evidence(invalid_raw, **base_frozen)

    # Executable opening buy leg contradicting policy_halted / framework_unconfirmed fails validation.
    halted = valid_raw | {'trial': 'policy_halted', 'blocker_code': 'drawdown_halt'}
    buy_leg = [dict(index=0, side='buy', code='000982', requested_shares=100, executed_shares=100, status='executable')]
    with pytest.raises(ValueError, match='矛盾'):
        ledger.validate_candidate_evidence([halted], **(base_frozen | {'ruling_legs': buy_leg}))


def test_postings_since_interval_isolates_future_voids_and_previous_change_ledger_status(bound_snapshot, web, owner_request, tmp_path, monkeypatch):
    conn, creator, snapshot, token, sha = bound_snapshot
    assistant = api_keys.authenticate(conn, token)
    prop = rotation()
    prop['holdings']['000980'] = dict(reason='订单仍按期交付')

    # Legacy snapshots without posted_batch_id fall back to timestamp intervals strictly after ledger opening.
    snap1 = replace(snapshot, account_scope='real-legacy', posted_batch_id=None, as_of=datetime.fromisoformat('2026-11-27T15:00:00+08:00'))
    snap2 = replace(snapshot, account_scope='real-legacy', posted_batch_id=None, as_of=datetime.fromisoformat('2026-11-28T15:00:00+08:00'))
    rec1_legacy = save_for_close(conn, creator, snap1, '2026-11-27', prop)
    rec2_legacy = save_for_close(conn, creator, snap2, '2026-11-28', prop)
    monkeypatch.setattr(db, 'now', lambda: '2026-11-28T15:00:00+08:00')
    same_sec_batch = account_ledger.submit(conn, assistant, 'book', dict(
        expected_version=0, evidence_hashes=[sha],
        events=[dict(kind='buy', occurred_at='2026-11-28T14:55:00+08:00', code='600981', shares=100, price=10),
                dict(kind='sell', occurred_at='2026-11-28T14:56:00+08:00', code='600981', shares=100, price=10)],
        snapshot=dict(positions={'600981': 400, '000980': 100}, cash=5000,
                      market_values={'600981': 8000, '000980': 1000}, total_assets=14000)), tmp_path)
    assert same_sec_batch['status'] == 'posted'
    assert overview.capital_recommendation(conn, 'real-legacy', rec2_legacy['id'])['recommendation']['versus_previous']['ledger_status'] == 'unknown'
    assert ledger.postings_since(conn, 'book', rec1_legacy['snapshot'], until_snapshot=rec2_legacy['snapshot']) == (False, 0)

    monkeypatch.setattr(db, 'now', lambda: '2026-11-29T10:00:00+08:00')
    mid_batch = account_ledger.submit(conn, assistant, 'book', dict(
        expected_version=same_sec_batch['version'], evidence_hashes=[sha],
        events=[dict(kind='buy', occurred_at='2026-11-29T09:50:00+08:00', code='600981', shares=100, price=10),
                dict(kind='sell', occurred_at='2026-11-29T09:51:00+08:00', code='600981', shares=100, price=10)],
        snapshot=dict(positions={'600981': 400, '000980': 100}, cash=5000,
                      market_values={'600981': 8000, '000980': 1000}, total_assets=14000)), tmp_path)
    assert mid_batch['status'] == 'posted'
    snap3 = replace(snapshot, account_scope='real-legacy', posted_batch_id=None, as_of=datetime.fromisoformat('2026-11-29T15:00:00+08:00'))
    rec3_legacy = save_for_close(conn, creator, snap3, '2026-11-29', prop)
    legacy_event_id, = conn.execute('SELECT id FROM account_journal WHERE batch_id=? ORDER BY id LIMIT 1',
                                    (mid_batch['receipt_id'],)).fetchone()
    monkeypatch.setattr(db, 'now', lambda: '2026-11-29T15:00:00+08:00')
    legacy_void = account_ledger.submit(conn, assistant, 'book', dict(
        expected_version=mid_batch['version'], evidence_hashes=[sha],
        void_event_ids=[legacy_event_id],
        snapshot=dict(positions={'600981': 300, '000980': 100}, cash=6000,
                      market_values={'600981': 6000, '000980': 1000}, total_assets=13000)), tmp_path)
    assert legacy_void['status'] == 'posted'
    assert ledger.postings_since(conn, 'book', rec2_legacy['snapshot'], until_snapshot=rec3_legacy['snapshot']) == (True, 2)
    assert ledger.postings_since(conn, 'book', rec2_legacy['snapshot']) == (True, 1)

    # Bounded posted_batch_id intervals isolate future voids from historical recommendations.
    monkeypatch.setattr(db, 'now', lambda: '2026-11-30T00:01:00+08:00')
    snap_wm1 = replace(snapshot, posted_batch_id=legacy_void['receipt_id'],
                       holdings=snapshot.holdings | {'600981': ledger.PricedHolding(300, 300, Decimal('18'), 'A', Decimal('20'))},
                       cash=Decimal('6000'), total_assets=Decimal('13000'))
    save_for_close(conn, creator, snap_wm1, '2026-11-25', prop)
    rec2 = save_for_close(conn, creator, replace(snap_wm1, as_of=datetime.fromisoformat('2026-11-26T15:00:00+08:00')),
                          '2026-11-26', prop)
    hist_before = overview.capital_recommendation(conn, snap_wm1.account_scope, rec2['id'])['recommendation']
    assert hist_before['versus_previous']['ledger_status'] == 'no_postings'
    assert '期间账本无新入账或冲销，上次尚未入账执行' in web.home(owner_request('/')).body.decode()

    trade_batch = account_ledger.submit(conn, assistant, 'book', dict(
        expected_version=legacy_void['version'], evidence_hashes=[sha],
        events=[dict(kind='buy', occurred_at='2026-11-27T10:00:00+08:00', code='600981', shares=100, price=10),
                dict(kind='sell', occurred_at='2026-11-27T11:00:00+08:00', code='600981', shares=100, price=10)],
        snapshot=dict(positions={'600981': 300, '000980': 100}, cash=6000,
                      market_values={'600981': 6000, '000980': 1000}, total_assets=13000)), tmp_path)
    assert trade_batch['status'] == 'posted'
    snap_wm2 = replace(snap_wm1, posted_batch_id=trade_batch['receipt_id'],
                       as_of=datetime.fromisoformat('2026-11-27T15:00:00+08:00'))
    rec3 = save_for_close(conn, creator, snap_wm2, '2026-11-27', prop)
    rec3_view = overview.capital_recommendation(conn, snap_wm1.account_scope, rec3['id'])['recommendation']
    assert rec3_view['versus_previous']['ledger_status'] == 'postings_recorded'
    latest_html = web.home(owner_request('/')).body.decode()
    assert '持仓与现金相同，但期间账本有新入账或冲销' in latest_html
    assert '上次未执行' not in latest_html and '尚未入账执行' not in latest_html

    event_id, = conn.execute('SELECT id FROM account_journal WHERE batch_id=? ORDER BY id LIMIT 1',
                             (trade_batch['receipt_id'],)).fetchone()
    void_batch = account_ledger.submit(conn, assistant, 'book', dict(
        expected_version=trade_batch['version'], evidence_hashes=[sha],
        void_event_ids=[event_id],
        snapshot=dict(positions={'600981': 200, '000980': 100}, cash=7000,
                      market_values={'600981': 4000, '000980': 1000}, total_assets=12000)), tmp_path)
    assert void_batch['status'] == 'posted'

    hist_after_void = overview.capital_recommendation(conn, snap_wm1.account_scope, rec2['id'])['recommendation']
    assert hist_after_void['versus_previous']['ledger_status'] == 'no_postings'
    assert ledger.postings_since(conn, 'book', rec2['snapshot'], until_snapshot=rec3['snapshot']) == (True, 2)
    assert ledger.postings_since(conn, 'book', rec2['snapshot']) == (True, 1)


def test_executable_legs_framework_fallback_across_rejected_buy():
    record = dict(
        snapshot=dict(holdings={'600981': dict(framework='A通用')}),
        proposal=dict(changes=[
            dict(valid_until='2026-12-01', legs=[dict(side='buy', code='000982', shares=50000, framework='A通用')]),
            dict(valid_until='2026-12-03', legs=[dict(side='buy', code='000982', shares=100, framework=None)]),
        ]),
        ruling=dict(legs=[
            dict(index=0, side='buy', code='000982', executed_shares=0, cash_delta=0),
            dict(index=1, side='buy', code='000982', executed_shares=100, cash_delta=-1025),
        ]),
    )
    legs = ledger.executable_legs(record)
    assert len(legs) == 1
    assert (legs[0].index, legs[0].change, legs[0].framework, legs[0].valid_until) == (1, 1, 'A通用', '2026-12-03')


def test_previous_change_detects_net_zero_roundtrip_and_takes_valid_until_from_executable_legs(account):
    conn, creator, snapshot = account
    # Proposal change 0: sell + buy 100 of 600981 (net_trades == {}), valid_until=2026-12-03.
    # Proposal change 1: rejected buy 50000 of 000982, valid_until=2026-12-30 (must NOT pollute prior valid_until).
    prop = dict(
        decision='change',
        holdings={'600981': dict(reason='T+0 验证')},
        changes=[
            dict(legs=[dict(side='sell', code='600981', shares=100), dict(side='buy', code='600981', shares=100)],
                 funding_source='600981', destination='600981', reason_vs_keep='先卖后买',
                 invalidating_evidence='跌破支撑', valid_until='2026-12-03'),
            dict(legs=[dict(side='buy', code='000982', shares=50000, framework='A通用')],
                 funding_source='现金', destination='000982', reason_vs_keep='超额试探',
                 invalidating_evidence='基本面转弱', valid_until='2026-12-30'),
        ],
    )
    ruled = dict(
        legs=[
            dict(index=0, side='sell', code='600981', requested_shares=100, executed_shares=100, status='executable',
                 reason_code=None, detail='', cash_delta=1995.0, cash_after=11995.0, total_assets_after=19995.0,
                 position_stop_risk_pct=3.0, total_stop_risk_pct=3.0),
            dict(index=1, side='buy', code='600981', requested_shares=100, executed_shares=100, status='executable',
                 reason_code=None, detail='', cash_delta=-2005.0, cash_after=9990.0, total_assets_after=19990.0,
                 position_stop_risk_pct=4.0, total_stop_risk_pct=4.0),
            dict(index=2, side='buy', code='000982', requested_shares=50000, executed_shares=0, status='rejected',
                 reason_code='insufficient_cash', detail='资金不足', cash_delta=0.0, cash_after=9990.0,
                 total_assets_after=19990.0, position_stop_risk_pct=0.0, total_stop_risk_pct=4.0),
        ],
        reductions={}, cash_after=9990.0, total_assets_after=19990.0, total_stop_risk_pct=4.0,
    )
    ledger.save(
        conn, request_id=ledger.task_key(snapshot.account_scope, '2026-11-27'), created_by=creator,
        snapshot=snapshot, proposal=prop, ruling=ruled,
        candidate_codes=snapshot.candidate_closes, close_day='2026-11-27',
    )
    found = ledger.previous_recommendation(conn, snapshot.account_scope, snapshot, before_close_day='2026-11-30')
    assert found is not None and len(found['legs']) == 2
    prev = ledger.previous_change(conn, snapshot.account_scope, snapshot, before_close_day='2026-11-30')
    assert prev is not None and 'record' not in prev and 'legs' not in prev
    assert prev['net_shares'] == {}
    assert prev['valid_until'] == '2026-12-03'


def test_proposal_alternative_limit_and_decision_scope(account):
    _, _, snapshot = account
    alt = dict(legs=[dict(side='sell', code='600981', shares=100)], verdict='留现预期偏低')
    keep = dict(decision='keep', holdings={'600981': dict(reason='等待订单')}, changes=[], keep_reason='等待')
    ledger.validate_proposal(keep | dict(alternatives=[alt] * ledger.MAX_ALTERNATIVES), snapshot, snapshot.candidate_closes)
    with pytest.raises(ValidationError, match='alternatives'):
        ledger.validate_proposal(keep | dict(alternatives=[alt] * (ledger.MAX_ALTERNATIVES + 1)),
                                 snapshot, snapshot.candidate_closes)
    # The optional keep-only explanation was not a reason to reject a valid rotation.
    ledger.validate_proposal(rotation() | dict(keep_reason='等' * (ledger.KEEP_REASON_CHARS + 1)),
                             snapshot, snapshot.candidate_closes)


def test_historical_recommendation_exceeding_current_limits_is_read_only(account, tmp_path):
    from a_share_research import integrity

    conn, creator, snapshot = account
    alt = dict(legs=[dict(side='sell', code='600981', shares=100)], verdict='留现预期偏低')
    # Historical records stored under earlier rules (e.g. 593-char keep_reason) remain readable and pass integrity.
    historical_proposal = dict(
        decision='keep',
        holdings={'600981': dict(reason='历史记录', proposed_action='keep', action='keep')},
        changes=[],
        keep_reason='史' * 593,
        alternatives=[alt] * (ledger.MAX_ALTERNATIVES + 1),
    )
    frozen_snap = ledger.SNAPSHOT.dump_python(snapshot, mode='json', exclude={
        'posted_batch_id', 'candidate_evidence', 'review_items', 'citable_evidence', 'previous_decision'})
    alt_ruled = capital_material.rule(snapshot, PARAMETERS, [Leg('sell', '600981', 100)], cards={})
    historical_ruling = dict(
        legs=[], reductions={}, cash_after=float(snapshot.cash),
        total_assets_after=float(snapshot.total_assets), total_stop_risk_pct=1.5,
        alternatives=[dict(legs=alt_ruled['legs'], comparison=alt_ruled['comparison'])] * (ledger.MAX_ALTERNATIVES + 1),
    )
    row = conn.execute(
        """INSERT INTO capital_recommendations
           (request_id, close_day, created_at, created_by, snapshot, proposal, ruling)
           VALUES ('historical-rec-5', '2026-11-26', ?, ?, ?, ?, ?) RETURNING id""",
        (db.now(), creator, gate.canonical(frozen_snap),
         gate.canonical(historical_proposal), gate.canonical(historical_ruling)),
    ).fetchone()
    conn.commit()
    loaded = ledger.get(conn, row['id'])
    assert loaded is not None and len(loaded['proposal']['keep_reason']) == 593
    assert len(loaded['proposal']['alternatives']) == ledger.MAX_ALTERNATIVES + 1
    projected = overview.capital_recommendation(conn, snapshot.account_scope)
    assert projected['recommendation']['keep_reason'] == '史' * 593
    db_file = conn.execute('PRAGMA database_list').fetchone()[2]
    problems, _ = integrity.check(Path(db_file), tmp_path / 'pdf')
    assert not [p for p in problems if '资金建议' in p]
