"""Web research acceptance, idempotent retries and read-only historical feedback."""

from datetime import datetime, timedelta
import json

import pytest
from bs4 import BeautifulSoup

from a_share_research import api_keys, companies, db, reading, service
from a_share_research.core.market_data import ProviderTransportError
from support import accounts
from support.continuation import insert_captured_report
from support.policy import bind_empty_ledger
from support.web import browser_request


def test_historical_feedback_stays_readable_but_never_retries(web):
    request, csrf = browser_request(web)
    html = web.report_page(request, 12).body.decode()
    assert '核查原报告的' in html and '/feedback' not in html and '/retry' not in html
    web.conn.execute("UPDATE runs SET status='failed' WHERE id=18")
    web.conn.execute('DELETE FROM reports WHERE id=12')
    before = web.conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0]
    with pytest.raises(service.RequestError) as refused:
        service.retry_run(web.conn, 18)
    assert refused.value.status == 410
    assert web.retry_run(request, 18, csrf=csrf).status_code == 410
    assert 'action="/runs/18/retry"' not in web.run_page(request, 18).body.decode()
    assert web.conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0] == before


def test_library_redisplays_research_without_dispatch_until_confirmed(server, monkeypatch):
    conn, client, url = server
    origin = {'Origin': url}
    assert client.get('/research').headers['location'] == '/login'
    assert client.post('/auth/dev', headers=origin).status_code == 303
    home = BeautifulSoup(client.get('/').text, 'html.parser')
    assert [a.text for a in home.select('nav[aria-label="主要页面"] a')] == ['首页', '研究', '复盘']
    assert not home.select_one('form[action="/research"]')
    moved = client.get('/research')
    assert moved.status_code == 301 and moved.headers['location'] == '/research-library'
    directory = {code: dict(code=code, zwjc=name) for code, name in [('688001', '示例新材'), ('688002', '示例科技')]}
    monkeypatch.setattr(companies, 'stock_list', lambda: directory)
    page = client.get('/research-library', params={'q': '示例'})
    assert page.status_code == 200
    args = {key: page.context[key] for key in ('csrf', 'request_id')}
    query = args | dict(q='示例', question='现金流是否一致？')
    assert client.post('/research', headers=origin, data=query | {'csrf': 'invalid'}).status_code == 403

    def submit(data, status=200):
        response = client.post('/research', headers=origin, data=data)
        assert response.status_code == status
        form = BeautifulSoup(response.text, 'html.parser')
        assert form.select_one('nav [aria-current="page"]')['href'] == '/research-library'
        assert form.select_one('input[type="search"]')['value'] == data['q']
        assert form.select_one('[name="request_id"]')['value'] == args['request_id']
        assert '全部公司' in form.text
        return form

    choices = submit(query)
    assert [field['value'] for field in choices.select('form[method="post"] [name="q"]')] == list(directory)
    assert choices.select_one('[name="question"]').text == query['question']
    monkeypatch.setattr(reading, 'recent_report', lambda conn, code: dict(id=39, name='示例新材', code=code))
    recent = submit(args | dict(q='688001'))
    assert recent.select_one('a[href="/reports/39"]') and '仍要重新研究' in recent.text

    def offline():
        raise ProviderTransportError('down')
    monkeypatch.setattr(companies, 'stock_list', offline)
    failed = submit(query, 503)
    assert '暂时无法连接' in failed.text and failed.select_one('[name="question"]').text == query['question']
    followup = submit(query | dict(q='688001', parent_report_id=39), 503)
    assert followup.select_one('form[action="/research"] [name=parent_report_id]')['value'] == '39'
    second = submit(args | dict(q='688001', independent='1', again='1'), 503)
    assert second.select_one('form[action="/research"] [name=independent]')['value'] == '1'
    assert not second.select_one('form[action="/research"] [name=question]')
    assert conn.execute('SELECT count(*) FROM runs').fetchone()[0] == 0

    monkeypatch.setattr(companies, 'stock_list', lambda: directory)
    confirmed = query | dict(q='688001')
    first = client.post('/research', headers=origin, data=confirmed)
    assert first.status_code == 303
    client.get('/research-library', params={'q': '示例'})
    replay = client.post('/research', headers=origin, data=confirmed)
    assert replay.status_code == 303 and replay.headers['location'] == first.headers['location']
    assert [r[0] for r in conn.execute("SELECT request ->> '$.question' FROM runs")] == [query['question']]


