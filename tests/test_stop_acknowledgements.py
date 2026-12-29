"""Append-only first-tier stop acknowledgements for display and alert delivery only."""
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
import secrets
import sqlite3
import time

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from a_share_research import (
    api_keys, db, market, oauth_store, overview, stop_acknowledgements as acks,
)
from a_share_research.account import evidence, ledger, position_store
from a_share_research.account.reconciliation import Opening
from a_share_research.core.market_data import MarketDataResult
from a_share_research.login_token import SESSION_COOKIE
from a_share_research.policy import account_view, models, monitor_engine, registry, service as policy_service
from a_share_research.policy.domain import PriceQuote
from a_share_research.tools import Context, ToolError, advisor_text, closing as closing_tool
from a_share_research.tools.registry import invoke
from support.policy import initialize_open_baselines, scoped_parameters


def _setup_holding(tmp_path, monkeypatch, *, buy_price='12.00', quote_price='10.00'):
    """Build a bound account holding 600990 (cost 12.00, PE framework stop1=10.20, stop2=9.60)."""
    now_dt = datetime.fromisoformat('2026-12-29T15:00:00+08:00')
    monkeypatch.setattr(db, 'now', lambda: now_dt.isoformat())
    monkeypatch.setattr(market, 'session_halts', lambda day: set())
    monkeypatch.setattr(policy_service, '_history', lambda code: monitor_engine.DividendHistory(
        rows=[], status='ok', source='tushare.dividend', fetched_at=now_dt))
    path = tmp_path / 'app.db'
    conn = db.migrate_database(path)
    owner = api_keys.authenticate(conn, api_keys.create(conn, 'owner', role='owner'))
    assistant = api_keys.authenticate(conn, api_keys.create(conn, 'assistant'))
    ev_dir = tmp_path / 'account-evidence'
    sha = evidence.store(ev_dir, b'opening')
    ledger.initialize(conn, assistant, 'book', Opening(positions={}, cash=20000),
                      datetime.fromisoformat('2026-11-20T09:30:00+08:00'), ev_dir, sha, tolerance=Decimal(0))
    position_store.initialize(conn, assistant, 'book', [], ev_dir, [sha])
    conn.execute("UPDATE account_books SET is_bound=1 WHERE account_id='book'")
    manifest = registry.register(conn, scoped_parameters(max_position_risk_pct=6, max_portfolio_risk_pct=18))
    active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='pol', reason='test')
    ledger.submit(conn, assistant, 'book', dict(
        expected_version=0,
        evidence_hashes=[sha],
        events=[dict(kind='buy', code='600990', shares=100, price=buy_price, fees='5',
                     occurred_at='2026-11-20T10:00:00+08:00')],
        snapshot=dict(positions={'600990': 100}, cash=Decimal('20000') - Decimal(buy_price) * 100 - Decimal('5'),
                      market_values={'600990': Decimal(buy_price) * 100},
                      total_assets=Decimal('20000') - Decimal('5')),
    ), ev_dir)
    initialize_open_baselines(conn, assistant, 'book', sha)
    # Use a deterministic quote provider.
    price = Decimal(quote_price)
    quote = PriceQuote(price=price, quote_date='2026-12-29', quote_time='15:00:00', source='fixture', suspended=False)
    industries = MarketDataResult({'600990': '电气设备'}, 'ok', 'tushare.stock_basic', now_dt.isoformat())
    monkeypatch.setattr(market, 'fetch_monitor_price_quotes',
                        lambda codes, industry_cache, quote_day=None, **options: ({c: quote for c in codes}, industries))
    saved = policy_service.evaluate_monitor(conn, assistant, path, 'mon-1', active['id'])
    ctx = Context(conn, path, assistant)
    return ctx, owner, active, saved, now_dt


