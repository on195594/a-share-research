"""Holding through a first-tier stop is an ordinary cycle alert that only changes where the reminder is listed."""
from datetime import datetime
from decimal import Decimal

import pytest

from a_share_research import api_keys, daily_review, db, market, overview
from a_share_research.account import evidence, ledger, position_store
from a_share_research.account.reconciliation import Opening
from a_share_research.core.market_data import MarketDataResult
from a_share_research.policy import account_view, models, monitor_engine, registry, service as policy_service
from a_share_research.policy.domain import PriceQuote
from a_share_research.tools import Context, advisor_text
from a_share_research.tools.registry import invoke
from support.policy import initialize_open_baselines, scoped_parameters


def _setup_holding(tmp_path, monkeypatch, *, buy_price='12.00', quote_price='10.00'):
    """Build a bound account holding 600990 (cost 12.00, framework stop1=10.20, stop2=9.60)."""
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


def hold_through(ctx, review_due='2027-01-05', **changes):
    cycle, sha = ctx.connection.execute('SELECT cycle_id, opening_evidence FROM account_analysis_history '
                                        'JOIN account_books USING(account_id)').fetchone()
    version = invoke(ctx, 'account_cycle_analysis_current', dict(cycle_id=cycle))['data']['version']
    return invoke(ctx, 'account_cycle_analysis_update', dict(cycle_id=cycle, update=dict(
        expected_version=version, evidence_hashes=[sha], reason='用户确认', changes=[changes or dict(
            kind='alert_open', level='yellow', category='holding_deterioration', reason_code='price_stop_1', reason='等年报验证',
            evidence='用户当日确认', review_due=review_due)])))['data']


def listed(conn):
    """The stop as each entry point lists it: home, the evening message and the weekly text."""
    home = overview.home_overview(conn)['attention']
    saved = account_view.current_monitor(conn)
    day = db.now()[:10]
    evening = daily_review.read(conn, overview.bound_scope(conn), 'book', day, [])['evaluation']['reminders']
    weekly = advisor_text.weekly_monitor_text(saved['result'])
    urgent = [any('止损' in i['text'] for i in home['urgent']), any(r['urgent'] and '止损' in r['text'] for r in evening),
              '优先核对' in weekly]
    assert len(set(urgent)) == 1, urgent
    return urgent[0], [i['text'] for i in home['watch']]


def test_a_stop_held_through_is_watched_everywhere_until_its_review(tmp_path, monkeypatch):
    ctx, _, active, _, _ = _setup_holding(tmp_path, monkeypatch)
    conn = ctx.connection
    assert listed(conn) == (True, [])
    saved = hold_through(ctx)
    # The update itself brings the evaluation up to date, so the home page keeps its figures.
    assert saved['monitor']['error'] is None and account_view.current_monitor(conn)['id'] == saved['monitor']['evaluation_id']
    assert listed(conn) == (False, ['已破第一档止损，2027-01-05 复核：等年报验证'])
    # Risk, research and the capital decision still see the stop.
    snapshot = account_view.current_monitor(conn).snapshot
    assert 'price_stop_1' in {e.reason_code for e in models.reminded_escalations(snapshot)}

    alert = saved['snapshot']['alerts'][0]['id']
    hold_through(ctx, kind='alert', id=alert, status='resolved', evidence='改变主意')
    assert listed(conn) == (True, [])


@pytest.mark.parametrize('now,price', [('2027-01-05T15:00:00+08:00', '10.00'), ('2026-12-30T15:00:00+08:00', '9.50')],
                         ids=['review day', 'second tier'])
def test_the_alarm_returns_on_the_review_day_and_at_the_second_tier(tmp_path, monkeypatch, now, price):
    ctx, _, active, _, _ = _setup_holding(tmp_path, monkeypatch)
    hold_through(ctx)
    at = datetime.fromisoformat(now)
    quote = PriceQuote(price=Decimal(price), quote_date=now[:10], quote_time='15:00:00', source='fixture', suspended=False)
    industries = MarketDataResult({'600990': '电气设备'}, 'ok', 'tushare.stock_basic', now)
    monkeypatch.setattr(db, 'now', lambda: at.isoformat())
    monkeypatch.setattr(market, 'fetch_monitor_price_quotes', lambda codes, *a, **o: ({c: quote for c in codes}, industries))
    policy_service.evaluate_monitor(ctx.connection, ctx.principal, ctx.database, 'later', active['id'])
    assert listed(ctx.connection)[0]


def test_without_a_review_date_nothing_is_quieted(tmp_path, monkeypatch):
    ctx, *_ = _setup_holding(tmp_path, monkeypatch)
    hold_through(ctx, review_due=None)
    assert listed(ctx.connection)[0]


def test_home_keeps_the_conflict_when_the_ruling_adds_to_a_stop_held_through(tmp_path, web_module, owner_request, monkeypatch):
    from a_share_research import capital_recommendations as cap_rec

    ctx, _owner, active, _saved, now_dt = _setup_holding(tmp_path, monkeypatch)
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
    hold_through(ctx)
    view = overview.home_overview(conn)
    conflict, = view['remaining_review_items']
    assert conflict['conflict'] == '已破止损，裁决仍为加仓'
    assert conflict['conflict'] in web_module.home(owner_request('/')).body.decode()
    assert any('等年报' in w['text'] for w in view['attention']['watch'])

    # Without a conflict (keep decision), the stop stays only in watch.
    cap_rec.save(conn, request_id='keep-rec', created_by=ctx.principal.key_id, snapshot=snapshot,
                 candidate_codes=(), close_day='2026-12-29',
                 ruling=dict(legs=[], cash_after=10000, total_stop_risk_pct=1),
                 proposal=dict(decision='keep', keep_reason='观望', changes=[],
                               holdings={'600990': dict(reason='观望')}, review_responses={'R1': '观察'}))
    clean_view = overview.home_overview(conn)
    assert not clean_view.get('remaining_review_items')
    assert not any('第一档止损' in u['text'] for u in clean_view['attention']['urgent'])
    assert any('等年报' in w['text'] for w in clean_view['attention']['watch'])