def test_blank_web_question_runs_the_check_its_company_needs_from_every_entry(server, tmp_path, monkeypatch):
    conn, client, url = server
    assert client.post('/auth/dev', headers={'Origin': url}).status_code == 303
    principal = api_keys.authenticate(conn, api_keys.create(conn, 'blank-question'))
    bind_empty_ledger(conn, principal, tmp_path)
    book = conn, principal, tmp_path / 'account-evidence', conn.execute('SELECT opening_evidence FROM account_books').fetchone()[0]
    assert accounts.submit(book, accounts.batch(book, events=[accounts.buy(code='600001', price=10.0)],
                                                positions={'600001': 100}, cash='9000'))['status'] == 'posted'
    names = {'600036': '示例制造', '600037': '示例制', '600001': '示例持仓', '000002': '示例待复核', '600002': '尚未研究'}
    now = datetime.now(db.SHANGHAI)
    day = (now - timedelta(days=1)).replace(hour=8, minute=0)
    body = {'stance_calc': {'action': '等价格', 'price': 50.0, 'valid_until': (now + timedelta(days=180)).date().isoformat()}}
    for code in ('600036', '600001', '000002'):
        run = db.create_run(conn, code, status='done', intent='batch_screen', created_at=day.isoformat())
        db.update_run(conn, run, finished_at=day.replace(minute=15).isoformat(), identity='{"contract":26}')
        with monkeypatch.context() as clock:
            clock.setattr(db, 'now', lambda: day.isoformat())
            insert_captured_report(conn, run, code + ('.SZ' if code[0] == '0' else '.SH'), names[code], '2026-09-30', True, '需要谨慎', body)
    scan = conn.execute("INSERT INTO scans(status,requested_at,started_at,finished_at,summary) VALUES ('done',?,?,?,'{}')",
                        (db.now(),) * 3).lastrowid
    conn.execute(
        "INSERT INTO scan_events(scan_id,code,doc_key,title,announced,url,kind,severity,detected_at,action) VALUES "
        "(?,'000002.SZ','risk','收到立案告知书',?,'https://static.cninfo.com.cn/risk.PDF','major_risk',3,?,'queued_review')",
        (scan, now.date().isoformat(), db.now()))
    monkeypatch.setattr(companies, 'stock_list', lambda: {code: dict(code=code, zwjc=name) for code, name in names.items()})

    def fields(form, **typed):
        return {f['name']: f.get('value', f.text) for f in form.select('input[name], textarea[name]')} | typed

    def forms(path, **params):
        return BeautifulSoup(client.get(path, params=params).text, 'html.parser').select('form[action="/research"]')

    def submit(data):
        response = client.post('/research', headers={'Origin': url}, data=data)
        assert response.status_code == 303, response.text
        run = int(response.headers['location'].split('/')[-1])
        return run, *conn.execute('SELECT intent, request FROM runs WHERE id=?', (run,)).fetchone()

    # A blank library question used to continue the old report, which then lost its second check.
    composer, = forms('/research-library')
    by_name = fields(composer, q='示例制造')
    run, intent, saved = submit(by_name)
    assert (intent, json.loads(saved)) == ('blind_second_check', {})
    # A second check stores no typed name, so a partial one is confirmed first and the exact code is what gets accepted.
    total = conn.execute('SELECT count(*) FROM runs').fetchone()[0]
    partial = client.post('/research', headers={'Origin': url}, data=fields(composer, q='例制造', request_id='partial'))
    assert partial.status_code == 200 and conn.execute('SELECT count(*) FROM runs').fetchone()[0] == total
    confirm = BeautifulSoup(partial.text, 'html.parser').select_one('form.composer')
    assert [b['value'] for b in confirm.select('button[name=q]')] == ['600036']
    confirmed = fields(confirm, q='600036')
    assert confirmed['request_id'] == 'partial'
    confirmed_run, intent, saved = submit(confirmed)
    assert (intent, json.loads(saved)) == ('blind_second_check', {})
    # Where the typed name is stored, a partial one still goes straight through.
    by_partial = fields(composer, q='例持', request_id='by-partial')
    continued = submit(by_partial)
    assert continued[1] == 'continuation'
    found, = forms('/research-library', q='600036')
    assert submit(fields(found))[1] == 'blind_second_check'
    button, = (f for f in forms('/stock/600036') if f.select_one('[name=independent]'))
    assert submit(fields(button))[1] == 'blind_second_check'
    asked = fields(composer, q='600036', question='回款是否改善？', request_id='asked')
    assert submit(asked)[1] == 'user_question'
    for code in ('600001', '000002', '600002'):
        assert submit(fields(composer, q=code, request_id=code))[1] == 'continuation'
    # A caller that names its intent keeps it.
    explicit = service.request_research(conn, 'agent', 'explicit', '600036')['run_id']
    assert conn.execute('SELECT intent FROM runs WHERE id=?', (explicit,)).fetchone()[0] == 'continuation'

    # Replays answer from the accepted run, with the directory down and today's rule pointing the other way.
    def offline():
        raise ProviderTransportError('down')
    monkeypatch.setattr(companies, 'stock_list', offline)
    held = accounts.batch(book, version=1, events=[accounts.buy(code='600036', price=10.0, broker_id='later')],
                          positions={'600001': 100, '600036': 100}, cash='8000')
    assert accounts.submit(book, held)['status'] == 'posted'
    assert submit(by_name)[:2] == (run, 'blind_second_check')
    assert submit(confirmed)[0] == confirmed_run and submit(by_partial) == continued
    total = conn.execute('SELECT count(*) FROM runs').fetchone()[0]
    # 示例制 is another listed company whose name sits inside 示例制造.
    for changed in (by_name | dict(q='示例制'), confirmed | dict(q='示例制'), by_name | dict(q='示例持仓'), by_name | dict(question='换成别的问题'), by_name | dict(q=''),
                    fields(composer, q='600001', request_id='600001', independent='1')):
        assert client.post('/research', headers={'Origin': url}, data=changed).status_code == 409
    assert conn.execute('SELECT count(*) FROM runs').fetchone()[0] == total