def _set_price_and_reeval(ctx, active, monkeypatch, price: str, req_id: str, now_dt: datetime):
    quote = PriceQuote(price=Decimal(price), quote_date=now_dt.date().isoformat(),
                       quote_time=now_dt.strftime('%H:%M:%S'), source='fixture', suspended=False)
    industries = MarketDataResult({'600990': '电气设备'}, 'ok', 'tushare.stock_basic', now_dt.isoformat())
    monkeypatch.setattr(market, 'fetch_monitor_price_quotes',
                        lambda codes, industry_cache, quote_day=None, **options: ({c: quote for c in codes}, industries))
    monkeypatch.setattr(db, 'now', lambda: now_dt.isoformat())
    return policy_service.evaluate_monitor(ctx.connection, ctx.principal, ctx.database, req_id, active['id'])


def test_stop_acknowledgements_append_only_and_v50_migration(tmp_path, monkeypatch):
    ctx, _owner, _active, saved, _now_dt = _setup_holding(tmp_path, monkeypatch, quote_price='10.00')
    conn = ctx.connection
    record = invoke(ctx, 'account_stop_acknowledge', {
        'code': '600990', 'reason': '等待中报', 'review_on': '2027-01-05', 'recheck_price': '9.80',
    })['data']
    with pytest.raises(sqlite3.IntegrityError, match='append-only'):
        conn.execute("UPDATE stop_acknowledgements SET reason='改' WHERE id=?", (record['id'],))
    with pytest.raises(sqlite3.IntegrityError, match='append-only'):
        conn.execute('DELETE FROM stop_acknowledgements WHERE id=?', (record['id'],))
    conn.close()

    # Simulate v50 -> v52 migration.
    with closing(sqlite3.connect(ctx.database)) as raw:
        raw.execute('DROP TABLE stop_acknowledgements')
        raw.execute('DROP TABLE capital_responses')
        raw.execute('PRAGMA user_version = 50')
        raw.commit()
    with closing(db.migrate_database(ctx.database)) as migrated:
        assert migrated.execute('PRAGMA user_version').fetchone()[0] == db.SCHEMA_VERSION
        assert db.check_ready(migrated) == db.SCHEMA_VERSION


def test_is_active_single_rule_covers_every_expiry_condition():
    today = date(2026, 12, 29)
    base = dict(id=1, account_id='book', cycle_id='c1', code='600990', status='acknowledged',
                stop_price='10.20', reason='等待验证', review_on='2027-01-05', recheck_price='9.80',
                created_at='2026-12-29T15:10:00+08:00')
    kw = dict(cycle_id='c1', stop_price=Decimal('10.20'), current_price=Decimal('10.00'), today=today, has_stop_2=False)
    assert acks.evaluate_record(base, **kw) == (True, None)
    assert acks.evaluate_record(base | {'status': 'withdrawn'}, **kw)[0] is False
    assert acks.evaluate_record(base, **(kw | {'cycle_id': 'c2'}))[0] is False
    assert acks.evaluate_record(base, **(kw | {'stop_price': Decimal('10.50')}))[0] is False
    assert acks.evaluate_record(base, **(kw | {'today': date(2027, 1, 5)}))[0] is False
    assert acks.evaluate_record(base, **(kw | {'current_price': Decimal('9.80')}))[0] is False
    assert acks.evaluate_record(base, **(kw | {'current_price': Decimal('9.79')}))[0] is False
    missing_active, missing_reason = acks.evaluate_record(base, **(kw | {'current_price': None}))
    assert missing_active is False and missing_reason == '缺少现价，无法核验重检价，恢复报警'
    assert acks.evaluate_record(base, **(kw | {'has_stop_2': True}))[0] is False
    # Without recheck_price, a missing quote price does not expire it.
    assert acks.evaluate_record(base | {'recheck_price': None}, **(kw | {'current_price': None})) == (True, None)


