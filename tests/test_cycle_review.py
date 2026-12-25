"""Closed-cycle reviews over a structural ledger; prices are invented and prove only the arithmetic."""
import asyncio
from datetime import date, datetime
from decimal import Decimal
import sqlite3

from bs4 import BeautifulSoup
import httpx
import pytest

from a_share_research import api_keys, cycle_review, db, gate
from a_share_research.account import LedgerError, evidence, ledger, position_store
from a_share_research.account.positions import PositionSeed
from a_share_research.account.reconciliation import Event, Opening, Snapshot, project
from a_share_research.tools.registry import Context, invoke
from a_share_research.policy import registry
from support.continuation import insert_captured_report
from support.policy import scoped_parameters

TODAY = date(2027, 3, 15)
LESSON = dict(text='加仓前先看回款', applies_when='应收增速高于收入', not_when='订单预收为主')


def review(**changes):
    return cycle_review.Review.model_validate(dict(
        thesis_outcome='未验证', process='买入依据当时可查', outcome='小幅盈利', lesson=LESSON) | changes)


def closes(**days):
    return {date.fromisoformat(day.replace('d', '').replace('_', '-')): Decimal(str(value))
            for day, value in days.items()}


class History:
    """Stands in for market.CloseHistory."""
    INDEX = closes(d2026_09_01=100, d2026_11_05=100, d2026_11_10=110, d2026_11_20=105, d2026_12_01=100,
                   d2027_02_26=110)

    def index(self, start, end):
        return {d: v for d, v in self.INDEX.items() if start <= d <= end}

    def closes(self, code, start, end):
        return {d: v for d, v in closes(d2026_12_01=24, d2027_02_26=30).items() if start <= d <= end}

    def factors(self, code, start, end):
        return {d: v for d, v in closes(d2026_12_01=1, d2027_02_26='1.1').items() if start <= d <= end}


def post(conn, principal, directory, sha, *events):
    state = ledger.state(conn, principal, 'a')
    after = project(Opening.model_validate(state['projection']), list(events))
    values = {code: Decimal(shares) for code, shares in after.positions.items()}
    receipt = ledger.submit(conn, principal, 'a', ledger.Batch(
        expected_version=state['version'], events=list(events), evidence_hashes=[sha],
        snapshot=Snapshot(positions=after.positions, cash=after.cash, market_values=values,
                          total_assets=after.cash + sum(values.values()))), directory)
    assert receipt['status'] == 'posted', receipt


def trade(kind, code, shares, price, day):
    return Event(kind=kind, code=code, shares=shares, price=price, occurred_at=f'{day}T10:00:00+08:00',
                 broker_id=f'{kind}-{code}-{day}')


def build(conn, directory):
    """One seeded holding and one bought later, both sold out; the benchmark is sold and one stock stays held."""
    principal = api_keys.authenticate(conn, api_keys.create(conn, 'cycle review'))
    sha = evidence.store(directory, b'Structural review fixture, not broker evidence')
    ledger.initialize(conn, principal, 'a', Opening(positions={'600001': 100, '515800': 1000}, cash='20000'),
                      datetime.fromisoformat('2026-11-01T00:00:00+08:00'), directory, sha, tolerance=Decimal(0))
    seeds = [PositionSeed(cycle_id='legacy:1', code='600001', name='甲公司', shares=100, cost_price='10',
                          buy_date=date(2026, 9, 1)),
             PositionSeed(cycle_id='legacy:2', code='515800', shares=1000, cost_price='1', buy_date=date(2026, 9, 1))]
    position_store.initialize(conn, principal, 'a', seeds, directory, [sha])
    ledger.bind_account(conn, 'a')
    post(conn, principal, directory, sha, trade('buy', '600002', 200, 20, '2026-11-05'),
         trade('buy', '600003', 100, 5, '2026-11-05'), trade('sell', '600001', 100, 12, '2026-11-10'),
         trade('sell', '515800', 1000, 1, '2026-11-10'))
    post(conn, principal, directory, sha, trade('sell', '600002', 100, 22, '2026-11-20'))
    post(conn, principal, directory, sha, trade('sell', '600002', 100, 24, '2026-12-01'))
    bought = next(c['cycle_id'] for c in position_store.state(conn, principal, 'a')['projection']['cycles']
                  if c['code'] == '600002')
    return principal, bought


@pytest.fixture
def account(tmp_path):
    conn = db.migrate_database(tmp_path / 'app.db')
    principal, bought = build(conn, tmp_path / 'account-evidence')
    yield conn, principal, bought, tmp_path / 'app.db'
    conn.close()


def save(conn, principal, cycle_id, value, expected=0):
    with db.transaction(conn):
        return cycle_review.save(conn, 'a', cycle_id, value, expected_version=expected, actor_key_id=principal.key_id)


def test_closed_stock_cycles_carry_outcomes_and_wait_for_a_review(account):
    conn, _, bought, _ = account
    view = cycle_review.overview(conn, 'a', History(), today=TODAY)
    later, seeded = view['cycles']
    # Neither the benchmark fund nor the stock still held is a company judgment to review.
    assert (later['cycle_id'], seeded['cycle_id']) == (bought, 'legacy:1')
    assert later['review'] is None and later['version'] == 0
    assert view['gaps'] == ['600001 清仓后 3 个月的行情不全'] and seeded['after_exit'][0]['excess'] is None
    # Each sale is measured from the purchase date and weighted by the cost it released.
    assert later['performance'] == dict(holding_return='0.150000', benchmark_return='0.025000')
    assert seeded['performance'] == dict(holding_return='0.200000', benchmark_return='0.100000')
    three, six = later['after_exit']
    assert (three['stock_return'], three['benchmark_return'], three['excess']) == ('0.375000', '0.100000', '0.275000')
    assert six['due'] == '2027-06-01' and six['excess'] is None


