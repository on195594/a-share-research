"""Retry the captured Maotai feedback in an isolated store; no worker/model runs."""

import pytest
from bs4 import BeautifulSoup

from a_share_research import companies, db, reading, service
from a_share_research.core.market_data import ProviderTransportError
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


def test_retry_keeps_followup_and_price_kind_and_is_idempotent(web):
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
    price_run = web.conn.execute(
        "INSERT INTO runs(kind, intent, code, request_id, status, created_at, request) "
        "VALUES ('price', 'price', '600519.SH', 'price-failed', 'failed', ?, '{}')",
        (db.now(),),
    ).lastrowid
    retired = web.run_page(request, price_run)
    assert retired.status_code == 410 and '该类任务已下线' in retired.body.decode()
    with pytest.raises(service.RequestError, match='该类任务已下线') as error:
        service.retry_run(web.conn, price_run)
    assert error.value.status == 410


def test_failed_followup_report_retries_saved_question(web):
    request, _ = browser_request(web)
    # Captured report with only its task state changed to failed for the UI branch.
    web.conn.execute("UPDATE runs SET status='failed' WHERE id=17")
    web.conn.execute("UPDATE reports SET passed=0,body=json_set(body, '$.facts', json('{}')) WHERE id=11")
    html = web.report_page(request, 11).body.decode()
    assert 'action="/runs/17/retry"' in html
    assert '重新研究</button>' not in html