def test_acknowledge_withdraw_idempotency_and_all_rejections(tmp_path, monkeypatch):
    ctx, _owner, active, saved, now_dt = _setup_holding(tmp_path, monkeypatch, quote_price='10.00')
    conn = ctx.connection
    wm_before = account_view.account_watermarks(conn)

    # First check preconditions rejected:
    for payload, expected_status in [
        ({'code': '600990', 'reason': '   ', 'review_on': '2027-01-05'}, 422),
        ({'code': '600990', 'reason': '太早', 'review_on': '2026-12-29'}, 422),
        ({'code': '600990', 'reason': '太晚', 'review_on': '2027-01-29'}, 422),
        ({'code': '600990', 'reason': '重检价过高', 'review_on': '2027-01-05', 'recheck_price': '10.00'}, 422),
        ({'code': '600990', 'reason': '重检价更高', 'review_on': '2027-01-05', 'recheck_price': '10.50'}, 422),
    ]:
        with pytest.raises(ToolError) as exc:
            invoke(ctx, 'account_stop_acknowledge', payload)
        assert exc.value.status == expected_status

    # Revoked principal rejected.
    revoked = api_keys.authenticate(conn, api_keys.create(conn, 'revoked', role='assistant'))
    api_keys.revoke(conn, revoked.key_id)
    with pytest.raises(ToolError) as exc:
        invoke(Context(conn, ctx.database, revoked), 'account_stop_acknowledge', {
            'code': '600990', 'reason': '越权', 'review_on': '2027-01-05',
        })
    assert exc.value.status == 403

    # Valid acknowledge + exact repeat is idempotent.
    first = invoke(ctx, 'account_stop_acknowledge', {
        'code': '600990', 'reason': '等中报', 'review_on': '2027-01-05', 'recheck_price': '9.80',
    })['data']
    assert first['status'] == 'acknowledged' and first['review_on'] == '2027-01-05'
    repeat = invoke(ctx, 'account_stop_acknowledge', {
        'code': '600990', 'reason': '等中报', 'review_on': '2027-01-05', 'recheck_price': '9.80',
    })['data']
    assert repeat == first
    assert conn.execute('SELECT count(*) FROM stop_acknowledgements').fetchone()[0] == 1

    # Does NOT touch ledger watermarks or invalidate current monitor!
    assert account_view.account_watermarks(conn) == wm_before
    assert account_view.current_monitor(conn)['id'] == saved['id']

    # Withdraw + idempotent repeat withdraw.
    withdrawn = invoke(ctx, 'account_stop_acknowledge', {
        'action': 'withdraw', 'code': '600990', 'reason': '情况变化',
    })['data']
    assert withdrawn['status'] == 'withdrawn' and withdrawn['review_on'] is None and withdrawn['recheck_price'] is None
    repeat_w = invoke(ctx, 'account_stop_acknowledge', {'action': 'withdraw', 'code': '600990'})['data']
    assert repeat_w == withdrawn
    assert account_view.account_watermarks(conn) == wm_before

    # Reject when price_stop_2 is triggered.
    _set_price_and_reeval(ctx, active, monkeypatch, '9.50', 'mon-stop2', now_dt + timedelta(minutes=1))
    with pytest.raises(ToolError) as exc:
        invoke(ctx, 'account_stop_acknowledge', {'code': '600990', 'reason': '第二档', 'review_on': '2027-01-05'})
    assert exc.value.status == 409

    # Reject when price is above stop1 (no price_stop_1).
    _set_price_and_reeval(ctx, active, monkeypatch, '11.50', 'mon-safe', now_dt + timedelta(minutes=2))
    with pytest.raises(ToolError) as exc:
        invoke(ctx, 'account_stop_acknowledge', {'code': '600990', 'reason': '未触发', 'review_on': '2027-01-05'})
    assert exc.value.status == 409


