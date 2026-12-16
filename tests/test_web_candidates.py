"""Owner library routes with captured blind research and local closing prices."""
import json
from pathlib import Path

from bs4 import BeautifulSoup

from support.continuation import insert_captured_report
from a_share_research import api_keys, db, research_queries, service
from a_share_research.report import BatchScreenRun, BlindSecondCheckRun, DiscoveryScreenRun, UserQuestionRun
from a_share_research.policy import registry
from support import accounts
from support.policy import bind_empty_ledger, scoped_parameters

DATA = Path(__file__).parent / 'data'


def publish(conn, sample, request_id, *, run_request=UserQuestionRun(), intent: str | None = None, requester=None):
    code = sample['code'][:6]
    key = research_queries.request_key(requester, request_id) if requester else request_id
    fields = {'intent': intent, 'payload': {}} if intent is not None else run_request.db_fields()
    run = db.create_run(conn, code, key, **fields)
    insert_captured_report(conn, run, code, sample['name'], sample['period'], True, sample['verdict'], sample['body'])
    db.update_run(conn, run, status='done', finished_at=db.now())
    return conn.execute('SELECT id FROM reports WHERE run_id=?', (run,)).fetchone()[0]


def test_stock_decision_delta_only_uses_a_linked_blind_baseline(reading_server, monkeypatch):
    conn, client, url, *_ = reading_server
    client.post('/auth/dev', headers={'Origin': url}, follow_redirects=False)
    monkeypatch.setattr(db, 'now', lambda: '2026-11-05T16:00:00+08:00')
    _, first, _, follow = json.loads((DATA / 'valuation-warning-reports-20261105.json').read_text())['reports'][:4]
    original = publish(conn, first, 'first')
    publish(conn, follow, 'unrelated')
    def page():
        return BeautifulSoup(client.get('/stock/002946').text, 'html.parser')
    assert not page().select('.decision-change')
    linked = follow | {'body': follow['body'] | {'parent_report_id': original}}
    publish(conn, linked, 'linked')
    saved = page()
    change = saved.select_one('.decision-change')
    assert change and change.a['href'] == f'/reports/{original}' and '门槛' in change.get_text()
    assert saved.select_one('details#records:not([open]) a[href="/reports/%s"]' % original)
    assert saved.select_one('.card-thesis') and saved.select_one('.card-section strong')
    secret = publish(conn, first, 'aware', run_request=UserQuestionRun(holdings_context=True))
    publish(conn, follow | {'body': follow['body'] | {'parent_report_id': secret}}, 'mixed')
    assert not page().select('.decision-change')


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
    publish(conn, zijin, f'batch{batch}:601899', requester='screening-batch', run_request=BatchScreenRun())
    report = publish(conn, repeat, 'ready:601899:2026-09-30', run_request=BlindSecondCheckRun())
    # Drop the stance to replay a pre-stance card with a frozen v2 hurdle.
    legacy = milk | {'body': {key: value for key, value in milk['body'].items() if key != 'stance_calc'}}
    publish(conn, legacy, '20261103:002946', requester='event-discovery', run_request=DiscoveryScreenRun())

    # Use the saved capital request shape with the STAR capture, which has no scan close in this ledger.
    star = json.loads((DATA.parent / 'policy/fixtures/monitor/research-card-stance.json').read_text())['card']
    snap = dict(identity=policy['identity'], activation_id=activation['id'], account_scope='real')
    rec = conn.execute("""INSERT INTO capital_recommendations
        (request_id,created_at,created_by,content_hash,snapshot,proposal,ruling) VALUES (?,?,?,?,?,?,'{}')""",
        ('request', db.now(), owner.key_id, 'fixture', json.dumps(snap), json.dumps({'research': [{'code': star['code']}]}))).lastrowid
    publish(conn, star | {'body': dict(summary=star['summary'], stance_calc=star['stance_calc'])},
            f'{rec}:{star["code"]}', requester='capital-decision', intent='capital_followup')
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
    for expected in ('来源 · 年度池', '缺独立二检', '未就绪', repeat['body']['summary'], repeat['body']['risks'][0]['text'],
                     '30.30 元 / 29.79 元', '低于较低门槛 1.8%', '收盘 29.25 元', '2026-11-04', '盲研卡 2026-11-05'):
        assert expected in primary.get_text(' ', strip=True)
    assert '开仓就绪' not in primary.get_text()
    assert len(page.select('main a[href="/stock/601899/overview"]')) == 1
    assert '暂无盲研卡' in row('603606').text and not row('603606').find_parent('details')
    for code, label in [('002946', '事件发现'), ('600519', '所有者'), ('688578', '资金补证')]:
        assert label in row(code).text and not row(code).find_parent('details').has_attr('open')
    assert '科创板不可交易' in row('688578').text and '未就绪' in row('688578').text

    # Move the newer stored scan quote just beyond the band of the lower threshold.
    threshold = zijin['body']['valuation_calc']['v2']['support_below']
    conn.execute("INSERT INTO scans(status,requested_at,summary) VALUES ('done',?,?)", (db.now(), json.dumps({
        'closes': {'601899': dict(last_close=round(threshold * 1.1 + 0.01, 2), last_close_date='2026-11-05')}})))
    page = BeautifulSoup(client.get('/candidates').text, 'html.parser')
    assert row('601899').find_parent('details') and '未就绪' in row('601899').text

    # A pre-stance report still shows its frozen hurdle, but cannot confirm readiness.
    conn.execute("INSERT INTO scans(status,requested_at,summary) VALUES ('done',?,?)", (db.now(), json.dumps({
        'closes': {'002946': dict(last_close=milk['body']['valuation_calc']['close'], last_close_date=milk['body']['market_date'])}})))
    page = BeautifulSoup(client.get('/candidates').text, 'html.parser')
    assert not row('002946').find_parent('details') and '17.74 元' in row('002946').text and '未就绪' in row('002946').text

    # A failed announcement scan pauses the non-held card even with two successful blind reports.
    conn.execute("INSERT INTO scans(status,requested_at,summary) VALUES ('failed',?,?)", (db.now(), json.dumps({
        'failures': [dict(code='601899', stage='announcements', reason='scan incomplete')]})))
    page = BeautifulSoup(client.get('/candidates').text, 'html.parser')
    assert not page.select('main a[href="/stock/601899/overview"]')


