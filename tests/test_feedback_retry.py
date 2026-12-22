"""Retry the captured Maotai feedback in an isolated store; no worker/model runs."""
import json
from datetime import datetime, timedelta

import pytest
from bs4 import BeautifulSoup
from starlette.requests import Request

from a_share_research import api_keys, companies, db, reading, ready_set, research_queries, service
from a_share_research.core.market_data import ProviderTransportError
from support import accounts
from support.continuation import RECORDS, insert_captured_report
from support.policy import bind_empty_ledger
from support.templates import render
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


def test_retired_capital_followup_is_readable_but_cannot_be_requeued(web):
    request, csrf = browser_request(web)
    conn = web.conn
    conn.execute("""UPDATE runs SET intent='capital_followup', status='failed',
                    request=json_object('question', '现金流改善了吗？') WHERE id=17""")
    conn.execute("UPDATE reports SET passed=0,body=json_set(body, '$.facts', json('{}')) WHERE id=11")
    page = web.report_page(request, 11)
    assert page.status_code == 200 and '/runs/17/retry' not in page.body.decode()
    conn.execute('DELETE FROM reports WHERE id=11')
    page = web.run_page(request, 17)
    assert page.status_code == 200 and '/runs/17/retry' not in page.body.decode()
    before = conn.total_changes
    with pytest.raises(service.RequestError, match='已下线') as refused:
        service.retry_run(conn, 17)
    assert refused.value.status == web.retry_run(request, 17, csrf=csrf).status_code == 410
    assert conn.total_changes == before


def test_retry_normalizes_only_the_captured_empty_continuation_question(web):
    from pydantic import ValidationError
    from a_share_research.report import ContinuationRun

    request, csrf = browser_request(web)
    conn = web.conn
    saved, = conn.execute("SELECT request FROM runs WHERE id=53 AND intent='continuation'").fetchone()
    assert json.loads(saved)['question'] == ''
    with pytest.raises(ValidationError, match='question'):
        ContinuationRun.model_validate({'question': ''})
    db.update_run(conn, 53, status='failed')
    response = web.retry_run(request, 53, csrf=csrf)
    assert response.status_code == 303
    retried = service.retry_run(conn, 53)
    assert response.headers['location'] == f'/runs/{retried}'
    row = conn.execute('SELECT intent, request FROM runs WHERE id=?', (retried,)).fetchone()
    assert row['intent'] == 'continuation' and json.loads(row['request']) == {}
    assert conn.execute('SELECT request FROM runs WHERE id=53').fetchone()[0] == saved


def test_retry_rejects_a_conflicting_continuation_question_without_dispatch(web):
    request, csrf = browser_request(web)
    conn = web.conn
    question = '现金流改善了吗？'
    db.update_run(conn, 53, status='failed', request=json.dumps({'question': question}))
    assert service.retry_view(reading.run(conn, 53)) is None
    before = conn.total_changes
    response = web.retry_run(request, 53, csrf=csrf)
    assert response.status_code == 409 and '研究请求' in response.body.decode()
    assert question not in response.body.decode()
    assert conn.total_changes == before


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
    assert conn.execute('SELECT count(*) FROM runs').fetchone()[0] == 0

    monkeypatch.setattr(companies, 'stock_list', lambda: directory)
    confirmed = query | dict(q='688001')
    first = client.post('/research', headers=origin, data=confirmed)
    assert first.status_code == 303
    client.get('/research-library', params={'q': '示例'})
    replay = client.post('/research', headers=origin, data=confirmed)
    assert replay.status_code == 303 and replay.headers['location'] == first.headers['location']
    assert [r[0] for r in conn.execute("SELECT request ->> '$.question' FROM runs")] == [query['question']]


def test_gap_disclosure_and_native_source_navigation():
    record = next(r['report'] for r in RECORDS if r['report']['id'] == 39)
    for query, opened in [(b'scope=1', 'research-scope'), (b'evidence=1', 'evidence')]:
        request = Request({'type': 'http', 'query_string': query})
        html = render('report.html', request=request, report=record, body=record['body'], feedback=None,
                      feedback_label='', replay_of=None, rows={}, price=None, followups=[], comparison={}, market=[], fin=[])
        assert '本报告记录的缺口' in html
        assert f'id="{opened}" tabindex="-1" open' in html
        assert '?scope=1#research-scope' in html and '?evidence=1#evidence' in html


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