def test_cross_entry_home_weekly_closing_and_intraday_alert_share_one_rule(tmp_path, monkeypatch):
    ctx, _owner, _active, saved, now_dt = _setup_holding(tmp_path, monkeypatch, quote_price='10.00')
    conn = ctx.connection

    # Before acknowledge: urgent contains price_stop_1 on home, weekly, and closing reminder.
    home_before = overview.home_overview(conn)
    assert any('第一档止损' in item['text'] for item in home_before['attention']['urgent'])
    weekly_before = advisor_text.weekly_monitor_text(saved['result'])
    assert '优先核对' in weekly_before and '第一档止损' in weekly_before

    # Acknowledge.
    ack = invoke(ctx, 'account_stop_acknowledge', {
        'code': '600990', 'reason': '等待中报验证', 'review_on': '2027-01-05', 'recheck_price': '9.80',
    })['data']

    # Home & portfolio_overview move it from urgent to watch with reason and review_on.
    home_after = overview.home_overview(conn)
    assert not any('第一档止损' in item['text'] for item in home_after['attention']['urgent'])
    assert any('等待中报验证' in item['text'] and '2027-01-05' in item['text']
               for item in home_after['attention']['watch'])
    port_after = overview.portfolio_overview(conn)
    assert not any('第一档止损' in item['text'] for item in port_after['attention']['urgent'])
    assert any('等待中报验证' in item['text'] for item in port_after['attention']['watch'])

    # Weekly moves it from 优先核对 to 观察.
    active_acks = acks.active_for_snapshot(conn, 'book', models.MonitorSnapshot.model_validate(saved['result']))
    weekly_after = advisor_text.weekly_monitor_text(saved['result'], active_acks=active_acks)
    assert '优先核对' not in weekly_after
    assert '观察 ·' in weekly_after and '等待中报验证' in weekly_after and '2027-01-05' in weekly_after

    # Closing reminder text puts it under 观察中.
    watching = [(code, acks.format_watch_line(rec)) for code, rec in active_acks.items()]
    closing_msg = advisor_text.reminder_text(dict(status='ready', reminders=[], stale_reason=None), {}, None, watching=watching)
    assert '观察中：' in closing_msg and '等待中报验证' in closing_msg and '2027-01-05' in closing_msg

    # Intraday stop_alert suppresses stop1 line and drops stop1 from state.
    captured_input = dict(saved['input'])
    captured_input['now'] = '2026-12-29T10:30:00+08:00'
    evaluated = dict(
        status='alerts',
        alerts=[dict(code='600990', level='stop1')],
        text='🚨 止损预警 600990(600990) 现价10.00，跌破第一档，止损线10.200\n按 a-share 的生效政策复核止损与 L3；预警不等于自动卖出。\n',
        state=dict(date='2026-12-29', levels={'600990': 'stop1'}, last={'600990': 'stop1'}),
    )
    filtered_text, filtered_state = acks.filter_stop_alert(conn, 'book', captured_input, evaluated)
    assert filtered_text == ''
    assert '600990' not in filtered_state['levels'] and '600990' not in filtered_state['last']

    # Second-tier stop2 is NEVER suppressed.
    captured_stop2 = dict(captured_input)
    captured_stop2['quotes'] = {'600990': dict(price='9.50', quote_date='2026-12-29', quote_time='10:30:00',
                                               source='fixture', suspended=False)}
    evaluated_stop2 = dict(
        status='alerts',
        alerts=[dict(code='600990', level='stop2')],
        text='🚨 止损预警 600990(600990) 现价9.50，跌破第二档，止损线9.600\n按 a-share 的生效政策复核止损与 L3；预警不等于自动卖出。\n',
        state=dict(date='2026-12-29', levels={'600990': 'stop2'}, last={'600990': 'stop2'}),
    )
    text2, state2 = acks.filter_stop_alert(conn, 'book', captured_stop2, evaluated_stop2)
    assert '第二档' in text2 and state2['levels']['600990'] == 'stop2'

    # Closing auto-research still sees price_stop_1 unchanged!
    monkeypatch.setattr(closing_tool.research_queries, 'recent_blind_run_days', lambda _c: {})
    queued = []
    monkeypatch.setattr(closing_tool.research_queries, 'enqueue_blind_run',
                        lambda _c, _rid, code, **kw: queued.append(code) or 1)
    closing_tool._review_holdings(conn, '2026-12-29', ['2026-12-29'])
    assert queued == ['600990']
    assert ack['id'] > 0


