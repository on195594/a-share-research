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
from test_capital_decide import CLOSE, KEEP, SAMPLES, account, buy, scripted  # noqa: F401
from test_closing import DAY, nightly


SENTINEL = 'SENTINEL_OWNER_RESPONSE_XYZ987'


def _seed_change(conn, principal, *, close_day='2026-11-27', valid_until='2026-12-04',
                 scope='fixture-pool', decision='change', request_id=None, code='600981'):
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
    return conn.execute(
        'INSERT INTO capital_recommendations(request_id, close_day, created_at, created_by, snapshot, proposal, ruling) '
        'VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id',
        (rid, close_day, f'{close_day}T21:00:00+08:00', principal.key_id,
         gate.canonical(snapshot), gate.canonical(proposal), gate.canonical(ruling)),
    ).fetchone()[0]


def test_capital_responses_append_only_triggers_and_v50_migration(tmp_path):
    path = tmp_path / 'app.db'
    with closing(db.migrate_database(path)) as conn:
        owner = api_keys.authenticate(conn, api_keys.create(conn, 'owner', role='owner'))
        rec_id = _seed_change(conn, owner)
        saved = recs.record_response(conn, 'fixture-pool', rec_id, 'waiting', '等挂单价', created_by=owner.key_id)
        with pytest.raises(sqlite3.IntegrityError, match='append-only'):
            conn.execute("UPDATE capital_responses SET response='followed' WHERE id=?", (saved['id'],))
        with pytest.raises(sqlite3.IntegrityError, match='append-only'):
            conn.execute('DELETE FROM capital_responses WHERE id=?', (saved['id'],))
        # Simulate upgrading a v50 database by dropping v51+ artifacts and setting user_version=50.
        conn.execute('DROP TABLE stop_acknowledgements')
        conn.execute('DROP TABLE capital_responses')
        conn.execute('PRAGMA user_version = 50')
    with closing(db.migrate_database(path)) as conn:
        assert conn.execute('PRAGMA user_version').fetchone()[0] == db.SCHEMA_VERSION
        assert db.check_ready(conn) == db.SCHEMA_VERSION
        assert 'capital_responses' in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_respond_rules_idempotency_rejections_and_expired_allowed(account, monkeypatch):  # noqa: F811
    ctx, *_ = account
    conn = ctx.connection
    scope = overview.bound_scope(conn)
    monkeypatch.setattr(db, 'now', lambda: '2026-12-29T20:00:00+08:00')
    code = '600981'
    # Expired change recommendation IS allowed for backfill.
    expired_rec = _seed_change(conn, ctx.principal, close_day='2026-12-01', valid_until='2026-12-02',
                               scope=scope, code=code)
    first = invoke(ctx, 'capital_decision_respond', {
        'recommendation_id': expired_rec, 'response': 'waiting', 'note': '  等更好价格  ',
    })['data']
    assert first['response'] == 'waiting' and first['label'] == '等价格' and first['note'] == '等更好价格'
    # Exact duplicate returns the same record without appending a row.
    repeat = invoke(ctx, 'capital_decision_respond', {
        'recommendation_id': expired_rec, 'response': 'waiting', 'note': '等更好价格',
    })['data']
    assert repeat == first
    assert conn.execute('SELECT count(*) FROM capital_responses WHERE recommendation_id=?', (expired_rec,)).fetchone()[0] == 1
    # Updating appends a new row; latest wins and history is preserved.
    second = invoke(ctx, 'capital_decision_respond', {
        'recommendation_id': expired_rec, 'response': 'disagreed', 'note': None,
    })['data']
    assert second['id'] > first['id'] and second['response'] == 'disagreed' and second['note'] is None
    assert [r['id'] for r in recs.response_history(conn, expired_rec)] == [second['id'], first['id']]
    assert invoke(ctx, 'capital_recommendation', {'recommendation_id': expired_rec})['data']['recommendation']['owner_response'] == second

    # Reject keep decision.
    keep_rec = _seed_change(conn, ctx.principal, close_day='2026-12-03', scope=scope, decision='keep', code=code)
    with pytest.raises(ToolError) as exc:
        invoke(ctx, 'capital_decision_respond', {'recommendation_id': keep_rec, 'response': 'followed'})
    assert exc.value.status == 409

    # Reject foreign scope and nonexistent id.
    foreign = _seed_change(conn, ctx.principal, close_day='2026-12-04', scope=scope + ':other', code=code)
    for bad_id in (foreign, 99999):
        with pytest.raises(ToolError) as exc:
            invoke(ctx, 'capital_decision_respond', {'recommendation_id': bad_id, 'response': 'missed'})
        assert exc.value.status == 404

    # Reject superseded same-day recommendation.
    old_same_day = _seed_change(conn, ctx.principal, close_day='2026-12-05', scope=scope, code=code)
    new_same_day = _seed_change(conn, ctx.principal, close_day='2026-12-05', scope=scope, code=code)
    with pytest.raises(ToolError) as exc:
        invoke(ctx, 'capital_decision_respond', {'recommendation_id': old_same_day, 'response': 'followed'})
    assert exc.value.status == 409
    assert invoke(ctx, 'capital_decision_respond', {'recommendation_id': new_same_day, 'response': 'followed'})['data']['response'] == 'followed'

    # Reject corrected recommendation.
    orig = _seed_change(conn, ctx.principal, close_day='2026-12-06', scope=scope, code=code)
    corr = _seed_change(conn, ctx.principal, close_day='2026-12-06', scope=scope, code=code)
    recs.record_correction(conn, corr, orig, '修正理由', created_by=ctx.principal.key_id)
    with pytest.raises(ToolError) as exc:
        invoke(ctx, 'capital_decision_respond', {'recommendation_id': orig, 'response': 'missed'})
    assert exc.value.status == 409

    # Reject invalid choice and overly long note.
    with pytest.raises(ToolError) as exc:
        invoke(ctx, 'capital_decision_respond', {'recommendation_id': new_same_day, 'response': 'unknown'})
    assert exc.value.status == 422
    with pytest.raises(ToolError) as exc:
        invoke(ctx, 'capital_decision_respond', {'recommendation_id': new_same_day, 'response': 'waiting', 'note': 'x' * 301})
    assert exc.value.status == 422

    # Reject revoked / unauthorized principal.
    revoked = api_keys.authenticate(conn, api_keys.create(conn, 'revoked', role='assistant'))
    api_keys.revoke(conn, revoked.key_id)
    with pytest.raises(ToolError) as exc:
        invoke(Context(conn, ctx.database, revoked), 'capital_decision_respond',
               {'recommendation_id': new_same_day, 'response': 'followed'})
    assert exc.value.status == 403