def test_candidate_library_collapses_price_deferred_untradable_and_pre_stance_newest(reading_server, tmp_path, monkeypatch):
    from datetime import date
    from a_share_research import ready_set

    conn, client, url, *_ = reading_server
    client.post('/auth/dev', headers={'Origin': url}, follow_redirects=False)
    monkeypatch.setattr(db, 'now', lambda: '2026-11-05T16:00:00+08:00')
    owner = api_keys.authenticate(conn, api_keys.create(conn, 'owner-library-edge-test', role='owner'))
    bind_empty_ledger(conn, owner, tmp_path)
    policy = registry.register(conn, scoped_parameters(untradable_boards=['STAR']))
    activation = registry.activate(conn, policy['identity'], expected_id=0, request_id='board-policy', reason='fixture')

    zijin, milk, repeat = json.loads((DATA / 'valuation-warning-reports-20261105.json').read_text())['reports'][:3]
    # (c) Two older same-period stance reports followed by a newest pre-stance report yield ready=False / [].
    publish(conn, zijin, 'older-1:601899')
    publish(conn, repeat, 'older-2:601899')
    legacy_601899 = repeat | {'body': {k: v for k, v in repeat['body'].items() if k != 'stance_calc'}}
    latest_id = publish(conn, legacy_601899, 'newest-pre-stance:601899')
    assert ready_set.period_evidence(conn, {'code': '601899', 'report_id': latest_id}, date(2026, 11, 5)).cards == []

    # (a) Non-held price-deferred card (待复核 without announcement failure) stays collapsed in 其余候选.
    publish(conn, milk, 'milk:002946')
    scan_id = conn.execute("INSERT INTO scans(status,requested_at,summary) VALUES ('done',?,?)", (db.now(), json.dumps({
        'closes': {
            '601899': dict(last_close=repeat['body']['valuation_calc']['close'], last_close_date=repeat['body']['market_date']),
            '002946': dict(last_close=milk['body']['valuation_calc']['close'], last_close_date=milk['body']['market_date']),
        }}))).lastrowid
    conn.execute(
        "INSERT INTO scan_events(scan_id,code,doc_key,title,announced,url,kind,severity,detected_at,action) "
        "VALUES (?,?,?,?,?,?,?,?,?,'deferred')",
        (scan_id, '002946', 'milk-q3', '2026年三季度报告', '2026-11-05', 'https://example.invalid/milk.pdf', 'periodic', 2, db.now()),
    )

    # (b) Non-held untradable-board (688578) within 10% of threshold stays collapsed in 其余候选.
    star = json.loads((DATA.parent / 'policy/fixtures/monitor/research-card-stance.json').read_text())['card']
    snap = dict(identity=policy['identity'], activation_id=activation['id'], account_scope='real')
    rec = conn.execute("""INSERT INTO capital_recommendations
        (request_id,created_at,created_by,content_hash,snapshot,proposal,ruling) VALUES (?,?,?,?,?,?,'{}')""",
        ('request-star', db.now(), owner.key_id, 'fixture', json.dumps(snap), json.dumps({'research': [{'code': star['code']}]}))).lastrowid
    publish(conn, star | {'body': dict(summary=star['summary'], stance_calc=star['stance_calc'],
                                       valuation_calc=star['current']['valuation'])},
            f'{rec}:{star["code"]}', requester='capital-decision', intent='capital_followup')
    conn.execute("INSERT INTO scans(status,requested_at,summary) VALUES ('done',?,?)", (db.now(), json.dumps({
        'closes': {'688578': dict(last_close=star['current']['last_close'], last_close_date=star['current']['last_close_date'])}})))

    page = BeautifulSoup(client.get('/candidates').text, 'html.parser')

    def row(code):
        return page.select_one(f'main a[href="/stock/{code}/overview"]').find_parent('li')

    # (c) 601899 is not 开仓就绪 (newest pre-stance report blocks skipping back to older stance reports).
    assert '未就绪' in row('601899').text and '开仓就绪' not in row('601899').text
    # (a) 002946 stays collapsed in 其余候选 with 卡片待复核 & 未就绪.
    assert row('002946').find_parent('details') and not row('002946').find_parent('details').has_attr('open')
    assert '卡片待复核' in row('002946').text and '未就绪' in row('002946').text
    # (b) 688578 stays collapsed in 其余候选 even with close within 10% of threshold.
    assert row('688578').find_parent('details') and not row('688578').find_parent('details').has_attr('open')
    assert '科创板不可交易' in row('688578').text and '未就绪' in row('688578').text

    # Failed announcement scan still hides the non-held card.
    conn.execute("INSERT INTO scans(status,requested_at,summary) VALUES ('failed',?,?)", (db.now(), json.dumps({
        'failures': [dict(code='002946', stage='announcements', reason='scan incomplete')]})))
    page = BeautifulSoup(client.get('/candidates').text, 'html.parser')
    assert not page.select('main a[href="/stock/002946/overview"]')