def test_company_page_form_only_on_stop_1_and_supports_ack_and_withdraw(tmp_path, web_module, monkeypatch):
    web = web_module
    ctx, _owner, active, _saved, now_dt = _setup_holding(tmp_path, monkeypatch, quote_price='10.00')
    conn = ctx.connection
    api_keys.enable_web_proxy(conn)
    session = secrets.token_urlsafe(32)
    oauth_store.save_session(conn, oauth_store.token_hash(session), time.time() + 3600)
    app = web.create_app(ctx.database, settings_override=web.settings)
    with TestClient(app, base_url=web.settings.base_url) as client:
        client.cookies.set(SESSION_COOKIE, session)
        csrf = web.csrf_token(oauth_store.token_hash(session))
        headers = {'Origin': web.settings.base_url}

        # When stop1 is triggered, the acknowledge form is shown.
        page = client.get('/stock/600990')
        assert page.status_code == 200
        soup = BeautifulSoup(page.text, 'html.parser')
        assert soup.find('form', action='/stock/600990/stop-acknowledgement') is not None

        # Bad CSRF rejected.
        assert client.post('/stock/600990/stop-acknowledgement', headers=headers,
                           data={'action': 'acknowledge', 'reason': 'x', 'review_on': '2027-01-05', 'csrf': 'bad'}).status_code == 403

        # Valid acknowledge.
        resp = client.post('/stock/600990/stop-acknowledgement', headers=headers, follow_redirects=False,
                           data={'action': 'acknowledge', 'reason': '等中报', 'review_on': '2027-01-05',
                                 'recheck_price': '9.80', 'csrf': csrf})
        assert resp.status_code == 303 and resp.headers['location'] == '/stock/600990#stop-ack'

        # After acknowledge, page shows active state + withdraw form in <details>.
        after = BeautifulSoup(client.get('/stock/600990').text, 'html.parser')
        assert '观察中' in after.get_text(' ', strip=True) and '等中报' in after.get_text(' ', strip=True)
        details = after.find('section', id='stop-ack').find('details')
        assert details is not None and details.find('input', attrs={'name': 'action', 'value': 'withdraw'}) is not None

        # Withdraw via form.
        resp_w = client.post('/stock/600990/stop-acknowledgement', headers=headers, follow_redirects=False,
                             data={'action': 'withdraw', 'reason': '恢复', 'csrf': csrf})
        assert resp_w.status_code == 303

        # When price recovers above stop1, NO acknowledge form is rendered.
        _set_price_and_reeval(ctx, active, monkeypatch, '11.50', 'mon-safe-web', now_dt + timedelta(minutes=5))
        safe_soup = BeautifulSoup(client.get('/stock/600990').text, 'html.parser')
        assert safe_soup.find('input', attrs={'name': 'action', 'value': 'acknowledge'}) is None


