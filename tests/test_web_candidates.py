"""Owner library routes with captured blind research and local closing prices."""
import json
from pathlib import Path

from bs4 import BeautifulSoup

from a_share_research import api_keys, db, service
from a_share_research.policy import registry
from support import accounts
from support.policy import bind_empty_ledger, scoped_parameters

DATA = Path(__file__).parent / 'data'


def publish(conn, sample, request_id, *, requester=None):
    code = sample['code'][:6]
    run = service.submit(conn, code, request_id, requester=requester)
    db.save_report(conn, run, code, sample['name'], sample['period'], True, sample['verdict'], sample['body'])
    db.update_run(conn, run, status='done', finished_at=db.now())
    return conn.execute('SELECT id FROM reports WHERE run_id=?', (run,)).fetchone()[0]


def test_candidate_library_shows_holdings_and_price_band_with_frozen_provenance(reading_server, tmp_path, monkeypatch):
    conn, client, url, *_ = reading_server
    assert client.get('/candidates', follow_redirects=False).headers['location'] == '/login'
    client.post('/auth/dev', headers={'Origin': url}, follow_redirects=False)
    monkeypatch.setattr(db, 'now', lambda: '2026-11-05T16:00:00+08:00')
    owner = api_keys.authenticate(conn, api_keys.create(conn, 'owner-library-test', role='owner'))
    bind_empty_ledger(conn, owner, tmp_path)
    policy = registry.register(conn, scoped_parameters(untradable_boards=['STAR']))
    activation = registry.activate(conn, policy['identity'], expected_id=0, request_id='board-policy', reason='fixture')

    # A structural holding without a blind card is visible even without a stored quote.
    sha = conn.execute('SELECT opening_evidence FROM account_books').fetchone()[0]
    book = conn, owner, tmp_path / 'account-evidence', sha
    event = accounts.buy(code='603606', price=20)
    assert accounts.submit(book, accounts.batch(book, events=[event], positions={'603606': 100}, cash='8000'))['status'] == 'posted'

    zijin, milk, repeat = json.loads((DATA / 'valuation-warning-reports-20261105.json').read_text())['reports'][:3]
    batch = service.create_batch(conn, 'candidate-library')
    publish(conn, zijin, f'batch{batch}:601899', requester='screening-batch')
    report = publish(conn, repeat, 'ready:601899:2026-09-30')
    # Drop the stance to replay a pre-stance card with a frozen v2 hurdle.
    legacy = milk | {'body': {key: value for key, value in milk['body'].items() if key != 'stance_calc'}}
    publish(conn, legacy, '20261103:002946', requester='event-discovery')

    # Use the saved capital request shape with the STAR capture, which has no scan close in this ledger.
    star = json.loads((DATA.parent / 'policy_v0/fixtures/monitor/research-card-stance.json').read_text())['card']
    snap = dict(identity=policy['identity'], activation_id=activation['id'], account_scope='structural-scope')
    rec = conn.execute("""INSERT INTO capital_recommendations
        (request_id,created_at,created_by,content_hash,snapshot,proposal,ruling) VALUES (?,?,?,?,?,?,'{}')""",
        ('request', db.now(), owner.key_id, 'fixture', json.dumps(snap), json.dumps({'research': [{'code': star['code']}]}))).lastrowid
    publish(conn, star | {'body': dict(summary=star['summary'], stance_calc=star['stance_calc'])},
            f'{rec}:{star["code"]}', requester='capital-decision')
    price = zijin['body']['valuation_calc']['close']
    scan = dict(closes={'601899': dict(last_close=price, last_close_date=zijin['body']['market_date'])})
    conn.execute("INSERT INTO scans(status,requested_at,summary) VALUES ('done',?,?)", (db.now(), json.dumps(scan)))

    response = client.get('/candidates')
    assert response.status_code == 200
    page = BeautifulSoup(response.text, 'html.parser')
    assert page.select_one('nav [aria-current="page"]')['href'] == '/candidates'
    assert page.select_one('main a[href="/batches"]') and not page.select('main form')
    assert client.post('/candidates', headers={'Origin': url}).status_code == 405
    baseline = BeautifulSoup(client.get('/batches').text, 'html.parser')
    assert baseline.select_one('nav [aria-current="page"]').text == '候选库'

    def row(code):
        return page.select_one(f'main a[href="/stock/{code}/overview"]').find_parent('li')

    primary = row('601899')
    assert not primary.find_parent('details') and primary.select_one(f'a[href="/reports/{report}"]')
    for expected in ('来源 · 年度池', '开仓就绪', repeat['body']['summary'], repeat['body']['risks'][0]['text'],
                     '30.30 元 / 29.79 元', '低于较低门槛 1.8%', '收盘 29.25 元', '2026-11-04', '盲研卡 2026-11-05'):
        assert expected in primary.get_text(' ', strip=True)
    assert len(page.select('main a[href="/stock/601899/overview"]')) == 1
    assert '暂无盲研卡' in row('603606').text and not row('603606').find_parent('details')
    for code, label in [('002946', '事件发现'), ('600519', '所有者'), ('688578', '资金补证')]:
        assert label in row(code).text and not row(code).find_parent('details').has_attr('open')
    assert '科创板不可交易' in row('688578').text and '未就绪' in row('688578').text

    # Move the newer stored subscription quote just beyond the band of the lower threshold.
    threshold = zijin['body']['valuation_calc']['v2']['support_below']
    conn.execute('INSERT INTO subscriptions(code,added_at,last_close,last_close_date) VALUES (?,?,?,?)',
                 ('601899', db.now(), round(threshold * 1.1 + 0.01, 2), '2026-11-05'))
    page = BeautifulSoup(client.get('/candidates').text, 'html.parser')
    assert row('601899').find_parent('details') and '未就绪' in row('601899').text

    # A pre-stance report still shows its frozen hurdle, but cannot confirm readiness.
    conn.execute('INSERT INTO subscriptions(code,added_at,last_close,last_close_date) VALUES (?,?,?,?)',
                 ('002946', db.now(), milk['body']['valuation_calc']['close'], milk['body']['market_date']))
    page = BeautifulSoup(client.get('/candidates').text, 'html.parser')
    assert not row('002946').find_parent('details') and '17.74 元' in row('002946').text and '未就绪' in row('002946').text

    # A failed announcement scan pauses the non-held card even with two successful blind reports.
    conn.execute("INSERT INTO scans(status,requested_at,summary) VALUES ('failed',?,?)", (db.now(), json.dumps({
        'failures': [dict(code='601899', stage='announcements', reason='scan incomplete')]})))
    page = BeautifulSoup(client.get('/candidates').text, 'html.parser')
    assert not page.select('main a[href="/stock/601899/overview"]')
