"""Append-only owner responses to capital change recommendations, isolated from model inputs and scoring."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
import sqlite3

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from starlette.requests import Request

from a_share_research import (
    api_keys, capital_material, capital_recommendations as recs, db, gate, holdings_context, overview,
    portfolio_facts,
)
from a_share_research.policy import account_view, registry
from a_share_research.tools import Context, ToolError, closing as closing_tool
from a_share_research.tools.registry import invoke
from support.mcp import ORIGIN
from support.policy import scoped_parameters
from test_capital_decide import CLOSE, KEEP, SAMPLES, account, buy, scripted, trade  # noqa: F401
from test_closing import DAY, nightly


SENTINEL = 'SENTINEL_OWNER_RESPONSE_XYZ987'


def _seed_change(conn, principal, *, close_day='2026-11-27', valid_until='2026-12-04',
                 scope='fixture-pool', decision='change', request_id=None, code='600981', with_buy=False):
    activation = conn.execute('SELECT id, identity FROM policy_activations ORDER BY id DESC LIMIT 1').fetchone()
    if activation is None:
        manifest = registry.register(conn, scoped_parameters())
        activation = registry.activate(conn, manifest['identity'], expected_id=0,
                                       request_id=f'pol-{scope}', reason='fixture')
    rid = request_id or f'rec-{conn.execute("SELECT count(*) FROM capital_recommendations").fetchone()[0] + 1}'
    snapshot = dict(
        as_of=f'{close_day}T15:00:00+08:00',
        account_scope=scope,
        cash='5000',
        total_assets='13000',
        holdings={code: dict(code=code, shares=300, cost_price='20', close='20', stop_loss_15='17',
                             stop_loss_20='16', framework='PE')},
        candidate_closes={},
        pool_high_water='13000',
        pool_drawdown='0',
        identity=activation['identity'],
        activation_id=activation['id'],
        evidence_refs={},
    )
    if decision == 'keep':
        proposal = dict(decision='keep', keep_reason='维持观察', changes=[],
                        holdings={code: dict(reason='观察', action='keep', proposed_action='keep')})
        ruling = dict(legs=[], cash_after='5000', total_stop_risk_pct='5.0')
    else:
        leg = dict(side='sell', code=code, shares=100)
        proposal = dict(
            decision='change',
            changes=[dict(legs=[leg], funding_source='减仓回收', destination='现金',
                          reason_vs_keep='降风险', invalidating_evidence='基本面超预期',
                          valid_until=valid_until)],
            holdings={code: dict(reason='减仓', action='reduce', proposed_action='reduce')},
        )
        ruling = dict(
            legs=[dict(index=0, side='sell', code=code, requested_shares=100, executed_shares=100,
                       status='executable', cash_delta='2000')],
            cash_after='7000',
            total_stop_risk_pct='3.0',
            origin='ai',
        )
        if with_buy:
            proposal['changes'][0]['legs'].append(dict(side='buy', code='601899', shares=200))
            ruling['legs'].append(dict(index=1, side='buy', code='601899', requested_shares=200,
                                       executed_shares=200, status='executable', cash_delta='-5800'))
            ruling['cash_after'] = '1200'
    return conn.execute(
        'INSERT INTO capital_recommendations(request_id, close_day, created_at, created_by, snapshot, proposal, ruling) '
        'VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id',
        (rid, close_day, f'{close_day}T21:00:00+08:00', principal.key_id,
         gate.canonical(snapshot), gate.canonical(proposal), gate.canonical(ruling)),
    ).fetchone()[0]


def test_capital_responses_append_only_triggers_and_v50_migration(tmp_path, monkeypatch):
    path = tmp_path / 'app.db'
    with monkeypatch.context() as old:
        old.setattr(db, 'POST_BASELINE_MIGRATIONS', db.POST_BASELINE_MIGRATIONS[:50 - db.BASELINE_VERSION])
        old.setattr(db, 'check_ready', lambda conn: 50)
        db.migrate_database(path).close()
    with closing(db.migrate_database(path)) as conn:
        assert db.check_ready(conn) == db.SCHEMA_VERSION
        owner = api_keys.authenticate(conn, api_keys.create(conn, 'owner', role='owner'))
        rec_id = _seed_change(conn, owner)
        saved = recs.record_response(conn, 'fixture-pool', rec_id, 'waiting', '等挂单价', code='600981', created_by=owner.key_id)
        with pytest.raises(sqlite3.IntegrityError, match='append-only'):
            conn.execute("UPDATE capital_responses SET response='missed' WHERE id=?", (saved['id'],))
        with pytest.raises(sqlite3.IntegrityError, match='append-only'):
            conn.execute('DELETE FROM capital_responses WHERE id=?', (saved['id'],))


def test_v54_keeps_original_history_separate_from_each_stock(tmp_path, monkeypatch):
    path = tmp_path / 'app.db'
    with monkeypatch.context() as old:
        old.setattr(db, 'POST_BASELINE_MIGRATIONS', db.POST_BASELINE_MIGRATIONS[:54 - db.BASELINE_VERSION])
        old.setattr(db, 'check_ready', lambda conn: 54)
        with closing(db.migrate_database(path)) as conn:
            owner = api_keys.authenticate(conn, api_keys.create(conn, 'owner', role='owner'))
            rid = _seed_change(conn, owner, with_buy=True)
            conn.execute("INSERT INTO capital_responses VALUES (27, ?, 'waiting', '原始整案', ?, ?)",
                         (rid, owner.key_id, db.now()))
    with closing(db.migrate_database(path)) as conn:
        assert recs.response_history(conn, rid) == {}
        assert conn.execute('SELECT note FROM capital_responses WHERE id=27').fetchone()[0] == '原始整案'
        saved = recs.record_response(conn, 'fixture-pool', rid, 'waiting', '原始整案',
                                     code='601899', created_by=owner.key_id)
        assert saved['id'] > 27 and recs.latest_responses(conn, rid) == {'601899': saved}


def test_respond_rules_idempotency_rejections_and_expired_allowed(account, monkeypatch):  # noqa: F811
    ctx, *_ = account
    conn = ctx.connection
    scope = overview.bound_scope(conn)
    monkeypatch.setattr(db, 'now', lambda: '2026-12-29T20:00:00+08:00')
    code = '600981'
    # Expired change recommendation IS allowed for backfill.
    expired_rec = _seed_change(conn, ctx.principal, close_day='2026-12-01', valid_until='2026-12-02',
                               scope=scope, code=code)
    with pytest.raises(ToolError) as exc:
        invoke(ctx, 'capital_decision_respond', dict(recommendation_id=expired_rec, response='waiting'))
    assert exc.value.status == 422 and recs.response_history(conn, expired_rec) == {}
    first = invoke(ctx, 'capital_decision_respond', {
        'recommendation_id': expired_rec, 'code': code, 'response': 'waiting', 'note': '  等更好价格  ',
    })['data']
    assert first['response'] == 'waiting' and first['label'] == '等价格' and first['note'] == '等更好价格'
    # Exact duplicate returns the same record without appending a row.
    repeat = invoke(ctx, 'capital_decision_respond', {
        'recommendation_id': expired_rec, 'code': code, 'response': 'waiting', 'note': '等更好价格',
    })['data']
    assert repeat == first
    assert conn.execute('SELECT count(*) FROM capital_responses WHERE recommendation_id=?', (expired_rec,)).fetchone()[0] == 1
    # Updating appends a new row; latest wins and history is preserved.
    second = invoke(ctx, 'capital_decision_respond', {
        'recommendation_id': expired_rec, 'code': code, 'response': 'disagreed', 'note': None,
    })['data']
    assert second['id'] > first['id'] and second['response'] == 'disagreed' and second['note'] is None
    assert [r['id'] for r in recs.response_history(conn, expired_rec)[code]] == [second['id'], first['id']]
    assert invoke(ctx, 'capital_recommendation', {'recommendation_id': expired_rec})['data']['recommendation']['owner_responses'][code] == second

    # Reject keep decision.
    keep_rec = _seed_change(conn, ctx.principal, close_day='2026-12-03', scope=scope, decision='keep', code=code)
    with pytest.raises(ToolError) as exc:
        invoke(ctx, 'capital_decision_respond', {'recommendation_id': keep_rec, 'code': code, 'response': 'missed'})
    assert exc.value.status == 409

    # Reject foreign scope and nonexistent id.
    foreign = _seed_change(conn, ctx.principal, close_day='2026-12-04', scope=scope + ':other', code=code)
    for bad_id in (foreign, 99999):
        with pytest.raises(ToolError) as exc:
            invoke(ctx, 'capital_decision_respond', {'recommendation_id': bad_id, 'code': code, 'response': 'missed'})
        assert exc.value.status == 404

    # Reject superseded same-day recommendation.
    old_same_day = _seed_change(conn, ctx.principal, close_day='2026-12-05', scope=scope, code=code)
    new_same_day = _seed_change(conn, ctx.principal, close_day='2026-12-05', scope=scope, code=code)
    with pytest.raises(ToolError) as exc:
        invoke(ctx, 'capital_decision_respond', {'recommendation_id': old_same_day, 'code': code, 'response': 'missed'})
    assert exc.value.status == 409
    assert invoke(ctx, 'capital_decision_respond', {'recommendation_id': new_same_day, 'code': code, 'response': 'missed'})['data']['response'] == 'missed'

    # Reject corrected recommendation.
    orig = _seed_change(conn, ctx.principal, close_day='2026-12-06', scope=scope, code=code)
    corr = _seed_change(conn, ctx.principal, close_day='2026-12-06', scope=scope, code=code)
    recs.record_correction(conn, corr, orig, '修正理由', created_by=ctx.principal.key_id)
    with pytest.raises(ToolError) as exc:
        invoke(ctx, 'capital_decision_respond', {'recommendation_id': orig, 'code': code, 'response': 'missed'})
    assert exc.value.status == 409

    # Reject invalid choice and overly long note.
    with pytest.raises(ToolError) as exc:
        invoke(ctx, 'capital_decision_respond', {'recommendation_id': new_same_day, 'code': code, 'response': 'followed'})
    assert exc.value.status == 422
    with pytest.raises(ToolError) as exc:
        invoke(ctx, 'capital_decision_respond', {'recommendation_id': new_same_day, 'code': code, 'response': 'waiting', 'note': 'x' * 301})
    assert exc.value.status == 422

    # Reject revoked / unauthorized principal.
    revoked = api_keys.authenticate(conn, api_keys.create(conn, 'revoked', role='assistant'))
    api_keys.revoke(conn, revoked.key_id)
    with pytest.raises(ToolError) as exc:
        invoke(Context(conn, ctx.database, revoked), 'capital_decision_respond',
               {'recommendation_id': new_same_day, 'code': code, 'response': 'missed'})
    assert exc.value.status == 403


def test_two_stocks_independent_history_and_partial_fills(account, monkeypatch):  # noqa: F811
    ctx, *_ = account
    conn = ctx.connection
    scope = overview.bound_scope(conn)
    monkeypatch.setattr(db, 'now', lambda: '2026-11-30T16:00:00+08:00')
    rid = _seed_change(conn, ctx.principal, scope=scope, with_buy=True)

    def respond(**fields):
        return invoke(ctx, 'capital_decision_respond', {'recommendation_id': rid, **fields})['data']

    for invalid in [{}, {'code': '000001'}, {'code': '601899', 'response': 'other', 'note': '  '}]:
        with pytest.raises(ToolError) as exc:
            respond(**({'response': 'waiting'} | invalid))
        assert exc.value.status == 422
    assert recs.response_history(conn, rid) == {}
    assert all(i['filled'] is None and not i['pending'] for i in overview.capital_detail(conn, rid)['response_items'])
    trade(ctx, 0, 100, 29, cash=12100)
    a, b = overview.capital_detail(conn, rid)['response_items']
    assert a['pending'] and b['pending'] and a['filled'] == 0 and b['filled'] == 100
    first = respond(code='601899', response='waiting')
    a, b = overview.capital_detail(conn, rid)['response_items']
    assert a['pending'] and not b['pending']
    sell = respond(code='600981', response='disagreed')
    second = respond(code='601899', response='other', note='  只买一半  ')
    assert respond(code='600981', response='disagreed') == sell
    assert recs.response_history(conn, rid) == {'601899': [second, first], '600981': [sell]}
    assert second['note'] == '只买一半'
    for compact in (True, False):
        rec = invoke(ctx, 'capital_recommendation', dict(recommendation_id=rid, compact=compact))['data']['recommendation']
        assert 'owner_response' not in rec
        assert rec['owner_responses'] == {'600981': sell, '601899': second}
    trade(ctx, 1, 100, 29, at='2026-11-30T11:00:00+08:00', held=200, cash=9200)
    b = overview.capital_detail(conn, rid)['response_items'][1]
    assert b['filled'] == b['shares'] == 200 and not b['pending'] and b['history'] == [second, first]
    another = _seed_change(conn, ctx.principal, scope=scope, close_day='2026-11-30', with_buy=True)
    assert recs.response_history(conn, another) == {}


def test_ledger_reminder_mentions_reply_only_when_unresponded(account, monkeypatch):  # noqa: F811
    ctx, *_ = account
    conn = ctx.connection
    scope = overview.bound_scope(conn)
    monkeypatch.setattr(closing_tool, '_closes', lambda _conn: ['2026-12-28', '2026-12-29'])
    monkeypatch.setattr(closing_tool, '_trade_days', lambda _conn, _acct: [])
    code = '600981'
    rec_id = _seed_change(conn, ctx.principal, close_day='2026-12-28', valid_until='2026-12-30',
                          scope=scope, code=code, with_buy=True)
    without = closing_tool.ledger_reminder(conn, '2026-12-29')
    assert '账本里没有今天的成交' in without and '回复原因' in without
    invoke(ctx, 'capital_decision_respond', {'recommendation_id': rec_id, 'code': code, 'response': 'waiting'})
    remaining = closing_tool.ledger_reminder(conn, '2026-12-29')
    assert '601899' in remaining and code not in remaining
    invoke(ctx, 'capital_decision_respond', {'recommendation_id': rec_id, 'code': '601899', 'response': 'missed'})
    with_resp = closing_tool.ledger_reminder(conn, '2026-12-29')
    assert '账本里没有今天的成交' in with_resp and '回复原因' not in with_resp


def test_response_never_enters_model_inputs_or_changes_scores(account, monkeypatch):  # noqa: F811
    ctx, *_ = account
    conn = ctx.connection
    scope = overview.bound_scope(conn)
    source = account_view.verified_current(conn)['source']
    code = '600981'
    rec_id = _seed_change(conn, ctx.principal, close_day='2026-12-28', valid_until='2026-12-30',
                          scope=scope, code=code)
    scores_before = overview.capital_scores(conn, scope)
    rec_before = overview.capital_recommendation(conn, scope, rec_id)['recommendation']

    invoke(ctx, 'capital_decision_respond', {
        'recommendation_id': rec_id, 'code': code, 'response': 'disagreed', 'note': SENTINEL,
    })

    scores_after = overview.capital_scores(conn, scope)
    rec_after = overview.capital_recommendation(conn, scope, rec_id)['recommendation']
    assert scores_after == scores_before
    assert rec_after['applicability'] == rec_before['applicability']
    assert [l.get('filled_shares') for c in rec_after['changes'] for l in c['legs']] == [
        l.get('filled_shares') for c in rec_before['changes'] for l in c['legs']]

    # Check actual runtime outputs: research holdings context, portfolio facts model input,
    # and capital decision material (plus verify source modules never reference capital_responses).
    frozen_pos = holdings_context.freeze(conn, code, frozen_at='2026-12-29T20:00:00+08:00')
    assert SENTINEL not in json.dumps(frozen_pos, ensure_ascii=False, default=str)
    book = portfolio_facts.read_book(conn, source['account_id'])
    facts = portfolio_facts.Facts(
        posted_at=book.posted_at, unposted=book.unposted, captured_at='2026-12-29T20:00:00+08:00',
        session='post_close', lines=[], cash=book.current.cash, assets=book.current.cash,
        cash_pct=Decimal('100'), gain=Decimal('0'), account_income=Decimal('0'), gaps=[],
    )
    assert SENTINEL not in json.dumps(facts.model_input(), ensure_ascii=False, default=str)
    assert SENTINEL not in repr(book)
    from a_share_research import capital_decide, capital_scoring
    _snapshot, _params, material, _cards = capital_material.prepare_session(conn, order_prices=False)
    assert SENTINEL not in json.dumps(material, ensure_ascii=False, default=str)
    material_text = Path(capital_material.__file__).read_text(encoding='utf-8')
    assert 'capital_responses' not in material_text and 'owner_response' not in material_text
    assert 'capital_responses' not in Path(holdings_context.__file__).read_text(encoding='utf-8')
    assert 'capital_responses' not in Path(portfolio_facts.__file__).read_text(encoding='utf-8')
    assert 'capital_responses' not in Path(capital_decide.__file__).read_text(encoding='utf-8')
    assert 'capital_responses' not in Path(capital_scoring.__file__).read_text(encoding='utf-8')


def test_web_capital_response_form_csrf_home_link_and_daily_review(account, web_module, monkeypatch):  # noqa: F811
    web = web_module
    ctx, *_ = account
    conn = ctx.connection
    scope = overview.bound_scope(conn)
    monkeypatch.setattr(db, 'now', lambda: '2026-12-29T20:00:00+08:00')
    code = '600981'
    rec_id = _seed_change(conn, ctx.principal, close_day='2026-12-28', valid_until='2026-12-30',
                          scope=scope, code=code, with_buy=True)
    api_keys.enable_web_proxy(conn)
    from a_share_research import oauth_store
    from a_share_research.login_token import SESSION_COOKIE
    import secrets, time
    session = secrets.token_urlsafe(32)
    oauth_store.save_session(conn, oauth_store.token_hash(session), time.time() + 3600)
    app = web.create_app(ctx.database, settings_override=web.settings)
    with TestClient(app, base_url=web.settings.base_url) as client:
        client.cookies.set(SESSION_COOKIE, session)
        csrf = web.csrf_token(oauth_store.token_hash(session))

        # The home links to each stock, but edits happen only in the detail view.
        home_resp = client.get('/')
        assert home_resp.status_code == 200, home_resp.text[:300]
        home_html = BeautifulSoup(home_resp.text, 'html.parser')
        decision = home_html.find('section', attrs={'aria-labelledby': 'decision-title'})
        assert decision is not None, home_resp.text[:300]
        assert decision.find('form') is None
        assert all(decision.find('a', href=f'/capital/{rec_id}#response-{c}') for c in (code, '601899'))

        # Detail page renders the response form.
        detail = client.get(f'/capital/{rec_id}')
        assert detail.status_code == 200
        soup = BeautifulSoup(detail.text, 'html.parser')
        assert {f.select_one('input[name=code]')['value'] for f in soup.find_all(
            'form', action=f'/capital/{rec_id}/response')} == {code, '601899'}
        invalid = client.post(f'/capital/{rec_id}/response',
                              data={'code': code, 'response': 'other', 'note': ' ', 'csrf': csrf},
                              headers={'Origin': web.settings.base_url})
        assert invalid.status_code == 422
        error = BeautifulSoup(invalid.text, 'html.parser')
        assert error.select_one(f'#response-{code} [role=alert]')
        assert error.select_one(f'#response-{code} input[value=other][checked]')
        assert not error.select_one('#response-601899 [role=alert]')

        missing = client.post(f'/capital/{rec_id}/response', data={'response': 'waiting', 'csrf': csrf},
                              headers={'Origin': web.settings.base_url})
        assert missing.status_code == 422 and recs.response_history(conn, rec_id) == {}

        # Bad CSRF rejected.
        bad_csrf = client.post(f'/capital/{rec_id}/response', data={'code': code, 'response': 'waiting', 'csrf': 'bad'},
                               headers={'Origin': web.settings.base_url})
        assert bad_csrf.status_code == 403

        # Valid submission redirects and persists.
        posted = client.post(f'/capital/{rec_id}/response',
                             data={'code': code, 'response': 'waiting', 'note': '等回踩', 'csrf': csrf},
                             headers={'Origin': web.settings.base_url},
                             follow_redirects=False)
        assert posted.status_code == 303 and posted.headers['location'] == f'/capital/{rec_id}#response-{code}'

        # Home now displays the recorded result (still no form).
        home_after = BeautifulSoup(client.get('/').text, 'html.parser').find(
            'section', attrs={'aria-labelledby': 'decision-title'})
        assert home_after.find('form') is None
        assert '等价格' in home_after.find('a', href=f'/capital/{rec_id}#response-{code}').text
        assert '等回踩' not in home_after.text

        invoke(ctx, 'capital_decision_respond', dict(recommendation_id=rec_id, code='601899',
                                                    response='other', note='资金尚未到账'))
        detail_after = BeautifulSoup(client.get(f'/capital/{rec_id}').text, 'html.parser')
        assert detail_after.select_one(f'#response-{code} textarea').text == '等回踩'
        assert detail_after.select_one('#response-601899 textarea').text == '资金尚未到账'

        from a_share_research import daily_review
        reviewed = daily_review.read(conn, scope, account_view.bound_account_id(conn), '2026-12-28', [])
        assert reviewed['decision']['owner_responses'][code]['note'] == '等回踩'
        assert reviewed['decision']['owner_responses']['601899']['note'] == '资金尚未到账'