def test_search_explains_fallback_and_null_legacy_request_renders(web):
    request, _ = browser_request(web)
    report = web.conn.execute('SELECT run_id FROM reports WHERE id=39').fetchone()
    web.conn.execute("UPDATE runs SET status='failed' WHERE id=?", (report['run_id'],))
    web.conn.execute('UPDATE reports SET passed=0 WHERE id=39')
    old = json.loads(web.conn.execute('SELECT body FROM reports WHERE id=37').fetchone()[0])
    term = old['risks'][0]['text'][:12]
    html = web.research_library(request, q=term, page=1).body.decode()
    assert '最新正式报告' in html and '复核未通过' in html and '当前结果来自最近通过报告' in html
    assert 'id="search-query"' in html  # The current library uses one unified search box.
    # Captured old rows have JSON null, not SQL NULL, in request.
    assert web.report_page(request, 37).status_code == 200


def test_library_search_offers_research_for_unresearched_companies(web, monkeypatch):
    request, _ = browser_request(web)
    # Synthetic directory: one unresearched match, one financial, and one already researched.
    known = dict(web.conn.execute('SELECT company_key AS code, name AS zwjc FROM reports WHERE id=11').fetchone())
    directory = {'688001': {'code': '688001', 'zwjc': '示例新材'}, '688002': {'code': '688002', 'zwjc': '示例证券'},
                 known['code']: known}
    monkeypatch.setattr(companies, 'stock_list', lambda: directory)
    soup = BeautifulSoup(web.research_library(request, q='示例', page=1).body.decode(), 'html.parser')
    assert soup.select_one('nav a[href="/research-library"]').text == '研究'
    assert not soup.select('main a[href="/research"]')
    forms = soup.select('form[action="/research"]')
    assert [f.select_one('input[name="q"]')['value'] for f in forms] == ['688001']
    assert '金融类暂不支持' in soup.get_text()
    # An existing report stays available alongside the optional question.
    html = web.research_library(request, q=known['code'], page=1).body.decode()
    assert 'href="/reports/11"' in html and 'name="question"' in html

    def offline():
        raise ProviderTransportError('down')
    monkeypatch.setattr(companies, 'stock_list', offline)
    assert web.research_library(request, q='示例', page=1).status_code == 200


def test_failed_task_leaves_home_list_once_asked_again_or_stale(web, monkeypatch):
    ids = lambda: [r['id'] for r in reading.active_runs(web.conn)]
    fail = lambda run: web.conn.execute("UPDATE runs SET status='failed' WHERE id=?", (run,))
    # The same company can be requested by its short name and then by its code.
    company = dict(web.conn.execute('SELECT company_key AS code, name AS zwjc FROM reports WHERE id=11').fetchone())
    monkeypatch.setattr(companies, 'stock_list', lambda: {company['code']: company})
    plain = service.request_research(web.conn, 'web-owner', 'plain-failure', company['zwjc'][:2],
                                     form=True, again=True)['run_id']
    fail(plain)
    assert plain in ids()
    service.request_research(web.conn, 'web-owner', 'asked-again', company['code'], form=True, again=True)
    assert plain not in ids()
    # A different question does not answer the failed one.
    question = service.submit(web.conn, '600519', 'question-failure', question='现金流是否一致？')
    fail(question)
    fail(service.submit(web.conn, '600519', 'other-company-question', question='分红是否持续？'))
    assert question in ids()
    # Same question for another company is not a retry either.
    other = service.submit(web.conn, '603606', 'other-company', question='现金流是否一致？')
    assert question in ids() and other in ids()
    web.conn.execute("UPDATE runs SET created_at=? WHERE id=?",
                     ((datetime.now(db.SHANGHAI) - timedelta(days=reading.RECENT_FAILURE_DAYS + 1)).isoformat(timespec='seconds'), question))
    assert question not in ids()