def test_ledger_reminder_mentions_reply_only_when_unresponded(account, monkeypatch):  # noqa: F811
    ctx, *_ = account
    conn = ctx.connection
    scope = overview.bound_scope(conn)
    monkeypatch.setattr(closing_tool, '_closes', lambda _conn: ['2026-12-28', '2026-12-29'])
    monkeypatch.setattr(closing_tool, '_trade_days', lambda _conn, _acct: [])
    code = '600981'
    rec_id = _seed_change(conn, ctx.principal, close_day='2026-12-28', valid_until='2026-12-30',
                          scope=scope, code=code)
    without = closing_tool.ledger_reminder(conn, '2026-12-29')
    assert '账本里没有今天的成交' in without and '回复原因' in without
    invoke(ctx, 'capital_decision_respond', {'recommendation_id': rec_id, 'response': 'waiting'})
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
        'recommendation_id': rec_id, 'response': 'disagreed', 'note': SENTINEL,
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
                          scope=scope, code=code)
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

        # Home shows a link to /capital/{id}#response and NO form.
        home_resp = client.get('/')
        assert home_resp.status_code == 200, home_resp.text[:300]
        home_html = BeautifulSoup(home_resp.text, 'html.parser')
        decision = home_html.find('section', attrs={'aria-labelledby': 'decision-title'})
        assert decision is not None, home_resp.text[:300]
        assert decision.find('form') is None
        assert decision.find('a', href=f'/capital/{rec_id}#response') is not None

        # Detail page renders the response form.
        detail = client.get(f'/capital/{rec_id}')
        assert detail.status_code == 200
        soup = BeautifulSoup(detail.text, 'html.parser')
        assert soup.find('form', action=f'/capital/{rec_id}/response') is not None

        # Bad CSRF rejected.
        bad_csrf = client.post(f'/capital/{rec_id}/response', data={'response': 'waiting', 'csrf': 'bad'},
                               headers={'Origin': web.settings.base_url})
        assert bad_csrf.status_code == 403

        # Valid submission redirects and persists.
        posted = client.post(f'/capital/{rec_id}/response',
                             data={'response': 'waiting', 'note': '等回踩', 'csrf': csrf},
                             headers={'Origin': web.settings.base_url},
                             follow_redirects=False)
        assert posted.status_code == 303 and posted.headers['location'] == f'/capital/{rec_id}#response'

        # Home now displays the recorded result (still no form).
        home_after = BeautifulSoup(client.get('/').text, 'html.parser').find(
            'section', attrs={'aria-labelledby': 'decision-title'})
        assert home_after.find('form') is None
        assert '等价格' in home_after.get_text(' ', strip=True) and '等回踩' in home_after.get_text(' ', strip=True)

        # Detail page shows recorded result.
        detail_after = client.get(f'/capital/{rec_id}').text
        assert '等价格' in detail_after and '等回踩' in detail_after

        # Daily review read model includes owner_response.
        from a_share_research import daily_review
        reviewed = daily_review.read(conn, scope, account_view.bound_account_id(conn), '2026-12-28', [])
        assert reviewed['decision']['owner_response']['response'] == 'waiting'
        assert reviewed['decision']['owner_response']['note'] == '等回踩'