def test_intraday_sequence(tmp_path, monkeypatch):
    ctx, _o, active, _s, now = _setup_holding(tmp_path, monkeypatch, quote_price='10.00')
    conn = ctx.connection
    def slot(hhmm, price, day='2026-12-30'):
        at = datetime.fromisoformat(f'{day}T{hhmm}:05+08:00')
        monkeypatch.setattr(db, 'now', lambda: at.isoformat())
        q = PriceQuote(price=Decimal(price), quote_date=day, quote_time=f'{hhmm}:00', source='sina', suspended=False)
        ind = MarketDataResult({'600990': '电气设备'}, 'ok', 'tushare.stock_basic', at.isoformat())
        def quotes(codes, industry_cache=None, quote_day=None, **o): return {c: q for c in codes}, ind
        monkeypatch.setattr(market, 'fetch_monitor_price_quotes', quotes)
        for name in ('fetch_current_price_quotes',):
            if hasattr(market, name): monkeypatch.setattr(market, name, lambda codes, *a, **o: {c: q for c in codes})
        r = invoke(ctx, 'schedule_run', dict(job='stop_alert', slot=f'{day}T{hhmm}'))['data']
        assert r['status'] == 'ready', (r['error'], r['error_code'])
        invoke(ctx, 'schedule_ack', dict(run_id=r['run_id']))
        n, = conn.execute('SELECT count(*) FROM policy_evaluations').fetchone()
        print(hhmm, price, repr(r['text'][:60]), json.dumps(r['state']), 'evals', n)
        return r['text']
    out = [slot('09:30', '10.00'), slot('09:45', '10.00')]
    monkeypatch.setattr(db, 'now', lambda: '2026-12-30T09:50:00+08:00')
    # The monitor of the day before still applies to this ledger.
    invoke(ctx, 'account_stop_acknowledge', {'code': '600990', 'reason': '等中报', 'review_on': '2027-01-05', 'recheck_price': '9.80'})
    out += [slot('10:00', '10.00'), slot('10:15', '10.00'), slot('10:30', '10.00')]
    hit = slot('10:45', '9.75')
    again = slot('11:00', '9.75')
    second = slot('11:15', '9.50')
    print(bool(out[0]), out[1:] , bool(hit), bool(again), bool(second))
    assert out[0] and not any(out[1:])
    assert hit, 'recheck price hit but silent'
    assert not again and second


def test_acknowledged_all_day_saves_no_evaluations_and_conflict_stays(tmp_path, monkeypatch):
    ctx, _o, active, _s, now = _setup_holding(tmp_path, monkeypatch, quote_price='10.00')
    conn = ctx.connection
    invoke(ctx, 'account_stop_acknowledge', {'code': '600990', 'reason': '等中报', 'review_on': '2027-01-05'})
    before, = conn.execute('SELECT count(*) FROM policy_evaluations').fetchone()
    for hhmm in ('09:30', '09:45', '10:00', '10:15'):
        at = datetime.fromisoformat(f'2026-12-30T{hhmm}:05+08:00')
        monkeypatch.setattr(db, 'now', lambda at=at: at.isoformat())
        q = PriceQuote(price=Decimal('10.00'), quote_date='2026-12-30', quote_time=f'{hhmm}:00', source='sina', suspended=False)
        monkeypatch.setattr(market, 'fetch_current_price_quotes', lambda codes, *a, q=q, **o: {c: q for c in codes})
        r = invoke(ctx, 'schedule_run', dict(job='stop_alert', slot=f'2026-12-30T{hhmm}'))['data']
        assert r['status'] == 'ready' and r['text'] == ''
        invoke(ctx, 'schedule_ack', dict(run_id=r['run_id']))
    after, = conn.execute('SELECT count(*) FROM policy_evaluations').fetchone()
    assert after == before, (before, after)