def test_company_page_heads_formal_research_not_feedback(web):
    request, _ = browser_request(web)
    newest = next(r for r in reading.stock_reports(web.conn, '600519.SH') if not r['replay_of'])
    assert newest['id'] == 12 and newest['feedback_text']
    html = web.stock_page(request, '600519.SH').body.decode()
    assert '<a class="btn" href="/reports/11">阅读' in html
    # The feedback report stays reachable and can still be selected explicitly.
    assert '/reports/12' in html and web.stock_page(request, '600519.SH', report=12).status_code == 200


def test_retry_button_names_what_it_retries_and_batch_task_stays_detached(web):
    request, _ = browser_request(web)
    plain = service.submit(web.conn, '600519', 'plain-label')
    web.conn.execute("UPDATE runs SET status='failed', error='失败状态变体' WHERE id=?", (plain,))
    html = web.run_page(request, plain).body.decode()
    assert '重新运行这次研究' in html and '重试原研究问题' not in html and '不回填本批次' not in html
    batch = service.submit(web.conn, '600519', 'batch-7-600519', question='现金流是否一致？')
    web.conn.execute("UPDATE runs SET status='failed', error='失败状态变体' WHERE id=?", (batch,))
    html = web.run_page(request, batch).body.decode()
    assert '重试原研究问题' in html and '不回填本批次' in html
    web.conn.execute("UPDATE runs SET status='failed', request_id='batch-7-600519.SH' WHERE id=17")
    web.conn.execute("UPDATE reports SET passed=0,body=json_set(body, '$.facts', json('{}')) WHERE id=11")
    assert '不回填本批次' in web.report_page(request, 11).body.decode()


def test_historical_report_links_newer_formal_even_when_it_failed(web):
    request, _ = browser_request(web)
    html = web.report_page(request, 37).body.decode()
    assert '正在阅读历史报告' in html and '/reports/39' in html
    assert '正在阅读历史报告' not in web.report_page(request, 39).body.decode()
    web.conn.execute("UPDATE runs SET status='failed' WHERE id=(SELECT run_id FROM reports WHERE id=39)")
    web.conn.execute('UPDATE reports SET passed=0 WHERE id=39')
    assert '最新正式研究（复核未通过）' in web.report_page(request, 37).body.decode()


