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
    unrelated = publish(conn, follow, 'unrelated')
    def page():
        return BeautifulSoup(client.get('/stock/002946').text, 'html.parser')
    def detail(report_id):
        return BeautifulSoup(client.get(f'/reports/{report_id}').text, 'html.parser')
    assert not page().select('.decision-change')
    assert not detail(unrelated).select('.decision-change, #comparison')
    linked = follow | {'body': follow['body'] | {'parent_report_id': original}}
    report_id = publish(conn, linked, 'linked')
    saved = page()
    change = saved.select_one('.decision-change')
    assert change and change.a['href'] == f'/reports/{original}' and '门槛' in change.get_text()
    summary = detail(report_id).select_one('#summary')
    assert summary.select_one('.decision-change') == change
    assert summary.select_one('.conclusion').text == saved.select_one('.card-thesis').text
    assert saved.select_one('details#records:not([open]) a[href="/reports/%s"]' % original)
    assert saved.select_one('.card-thesis') and saved.select_one('.card-section strong')
    secret = publish(conn, first, 'aware', run_request=UserQuestionRun(holdings_context=True))
    mixed = publish(conn, follow | {'body': follow['body'] | {'parent_report_id': secret}}, 'mixed')
    assert not page().select('.decision-change')
    assert not detail(mixed).select('.decision-change')


def test_research_library_table_shows_holdings_and_closes_against_the_lower_threshold(reading_server, tmp_path, monkeypatch):
    conn, client, url, first_id = reading_server
    assert client.get('/research-library', follow_redirects=False).headers['location'] == '/login'
    client.post('/auth/dev', headers={'Origin': url}, follow_redirects=False)
    monkeypatch.setattr(db, 'now', lambda: '2026-11-05T16:00:00+08:00')
    owner = api_keys.authenticate(conn, api_keys.create(conn, 'owner-library-test', role='owner'))
    bind_empty_ledger(conn, owner, tmp_path)
    policy = registry.register(conn, scoped_parameters(untradable_boards=['STAR']))
    activation = registry.activate(conn, policy['identity'], expected_id=0, request_id='board-policy', reason='fixture')

    # A structural holding without any research is still listed.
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

    star = json.loads((DATA.parent / 'policy/fixtures/monitor/research-card-stance.json').read_text())['card']
    snap = dict(identity=policy['identity'], activation_id=activation['id'], account_scope='real')
    rec = conn.execute("""INSERT INTO capital_recommendations
        (request_id,created_at,created_by,snapshot,proposal,ruling) VALUES (?,?,?,?,?,'{}')""",
        ('request', db.now(), owner.key_id, json.dumps(snap), json.dumps({'research': [{'code': star['code']}]}))).lastrowid
    publish(conn, star | {'body': dict(summary=star['summary'], stance_calc=star['stance_calc'])},
            f'{rec}:{star["code"]}', requester='capital-decision', intent='capital_followup')
    conn.execute("INSERT INTO scans(status,requested_at,summary) VALUES ('done',?,?)", (db.now(), json.dumps({'closes': {
        '601899': dict(last_close=zijin['body']['valuation_calc']['close'], last_close_date=zijin['body']['market_date']),
        '002946': dict(last_close=milk['body']['valuation_calc']['close'], last_close_date=milk['body']['market_date'])}})))

    response = client.get('/research-library')
    assert response.status_code == 200
    page = BeautifulSoup(response.text, 'html.parser')
    assert page.select_one('nav [aria-current="page"]')['href'] == '/research-library'
    assert page.select_one('main a[href="/batches"]')
    assert [a.text for a in page.select('nav a')].count('候选库') == 0
    baseline = BeautifulSoup(client.get('/batches').text, 'html.parser')
    assert baseline.select_one('nav [aria-current="page"]').text == '研究库'
    # Old bookmarks land on the merged page.
    moved = client.get('/candidates?filter=below', follow_redirects=False)
    assert moved.status_code == 301 and moved.headers['location'] == '/research-library'

    def row(code):
        return page.select_one(f'main tbody a[href="/stock/{code}/overview"]').find_parent('tr')

    codes = [a['href'].split('/')[2] for a in page.select('main tbody th a')]
    assert codes[0] == '603606' and len(codes) == len(set(codes))
    assert '已持仓' in row('603606').text and '暂无研究' in row('603606').text
    zijin_row = row('601899').get_text(' ', strip=True)
    for expected in ('29.25', '29.79', '-1.8%', repeat['verdict']):
        assert expected in zijin_row, expected
    assert row('601899').select_one(f'a[href="/reports/{report}"]') and '开仓就绪' not in zijin_row
    # Signed distances sort from low to high after the holding. Unpriced research comes last.
    assert codes[1:3] == ['002946', '601899'] and codes[-1] == '600519'
    assert '17.74' in row('002946').text and '开仓就绪' not in row('002946').text
    assert '科创板不可交易' in row('688578').text
    assert row('601899').select_one('time')['datetime'] == '2026-11-05'
    assert zijin['body']['market_date'] in row('601899').select_one('.close').text

    # Research time wins over insertion order. Equal timestamps use the newest record first.
    conn.execute("UPDATE reports SET created_at='2026-11-05T16:01:00+08:00' WHERE id=?", (first_id,))
    recent = BeautifulSoup(client.get('/research-library?recent=1').text, 'html.parser')
    assert recent.select_one('.library-sort [aria-current]')['href'] == '/research-library?recent=1'
    assert [a['href'].split('/')[2] for a in recent.select('main tbody th a')] == [
        '600519', '688578', '002946', '601899', '603606']
    # The name and a risk paragraph both match. Keep the paragraph under one report link.
    matches = BeautifulSoup(client.get('/research-library', params={'q': '紫金'}).text, 'html.parser')
    assert len(matches.select(f'a[href="/reports/{report}"]')) == 1
    assert matches.select_one(f'a[href^="/reports/{report}?claim=risks:"] mark').text == '紫金'

    # A failed announcement scan keeps the research listed but never ready.
    conn.execute("INSERT INTO scans(status,requested_at,summary) VALUES ('failed',?,?)", (db.now(), json.dumps({
        'failures': [dict(code='601899', stage='announcements', reason='scan incomplete')]})))
    page = BeautifulSoup(client.get('/research-library').text, 'html.parser')
    assert '开仓就绪' not in row('601899').text