def test_withdraw_realerts_once_and_partial_suppression_saves_evaluation(tmp_path, monkeypatch):
    ctx, _o, active, _s, _now = _setup_holding(tmp_path, monkeypatch, quote_price='10.00')
    conn = ctx.connection

    def slot(hhmm, prices, day='2026-12-30'):
        at = datetime.fromisoformat(f'{day}T{hhmm}:05+08:00')
        monkeypatch.setattr(db, 'now', lambda at=at: at.isoformat())
        quotes = {
            c: PriceQuote(price=Decimal(p), quote_date=day, quote_time=f'{hhmm}:00', source='sina', suspended=False)
            for c, p in prices.items()
        }
        monkeypatch.setattr(market, 'fetch_current_price_quotes', lambda codes, *a, quotes=quotes, **o: {c: quotes[c] for c in codes})
        r = invoke(ctx, 'schedule_run', dict(job='stop_alert', slot=f'{day}T{hhmm}'))['data']
        assert r['status'] == 'ready', (r['error'], r['error_code'])
        invoke(ctx, 'schedule_ack', dict(run_id=r['run_id']))
        return r['text']

    assert slot('09:30', {'600990': '10.00'})
    monkeypatch.setattr(db, 'now', lambda: '2026-12-30T09:40:00+08:00')
    invoke(ctx, 'account_stop_acknowledge', {'code': '600990', 'reason': '等公告', 'review_on': '2027-01-05'})
    assert slot('09:45', {'600990': '10.00'}) == ''
    monkeypatch.setattr(db, 'now', lambda: '2026-12-30T09:50:00+08:00')
    invoke(ctx, 'account_stop_acknowledge', {'action': 'withdraw', 'code': '600990', 'reason': '撤销'})
    assert slot('10:00', {'600990': '10.00'})
    assert slot('10:15', {'600990': '10.00'}) == ''
    assert slot('10:30', {'600990': '9.50'})

    # Withdraw only targets an open cycle; closing the cycle makes withdraw return 404.
    proj = json.loads(conn.execute("SELECT cost_projection FROM account_books WHERE account_id='book'").fetchone()[0])
    for cycle in proj['cycles']:
        if cycle['code'] == '600990':
            cycle['exit_date'] = '2026-12-30'
    conn.execute("UPDATE account_books SET cost_projection=? WHERE account_id='book'", (json.dumps(proj),))
    with pytest.raises(ToolError) as exc:
        invoke(ctx, 'account_stop_acknowledge', {'action': 'withdraw', 'code': '600990'})
    assert exc.value.status == 404


def test_unsuppressed_other_holding_still_saves_stop_alert_evaluation(tmp_path, monkeypatch):
    ctx, _o, active, _s, now_dt = _setup_holding(tmp_path, monkeypatch, quote_price='10.00')
    conn = ctx.connection
    ev_dir = tmp_path / 'account-evidence'
    sha = conn.execute('SELECT opening_evidence FROM account_books WHERE account_id="book"').fetchone()[0]
    ledger.submit(conn, ctx.principal, 'book', dict(
        expected_version=1,
        evidence_hashes=[sha],
        events=[dict(kind='buy', code='600991', shares=100, price='12.00', fees='5',
                     occurred_at='2026-11-21T10:00:00+08:00')],
        snapshot=dict(positions={'600990': 100, '600991': 100},
                      cash=Decimal('20000') - Decimal('2410'),
                      market_values={'600990': Decimal('1200'), '600991': Decimal('1200')},
                      total_assets=Decimal('19990')),
    ), ev_dir)
    initialize_open_baselines(conn, ctx.principal, 'book', sha)
    _set_price_and_reeval(ctx, active, monkeypatch, '10.00', 'mon-two-holdings', now_dt + timedelta(minutes=1))
    invoke(ctx, 'account_stop_acknowledge', {'code': '600990', 'reason': '等中报', 'review_on': '2027-01-05'})
    before, = conn.execute('SELECT count(*) FROM policy_evaluations').fetchone()
    at = datetime.fromisoformat('2026-12-30T10:00:05+08:00')
    monkeypatch.setattr(db, 'now', lambda: at.isoformat())
    q = PriceQuote(price=Decimal('10.00'), quote_date='2026-12-30', quote_time='10:00:00', source='sina', suspended=False)
    monkeypatch.setattr(market, 'fetch_current_price_quotes', lambda codes, *a, **o: {c: q for c in codes})
    r = invoke(ctx, 'schedule_run', dict(job='stop_alert', slot='2026-12-30T10:00'))['data']
    assert r['status'] == 'ready' and '600991' in r['text'] and '600990' not in r['text']
    after, = conn.execute('SELECT count(*) FROM policy_evaluations').fetchone()
    assert after == before + 1