def test_web_rerun_uses_independent_check_for_unheld_valid_card(server, tmp_path, monkeypatch):
    conn, client, url = server
    origin = {'Origin': url}
    assert client.post('/auth/dev', headers=origin).status_code == 303
    principal = api_keys.authenticate(conn, api_keys.create(conn, 'web-independent-rerun'))
    bind_empty_ledger(conn, principal, tmp_path)
    sha = conn.execute('SELECT opening_evidence FROM account_books').fetchone()[0]
    book = conn, principal, tmp_path / 'account-evidence', sha
    batch = accounts.batch(book, events=[accounts.buy(code='600001', price=10.0)],
                           positions={'600001': 100}, cash='9000')
    assert accounts.submit(book, batch)['status'] == 'posted'

    # The new request must follow the 09:15 completion even when CI runs before market open.
    rerun_at = datetime.now(db.SHANGHAI).replace(hour=10, minute=0, second=0, microsecond=0)
    today = rerun_at.date()
    valid_until = (today + timedelta(days=180)).isoformat()
    body = {'stance_calc': {'action': '等价格', 'price': 50.0, 'valid_until': valid_until}}

    def add_report(code, name, *, intent, hour, identity='{"contract":26}'):
        started = rerun_at.replace(hour=hour)
        finished = started.replace(minute=15)
        monkeypatch.setattr(db, 'now', finished.isoformat)
        run = db.create_run(conn, code, status='done', intent=intent, created_at=started.isoformat())
        db.update_run(conn, run, finished_at=finished.isoformat(), identity=identity)
        ticker = f'{code}.SH' if code.startswith('6') else f'{code}.SZ'
        insert_captured_report(conn, run, ticker, name, '2026-09-30', True, '需要谨慎', body)
        return conn.execute('SELECT id FROM reports WHERE run_id=?', (run,)).fetchone()[0]

    # Non-held ready company (two independent blind cards on the same period).
    add_report('600036', '示例制造', intent='batch_screen', hour=8)
    ready_report_id = add_report('600036', '示例制造', intent='blind_second_check', hour=9)
    # Held company.
    add_report('600001', '示例持仓', intent='batch_screen', hour=8)
    # Non-held company with an unresolved major announcement (card status = '待复核').
    add_report('000002', '示例待复核', intent='batch_screen', hour=8)
    monkeypatch.setattr(db, 'now', rerun_at.isoformat)
    scan_id = conn.execute(
        "INSERT INTO scans(status, requested_at, started_at, finished_at, summary) VALUES ('done', ?, ?, ?, '{}')",
        (db.now(), db.now(), db.now()),
    ).lastrowid
    conn.execute(
        "INSERT INTO scan_events(scan_id, code, doc_key, title, announced, url, kind, severity, detected_at, action) "
        "VALUES (?, '000002.SZ', 'doc-risk', '收到立案告知书', ?, 'https://static.cninfo.com.cn/risk.PDF', 'major_risk', 3, ?, 'queued_review')",
        (scan_id, today.isoformat(), db.now()),
    )

    # 1. /stock/{code}, /reports/{id}, and same-day search notice all switch to independent rerun.
    for path, expected_label in (('/stock/600036', '独立重研'), (f'/reports/{ready_report_id}', '独立重研')):
        soup = BeautifulSoup(client.get(path).text, 'html.parser')
        form = next(f for f in soup.select('form[action="/research"]') if f.select_one('input[name="again"]'))
        assert form.select_one('input[name="independent"]')['value'] == '1'
        assert form.select_one('button').text == expected_label

    monkeypatch.setattr(companies, 'stock_list', lambda: {
        '600036': {'code': '600036', 'zwjc': '示例制造'},
        '600001': {'code': '600001', 'zwjc': '示例持仓'},
        '000002': {'code': '000002', 'zwjc': '示例待复核'},
    })
    lib = BeautifulSoup(client.get('/research-library', params={'q': '600036'}).text, 'html.parser')
    ask_args = {k: lib.select_one(f'form[action="/research"] input[name="{k}"]')['value'] for k in ('csrf', 'request_id')}
    notice = BeautifulSoup(client.post('/research', headers=origin, data=ask_args | {'q': '600036'}).text, 'html.parser')
    again_form = next(f for f in notice.select('form[action="/research"]') if f.select_one('input[name="again"]'))
    assert again_form.select_one('input[name="independent"]')['value'] == '1'
    assert again_form.select_one('button').text == '仍要独立重研'

    # Submit & replay the same request_id; resulting report keeps '已独立二检'.
    payload = {inp['name']: inp['value'] for inp in again_form.select('input[name]')}
    first = client.post('/research', headers=origin, data=payload)
    replay = client.post('/research', headers=origin, data=payload)
    assert first.status_code == replay.status_code == 303
    assert first.headers['location'] == replay.headers['location']
    run_id = int(first.headers['location'].split('/')[-1])
    row = conn.execute('SELECT intent, request FROM runs WHERE id=?', (run_id,)).fetchone()
    assert row['intent'] == 'blind_second_check' and json.loads(row['request']) == {}
    finished = rerun_at + timedelta(minutes=15)
    monkeypatch.setattr(db, 'now', finished.isoformat)
    db.update_run(conn, run_id, status='done', finished_at=db.now(), identity='{"contract":26}')
    insert_captured_report(conn, run_id, '600036.SH', '示例制造', '2026-09-30', True, '需要谨慎', body)
    card = research_queries.card_or_none(conn, '600036')
    assert ready_set.period_evidence(conn, card, today).status == '已独立二检'

    # 2. Control: held company and pending-review card keep ordinary continuation.
    for code in ('600001', '000002'):
        soup = BeautifulSoup(client.get(f'/stock/{code}').text, 'html.parser')
        form = next(f for f in soup.select('form[action="/research"]') if f.select_one('input[name="again"]'))
        assert form.select_one('input[name="independent"]') is None
        assert form.select_one('button').text == '重新研究'
        data = {inp['name']: inp['value'] for inp in form.select('input[name]')}
        resp = client.post('/research', headers=origin, data=data)
        assert resp.status_code == 303
        next_run = int(resp.headers['location'].split('/')[-1])
        assert conn.execute('SELECT intent FROM runs WHERE id=?', (next_run,)).fetchone()[0] == 'continuation'