def test_reviews_only_append_and_a_lesson_is_withdrawn_by_a_new_version(account):
    conn, principal, bought, _ = account
    first = save(conn, principal, bought, review())
    assert first['version'] == 1 and save(conn, principal, bought, review()) == first
    with pytest.raises(LedgerError, match='当前版本 1'):
        save(conn, principal, bought, review(process='改写'))
    for cycle_id in ('legacy:2', 'legacy:9'):
        with pytest.raises(LedgerError, match='已清仓'):
            save(conn, principal, cycle_id, review())
    save(conn, principal, 'legacy:1', review(lesson=None))

    lessons = cycle_review.for_decision(conn, 'a', {'600001'})
    assert [(item['code'], 'process' in item) for item in lessons] == [('600001', True), ('600002', False)]
    assert lessons[1]['lesson'] == LESSON

    assert save(conn, principal, bought, review(lesson=None), expected=1)['version'] == 2
    assert [item['code'] for item in cycle_review.for_decision(conn, 'a', {'600001'})] == ['600001']
    for statement in ('UPDATE account_cycle_reviews SET review=review', 'DELETE FROM account_cycle_reviews'):
        with pytest.raises(sqlite3.IntegrityError, match='append-only'):
            conn.execute(statement)
    assert conn.execute('SELECT count(*) FROM account_cycle_reviews').fetchone()[0] == 3


def test_dossier_shows_only_what_existed_at_each_trade(account, monkeypatch):
    conn, principal, bought, _ = account
    for stamp, verdict in (('2026-11-04T16:00:00+08:00', '值得继续研究'), ('2026-11-25T16:00:00+08:00', '需要谨慎')):
        monkeypatch.setattr(db, 'now', lambda stamp=stamp: stamp)
        run = db.create_run(conn, '600002', status='done')
        insert_captured_report(conn, run, '600002', '乙公司', '2026-09-30', True, verdict, dict(summary='摘要'))
    manifest = registry.register(conn, scoped_parameters())
    active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='policy', reason='fixture')
    leg = dict(side='sell', code='600002', shares=100)
    conn.execute(
        'INSERT INTO capital_recommendations(request_id,close_day,created_at,created_by,snapshot,proposal,ruling) '
        'VALUES (?,?,?,?,?,?,?)',
        ('structural', '2026-11-10', '2026-11-10T21:00:00+08:00', principal.key_id,
         gate.canonical(dict(account_scope='real', identity=manifest['identity'], activation_id=active['id'], as_of='2026-11-10T21:00:00+08:00', holdings={},
                             total_assets='1', cash='1')),
         gate.canonical(dict(decision='change', holdings={'600002': dict(reason='先收回一半')},
                             changes=[dict(legs=[leg], reason_vs_keep='仓位偏高', valid_until='2026-11-30')])),
         gate.canonical(dict(legs=[dict(leg, index=0, executed_shares=100, status='executable')]))))

    record = cycle_review.dossier(conn, 'a', bought, History(), today=TODAY)
    assert record['name'] == '乙公司' and record['opening'] is None
    buy, first, last = record['trades']
    assert buy['research']['verdict'] == '值得继续研究' and buy['advice'] is None
    assert first['research']['verdict'] == '值得继续研究' and last['research']['verdict'] == '需要谨慎'
    assert first['advice']['reason'] == '先收回一半' and first['advice']['legs'] == [dict(side='sell', shares=100)]
    advised, = record['advised_changes']
    assert (advised['shares'], advised['filled'], advised['reason']) == (100, 100, '仓位偏高')

    # The purchase of a holding older than the ledger was never booked, and nothing is filled in for it.
    seeded = cycle_review.dossier(conn, 'a', 'legacy:1', History(), today=TODAY)
    assert seeded['opening'] == dict(buy_date='2026-09-01', trade_recorded=False, research=None, advice=None)
    assert [t['side'] for t in seeded['trades']] == ['sell'] and seeded['theses'] == []


def test_tools_keep_cycles_readable_without_market_data_and_save_the_confirmed_review(account):
    conn, principal, bought, path = account
    ctx = Context(conn, path, principal)
    listed = invoke(ctx, 'account_cycle_review', {})['data']
    assert [c['cycle_id'] for c in listed['cycles']] == [bought, 'legacy:1']
    assert listed['gaps'] and listed['cycles'][0]['performance']['benchmark_return'] is None
    saved = invoke(ctx, 'account_cycle_review_save', dict(
        cycle_id=bought, expected_version=0, review=review().model_dump(mode='json')))['data']
    assert saved['version'] == 1
    dossier = invoke(ctx, 'account_cycle_review', dict(cycle_id=bought))['data']
    assert dossier['version'] == 1 and dossier['reviews'][0]['lesson'] == LESSON


def test_review_page_lists_due_cycles_and_shows_the_saved_lesson(web, owner_request, tmp_path):
    principal, bought = build(web.conn, tmp_path / 'account-evidence')
    api_keys.enable_web_proxy(web.conn)

    async def read():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app), base_url=web.settings.base_url,
                                     cookies=owner_request('/account/nav').cookies) as browser:
            return BeautifulSoup((await browser.get('/account/nav')).text, 'html.parser')

    rows = asyncio.run(read()).select('.closed-cycles > li')
    assert len(rows) == 2 and all('待复盘' in row.get_text() for row in rows)
    assert '+15.00%' in rows[0].get_text()
    save(web.conn, principal, bought, review())
    first = asyncio.run(read()).select_one('.closed-cycles > li').get_text(' ', strip=True)
    assert '逻辑未验证' in first and LESSON['text'] in first and LESSON['not_when'] in first