def test_research_library_never_marks_ready_from_older_cards_behind_a_pre_stance_report(reading_server, monkeypatch):
    from datetime import date
    from a_share_research import ready_set

    conn, client, url, *_ = reading_server
    client.post('/auth/dev', headers={'Origin': url}, follow_redirects=False)
    monkeypatch.setattr(db, 'now', lambda: '2026-11-05T16:00:00+08:00')
    zijin, _, repeat = json.loads((DATA / 'valuation-warning-reports-20261105.json').read_text())['reports'][:3]
    publish(conn, zijin, 'older-1:601899')
    publish(conn, repeat, 'older-2:601899')
    legacy = repeat | {'body': {k: v for k, v in repeat['body'].items() if k != 'stance_calc'}}
    latest_id = publish(conn, legacy, 'newest-pre-stance:601899')
    assert ready_set.period_evidence(conn, {'code': '601899', 'report_id': latest_id}, date(2026, 11, 5)).cards == []
    conn.execute("INSERT INTO scans(status,requested_at,summary) VALUES ('done',?,?)", (db.now(), json.dumps({
        'closes': {'601899': dict(last_close=repeat['body']['valuation_calc']['close'], last_close_date=repeat['body']['market_date'])}})))
    page = BeautifulSoup(client.get('/research-library').text, 'html.parser')
    row = page.select_one('main tbody a[href="/stock/601899/overview"]').find_parent('tr')
    assert '开仓就绪' not in row.text and f'/reports/{latest_id}' in str(row)
