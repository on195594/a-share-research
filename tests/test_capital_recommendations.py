"""Pre-trade records for an inline fictional account."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
import sqlite3

import pytest
from bs4 import BeautifulSoup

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
            candidate_closes={'000982': Decimal('10.25')},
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
        holdings={'600981': dict(shares=400, sellable_shares=300, stop_loss_20='18', framework='A', suspended=False,
                                 adds_paused=False, close='20')},
        candidate_closes={'000982': '10.25'}, pool_high_water='13150', pool_drawdown='150',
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


def test_new_positions_keep_the_material_framework(account):
    _, _, snapshot = account
    # A new position takes the framework its material opening priced; aliases of it are accepted.
    with pytest.raises(ValueError, match=r'legs\[1\]\.framework 须为 C资源'):
        ledger.validate_proposal(rotation(), snapshot, snapshot.candidate_closes, frameworks={'000982': 'C资源'})
    swapped = rotation()
    swapped['changes'][0]['legs'][1]['framework'] = 'C'
    ledger.validate_proposal(swapped, snapshot, snapshot.candidate_closes, frameworks={'000982': 'C资源'})
    # One order per security: the worst-price ruling could not tell two prices for the same code apart.
    swapped['changes'].append(rotation()['changes'][0])
    with pytest.raises(ledger.ProposalError, match=r"请合并 \['000982', '600981'\]"):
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


def test_home_and_mcp_show_adjudicated_change_and_late_posting(bound_snapshot, web, owner_request, mcp_http, tmp_path, monkeypatch):
    conn, creator, snapshot, token, sha = bound_snapshot
    proposal = rotation()
    proposal['holdings']['000980'] = dict(reason='订单仍按期交付')
    change, = proposal['changes']
    change['valid_until'] = '2026-11-29'
    sell, buy = change['legs']
    change['legs'] = [buy | dict(shares=10000), sell | dict(shares=101)]
    proposal['changes'].append(change | dict(legs=[sell | dict(code='000980')], valid_until='2026-11-30'))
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
    assert {h['code'] for h in rec['holdings']} == {'600981', '000980'}

    response = web.home(owner_request('/'))
    assert response.context['view']['recommendation'] == rec
    panel = BeautifulSoup(response.body, 'html.parser').find('section', attrs={'aria-labelledby': 'decision-title'})
    text = panel.get_text(' ', strip=True)
    assert '这份建议已不适用' in text and '甲公司' not in text and '丙公司' not in text
    assert '快照后已入账 1 笔成交，本建议未计入，下次资金决定按最新账本计算' in text
    assert panel.find('form', action='/capital/decision') is None
    # An inapplicable ruling is read in full on its own page, one link away.
    original = panel.find('a', href=f"/capital/{saved['id']}")['href']
    detail = web.capital_detail(owner_request(original), saved['id'])
    text = BeautifulSoup(detail.body, 'html.parser').find('main').get_text(' ', strip=True)
    assert '买入 丙公司 10000 股（已拒绝）' in text
    assert '卖出 甲公司 100 股' in text and '已调整，原申请 101 股' in text
    assert adjusted['detail'] in text and rejected['detail'] in text and text.count('已过有效期') == 1
    assert all(change[field] in text for field in ('funding_source', 'destination', 'reason_vs_keep', 'invalidating_evidence'))
    assert '订单仍按期交付' in text
    assert json.loads(web.home(owner_request('/', accept='application/json')).body)['recommendation'] == rec

    client, _ = mcp_http
    foreign = save_for_close(conn, creator, replace(snapshot, account_scope=snapshot.account_scope + ':secondary'),
                             '2026-11-27', proposal)
    assert tool_data(client, token, 'capital_recommendation', {'compact': False})['data'] == read
    assert tool_data(client, token, 'capital_recommendation', {'recommendation_id': saved['id'], 'compact': False})['data'] == read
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
    (('2026-11-29', '2026-11-30'), 'expired'),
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
    # The purchase may rest on the sale, so once either expires neither is shown as something to do.
    assert [t['datetime'] for t in panel.select('.decision-calls time')] == (list(deadlines) if status == 'current' else [])
    for fold in panel.find_all('details'):
        fold.decompose()
    visible = panel.get_text(' ', strip=True)
    assert ('降低持仓风险' in visible, '候选股价格合适' in visible, '这份建议已不适用' in visible) == (
        status == 'current', status == 'current', status == 'expired')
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
    assert '这份建议已不适用' in panel.get_text() and '丙公司' not in panel.get_text()
    assert panel.find('a', href=f"/capital/{saved['id']}")
    rec = page.context['view']['recommendation']
    assert rec['applicability']['status'] == ('policy_unavailable' if scenario == 'unavailable' else 'policy_changed')
    assert '政策' in rec['applicability']['reason']
    assert json.loads(web.home(owner_request('/', accept='application/json')).body)['recommendation'] == rec
    assert tool_data(mcp_http[0], token, 'capital_recommendation', {'compact': False})['data']['recommendation'] == rec
    assert ledger.get(conn, saved['id']) == saved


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
    data = tool_data(mcp_http[0], token, 'capital_recommendation', {'compact': False})['data']['recommendation']
    assert data['simulation'] == result | {'error': None}
    assert '建议增值' not in web.home(owner_request('/')).body.decode()

    # A replay lost its fill but kept its published terms. Never promote the repeat.
    first = conn.execute("SELECT id FROM capital_recommendations WHERE close_day='2026-05-27'").fetchone()[0]
    conflicts = dict.fromkeys(checkpoints, '按当前账本未在原日到期')
    conn.execute("UPDATE capital_simulations SET state=json_set(state,'$.result.first_fill',NULL,"
                 "'$.result.checkpoint_conflicts',json(?)) WHERE recommendation_id=?", (json.dumps(conflicts), first))
    scores = tool_data(mcp_http[0], token, 'capital_scores', {'compact': False})['data']
    host, repeat, source = scores['rows']
    assert not repeat['counted'] and source['counted'] and host['counted']
    assert '3m' not in scores['totals']['ai'] and '6m' in scores['totals']['host']
    sim = tool_data(mcp_http[0], token, 'capital_recommendation', {'recommendation_id': first, 'compact': False})['data']['recommendation']['simulation']
    assert sim['checkpoints'] == checkpoints
    assert sim['checkpoint_conflicts'] == source['simulation']['checkpoint_conflicts'] == conflicts
    page = web.capital_detail(owner_request(f'/capital/{first}'), first).body.decode()
    assert sim['checkpoint_conflicts']['3m'] in page and '未计入统计' in page and '+5.20' in page

    # Default compact=true trims heavy blobs while keeping totals, execution match, checkpoint differences and conflicts.
    compact_scores = tool_data(mcp_http[0], token, 'capital_scores')['data']
    assert 'selection' not in compact_scores
    assert set(compact_scores) == (set(scores) - {'selection'}) | {'omitted_rows'}
    assert compact_scores['omitted_rows'] == 0
    assert compact_scores['totals'] == scores['totals']
    assert all('legs' not in row and 'fills' not in row and 'selection' not in row for row in compact_scores['rows'])
    compact_source = next(row for row in compact_scores['rows'] if row['id'] == first)
    assert compact_source['simulation']['checkpoint_conflicts'] == conflicts
    assert 'legs' not in compact_source['simulation'] and 'trades' not in compact_source['simulation']
    assert compact_source['simulation']['checkpoints']['6m'] == {'date': '2026-11-30', 'difference': '20.30'}
    # Single-row filter returns just the requested recommendation and rejects missing IDs with 404.
    single = tool_data(mcp_http[0], token, 'capital_scores', {'recommendation_id': first, 'compact': False})['data']
    assert [row['id'] for row in single['rows']] == [first] and 'legs' in single['rows'][0]
    from support.mcp import tool_error
    assert tool_error(mcp_http[0], token, 'capital_scores', {'recommendation_id': 99999})['code'] == 'not_found'
    # Compact capital_recommendation keeps action fields and omits heavy reference blobs.
    compact_rec = tool_data(mcp_http[0], token, 'capital_recommendation', {'recommendation_id': first})['data']['recommendation']
    assert {'id', 'applicability', 'changes', 'cash_after', 'total_stop_risk_pct', 'worst_case', 'policy_notice', 'trade_notice'} <= set(compact_rec)
    assert {'alternatives', 'comparison', 'simulation', 'holdings', 'unknowns', 'versus_previous'}.isdisjoint(compact_rec)
    # Output schemas match both compact and full payloads.
    from pydantic import TypeAdapter
    from a_share_research.tools import registry as tools_registry
    scores_adapter = TypeAdapter(tools_registry.TOOLS['capital_scores'].result)
    rec_adapter = TypeAdapter(tools_registry.TOOLS['capital_recommendation'].result)
    for payload in (compact_scores, scores, single):
        scores_adapter.validate_python({'ok': True, 'data': payload})
    for payload in (
        tool_data(mcp_http[0], token, 'capital_recommendation', {'recommendation_id': first})['data'],
        tool_data(mcp_http[0], token, 'capital_recommendation', {'recommendation_id': first, 'compact': False})['data'],
    ):
        rec_adapter.validate_python({'ok': True, 'data': payload})


def test_double_card_era_candidate_evidence_is_still_checked_when_read():
    ready_item = ledger.CandidateEvidence(
        code='000982', name='丙公司', ready=True, thresholds=[11.0, 11.5],
        stance_actions=['等价格', '等价格'], confirmation='已独立二检', trial='executable', blocker_code=None,
    )
    # Closes beyond the visible subset are allowed, and an explicit empty list differs from a missing one.
    base_frozen = dict(holdings={'600981': {}}, candidate_closes={'000982': '10.25', '600999': '50'},
                       ready_codes=['000982'], ruling_legs=[])
    assert ledger.validate_candidate_evidence([ready_item.model_dump()], **base_frozen) == [ready_item]
    assert ledger.validate_candidate_evidence([], **(base_frozen | dict(ready_codes=[]))) == []
    with pytest.raises(ValueError, match='ready_codes'):
        ledger.validate_candidate_evidence([], **base_frozen)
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
    assert '期间账本无新入账或冲销，上次尚未入账执行' in web.capital_detail(
        owner_request(f"/capital/{rec2['id']}"), rec2['id']).body.decode()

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
    latest_html = web.capital_detail(owner_request(f"/capital/{rec3['id']}"), rec3['id']).body.decode()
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
        'posted_batch_id', 'review_items'})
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


def test_compact_capital_scores_caps_rows_at_20_and_keeps_full_totals(bound_snapshot):
    from datetime import date, timedelta
    from pydantic import TypeAdapter
    from a_share_research.tools import registry as tools_registry

    conn, creator, snapshot, _token, _ = bound_snapshot
    base_day = date(2026, 11, 1)
    ids = []
    for i in range(22):
        day = (base_day + timedelta(days=i)).isoformat()
        shares = 100 * (i + 1)
        holdings = snapshot.holdings | {'600981': ledger.PricedHolding(shares, shares, Decimal('17'), 'A', Decimal('20'))}
        frozen = replace(snapshot, holdings=holdings, as_of=datetime.fromisoformat(f'{day}T15:00:00+08:00'))
        proposal = dict(decision='change', keep_reason=None,
                        holdings={'600981': dict(reason='减仓'), '000980': dict(reason='观察')},
                        changes=[dict(legs=[dict(side='sell', code='600981', shares=100)], funding_source='持仓',
                                      destination='现金', reason_vs_keep='示例', invalidating_evidence='无',
                                      valid_until='2026-12-31')])
        saved = save_for_close(conn, creator, frozen, day, proposal)
        ids.append(saved['id'])
        mark = dict(date=day, adopt_assets=str(14000 + i + 1), hold_assets='14000', difference=str(i + 1))
        leg = dict(index=0, code='600981', shares=100, side='sell', valid_until='2026-12-31',
                   status='filled', reason=None, date=day, price='20.00', cash_delta='1993.98')
        sim = dict(finished=True, first_fill=day, mark=mark, checkpoints={}, legs=[leg], trades=[])
        conn.execute('INSERT INTO capital_simulations(recommendation_id,state) VALUES(?,?)',
                     (saved['id'], gate.canonical(dict(result=sim))))
    full = overview.capital_scores(conn, snapshot.account_scope, compact=False)
    compact = overview.capital_scores(conn, snapshot.account_scope, compact=True)
    assert len(full['rows']) == 22
    assert len(compact['rows']) == 20
    assert [row['id'] for row in compact['rows']] == list(reversed(ids[-20:]))
    assert compact['omitted_rows'] == 2
    assert compact['totals'] == full['totals']
    # Rows 0..1 (omitted from compact rows) stay within risk budget ('ai': 1 + 2 = 3);
    # rows 2..21 cross the risk budget and are attributed to 'host' (sum 3..22 = 250).
    assert compact['totals']['ai']['latest'] == Decimal('3')
    assert compact['totals']['host']['latest'] == Decimal('250')
    assert compact['execution_counts'] == full['execution_counts']
    assert 'selection' not in compact and 'omitted_rows' not in full
    oldest = overview.capital_scores(conn, snapshot.account_scope, compact=True, recommendation_id=ids[0])
    assert [row['id'] for row in oldest['rows']] == [ids[0]] and oldest['omitted_rows'] == 0
    adapter = TypeAdapter(tools_registry.TOOLS['capital_scores'].result)
    for payload in (full, compact, oldest):
        adapter.validate_python({'ok': True, 'data': payload})