def test_acknowledged_stop1_keeps_add_conflict_visible_on_home(tmp_path, web_module, monkeypatch):
    from a_share_research import capital_recommendations as cap_rec

    web = web_module
    ctx, _owner, active, _saved, now_dt = _setup_holding(tmp_path, monkeypatch, quote_price='10.00')
    conn = ctx.connection
    scope = overview.bound_scope(conn)
    item = cap_rec.ReviewItem('R1', '600990', 'price_stop_1', '跌破第一档止损', ('600990', 'price_stop_1'))
    snapshot = cap_rec.Snapshot(
        as_of=now_dt, account_scope=scope, cash=Decimal('10000'),
        total_assets=Decimal('11000'), pool_high_water=Decimal('12000'), pool_drawdown=Decimal('0'),
        holdings={'600990': cap_rec.PricedHolding(100, 100, Decimal('12'), 'A', Decimal('10'))},
        candidate_closes={}, identity=active['identity'], activation_id=active['id'],
        evidence_refs={'report_ids': [], 'monitor_evaluation_ids': []}, review_items=(item,),
    )
    leg = dict(side='buy', code='600990')
    proposal = dict(
        decision='change', holdings={'600990': dict(reason='仍看好')}, review_responses={'R1': '继续加仓'},
        changes=[dict(legs=[leg | {'shares': 100}], funding_source='现金', destination='补仓',
                      reason_vs_keep='低估', invalidating_evidence='跌破', valid_until='2027-01-05')],
    )
    ruling = dict(legs=[leg | dict(index=0, requested_shares=100, executed_shares=100, status='executable')],
                  cash_after=9000, total_stop_risk_pct=1)
    cap_rec.save(conn, request_id='conflict-rec', created_by=ctx.principal.key_id, snapshot=snapshot,
                 candidate_codes=(), close_day='2026-12-29', ruling=ruling, proposal=proposal)
    invoke(ctx, 'account_stop_acknowledge', {'code': '600990', 'reason': '等中报', 'review_on': '2027-01-05'})

    api_keys.enable_web_proxy(conn)
    session = secrets.token_urlsafe(32)
    oauth_store.save_session(conn, oauth_store.token_hash(session), time.time() + 3600)
    app = web.create_app(ctx.database, settings_override=web.settings)
    with TestClient(app, base_url=web.settings.base_url) as client:
        client.cookies.set(SESSION_COOKIE, session)
        view = overview.home_overview(conn)
        conflicts = [r for r in view.get('remaining_review_items', ()) if r['code'] == '600990' and r['reason_code'] == 'price_stop_1']
        assert len(conflicts) == 1 and conflicts[0]['conflict'] == '已破止损，裁决仍为加仓'
        page = client.get('/').text
        assert '已破止损，裁决仍为加仓' in page
        assert any('等中报' in w['text'] for w in view['attention']['watch'])

    # Without a conflict (keep decision), acknowledged stop1 stays only in watch.
    cap_rec.save(conn, request_id='keep-rec', created_by=ctx.principal.key_id, snapshot=snapshot,
                 candidate_codes=(), close_day='2026-12-29',
                 ruling=dict(legs=[], cash_after=10000, total_stop_risk_pct=1),
                 proposal=dict(decision='keep', keep_reason='观望', changes=[],
                               holdings={'600990': dict(reason='观望')}, review_responses={'R1': '观察'}))
    clean_view = overview.home_overview(conn)
    assert not clean_view.get('remaining_review_items')
    assert not any('第一档止损' in u['text'] for u in clean_view['attention']['urgent'])
    assert any('等中报' in w['text'] for w in clean_view['attention']['watch'])