def test_retry_keeps_followup_and_is_idempotent(web):
    request, csrf = browser_request(web)
    followup = service.submit(web.conn, '600519', 'followup-failure', question='现金流是否一致？', parent_report_id=11)
    web.conn.execute("UPDATE runs SET status='failed' WHERE id=?", (followup,))
    assert followup in [r['id'] for r in reading.followups(web.conn, '600519.SH', 11)]
    assert followup in [r['id'] for r in reading.active_runs(web.conn)]
    before = web.conn.total_changes
    assert web.retry_run(request, followup, csrf='invalid').status_code == 403
    assert web.conn.total_changes == before
    response = web.retry_run(request, followup, csrf=csrf)
    retry = int(response.headers['location'].split('/')[-1])
    assert web.retry_run(request, followup, csrf=csrf).headers['location'] == response.headers['location']
    original = web.conn.execute('SELECT request FROM runs WHERE id=?', (followup,)).fetchone()[0]
    assert web.conn.execute('SELECT request FROM runs WHERE id=?', (retry,)).fetchone()[0] == original
    assert followup not in [r['id'] for r in reading.active_runs(web.conn)]


def test_retired_price_task_cannot_be_queried_or_retried(web):
    request, csrf = browser_request(web)
    price_run = web.conn.execute(
        "INSERT INTO runs(kind, intent, code, request_id, status, created_at, request) "
        "VALUES ('price', 'price', '600519.SH', 'price-failed', 'failed', ?, '{}')",
        (db.now(),),
    ).lastrowid
    retired = web.run_page(request, price_run)
    assert retired.status_code == 410 and '该类任务已下线' in retired.body.decode()
    before = web.conn.total_changes
    for compact in (True, False):
        with pytest.raises(service.RequestError) as error:
            service.research_status(web.conn, run_id=price_run, compact=compact)
        assert error.value.status == 410
    assert web.retry_run(request, price_run, csrf=csrf).status_code == 410
    assert web.conn.total_changes == before


def test_failed_followup_report_retries_saved_question(web):
    request, _ = browser_request(web)
    # Captured report with only its task state changed to failed for the UI branch.
    web.conn.execute("UPDATE runs SET status='failed' WHERE id=17")
    web.conn.execute("UPDATE reports SET passed=0,body=json_set(body, '$.facts', json('{}')) WHERE id=11")
    html = web.report_page(request, 11).body.decode()
    assert 'action="/runs/17/retry"' in html
    assert '重新研究</button>' not in html
