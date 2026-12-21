"""Reading UI checks on captured financial periods and observed browser text.

Condition-only cases exercise template branches, not invented research results.
"""
import json
import re
from decimal import Decimal
from http.cookies import SimpleCookie
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from markupsafe import Markup, escape

from a_share_research import api_keys, db, research_queries, service, template_filters
from a_share_research.oauth_store import token_hash
from a_share_research.policy import registry
from a_share_research.report import BatchScreenRun, BlindSecondCheckRun, DiscoveryScreenRun, UserQuestionRun
from support import accounts
from support.batches import LARGE_RULE, groups
from support.continuation import insert_captured_report
from support.delivery import FAILURE, saved
from support.policy import bind_empty_ledger, scoped_parameters
from support.scans import enqueue_scan
from support.templates import ENV, TEMPLATES, render
from support.web import page_request

ROOT = Path(__file__).resolve().parents[1]
MACROS = ENV.get_template('_macros.html').module


def test_current_session_follows_login_and_logout_within_a_request(web):
    request = page_request('/', cookie='session=unknown')
    assert web.current_session(request) is None

    logged_in = web.auth.start_session(request)
    token = SimpleCookie(logged_in.headers['set-cookie'])['session'].value
    session = web.current_session(request)
    assert session == token_hash(token)
    assert web.current_session(page_request('/', cookie='session=unknown')) is None

    next_request = page_request('/', cookie=f'session={token}')
    assert web.current_session(next_request) == session
    assert web.auth.logout(next_request, csrf=web.csrf_token(session)).status_code == 303
    assert web.current_session(next_request) is None
    assert web.current_session(page_request('/', cookie=f'session={token}')) is None


def test_session_expires_with_its_device(web, monkeypatch):
    from types import SimpleNamespace

    from a_share_research import web_auth

    # Move the clock over the device deadline within this same request.
    request = page_request('/')
    web.auth.start_session(request)
    session = web.current_session(request)
    monkeypatch.setattr(web_auth, 'DEVICE_SECONDS', 1)
    now = web_auth.time.time()
    monkeypatch.setattr(web_auth, 'time', SimpleNamespace(time=lambda: now))
    response = web.auth.remember_device(request, csrf=web.csrf_token(session), return_path='/')
    assert response.status_code == 303 and web.current_session(request) == session
    now += 1
    assert web.current_session(request) is None


def run_progress(web, run_id):
    request = page_request(f'/runs/{run_id}')
    web.auth.start_session(request)
    response = web.run_page(request, run_id)
    assert response.status_code == 200
    html = response.body.decode()
    return html, re.search(r'data-refresh="4" data-key="([^"]+)"', html).group(1)


def test_research_queue_reports_scan_and_batch_blockers_without_counting_legacy_runs(web):
    conn = web.conn
    conn.execute("INSERT INTO runs(kind, intent, code, request_id, status, created_at, request) "
                 "VALUES ('price', 'price', '603606.SH', 'price-ahead', 'running', ?, '{}')", (db.now(),))
    research = service.submit(conn, '603606', 'queued-research')
    html, idle_key = run_progress(web, research)
    assert '同一队列前面还有' not in html and idle_key.endswith('|0|scan:0,batch:0')

    scan = enqueue_scan(conn)
    batch = service.create_batch(conn, 'queue-status-test', created_at='2026-11-30T12:00:00+08:00')
    assert run_progress(web, research)[1] == idle_key
    conn.execute("UPDATE scans SET status='running' WHERE id=?", (scan,))
    html, scan_key = run_progress(web, research)
    assert '当前有披露扫描正在执行' in html and scan_key.endswith('|0|scan:1,batch:0')
    conn.execute("UPDATE scans SET status='done' WHERE id=?", (scan,))
    conn.execute("UPDATE batches SET status='screening' WHERE id=?", (batch,))
    html, batch_key = run_progress(web, research)
    assert '当前有候选初筛正在执行' in html and batch_key.endswith('|0|scan:0,batch:1')
    assert '当前有披露扫描正在执行' not in html
    conn.execute("UPDATE batches SET status='frozen' WHERE id=?", (batch,))
    html, cleared_key = run_progress(web, research)
    assert '当前有候选初筛正在执行' not in html and cleared_key == idle_key


@pytest.mark.parametrize('source_kind', ['base', 'supplement'])
@pytest.mark.parametrize('page_state', ['recorded', 'missing'])
def test_report_scope_distinguishes_unrecorded_pages_and_keeps_source_links(web, owner_request, source_kind, page_state):
    body = json.loads(web.conn.execute("SELECT body FROM reports WHERE id=37").fetchone()[0])
    source = body if source_kind == 'base' else next(iter(body['sources'].values()))
    pages = source['pages']
    assert pages
    if page_state == 'missing':
        source.pop('pages')
        body['problems'] = FAILURE['problems']
        web.conn.execute("UPDATE reports SET body=? WHERE id=37", (json.dumps(body),))
    changes = web.conn.total_changes
    response = web.report_page(owner_request('/reports/37'), 37)
    assert response.status_code == 200 and web.conn.total_changes == changes
    scope = BeautifulSoup(response.body, 'html.parser').select_one('#research-scope')
    link = scope.find('a', href=source['document']['url'], string=source['document']['title'])
    assert link is not None
    expected = '已读取页码：' + '、'.join(map(str, pages)) if page_state == 'recorded' else '未记录已读页码'
    assert expected in link.find_parent('p').get_text()
    if page_state == 'missing':
        assert FAILURE['problems'][0]['problem'] in scope.get_text()


def test_table_only_report_keeps_the_original_table_without_a_synthetic_series(web, owner_request):
    response = web.report_page(owner_request('/reports/37'), 37)
    page = BeautifulSoup(response.body, 'html.parser')
    assert '营业总收入' in page.select_one('#data').get_text()
    assert '未记录经营序列' in page.select_one('#series').get_text()
    assert not page.select('.vitals')
    assert '最新一期同比' in page.get_text()


def test_financial_periods_preserve_source_dates_and_explain_coverage():
    # End dates captured from the 002648 three statements.
    periods = (
        '2021-12-31', '2022-03-31', '2022-06-30', '2022-09-30',
        '2022-12-31', '2023-03-31', '2023-06-30', '2023-09-30',
        '2023-12-31', '2024-03-31', '2024-06-30', '2024-09-30',
        '2024-12-31', '2025-03-31', '2025-06-30', '2025-09-30',
        '2025-12-31', '2026-03-31', '2026-06-30', '2026-09-30',
    )
    for period in periods:
        html = str(MACROS.financial_period(period))
        assert period in html
        label = {'03-31': '一季度', '06-30': '上半年', '09-30': '前三季度', '12-31': '全年'}[period[5:]]
        assert label in html
    template = (TEMPLATES / 'report.html').read_text()
    assert '年初至报告期末累计值' in template
    assert '资产负债为期末时点值' in template


def test_financial_table_keeps_comparable_periods_after_preceding_periods_expand():
    from support.financials import CAPTURES, frames
    from support.valuation import RECORD

    from a_share_research.material import financial_table
    fin = {k: frame[frame.end_date <= '2026-09-30'] for k, frame in frames(CAPTURES['000858']).items()}
    rendered = render('report.html', report=RECORD | {'passed': True}, body={}, rows={}, comparison=None,
                      fin=financial_table(fin, {}))
    html = str(BeautifulSoup(rendered, 'html.parser').select_one('#data'))
    assert all(period in html for period in ('2024-12-31', '2025-09-30', '2025-12-31', '2026-09-30'))
    assert '更正版本待核对' in html


def test_batch_navigation_only_links_to_present_focusable_sections():
    batch = {'id': 1, 'status': 'frozen', 'created_at': '2026-10-23', 'rule': {'version': 'screen-v1.6'},
             'groups': {'L5': {'seats': 5, 'codes': []}}, 'h1_meta': None, 'universe': None}
    html = ENV.get_template('batch.html').render(batch=batch, results=None, pools=[], names={},
                                                 performance=None, csrf='', frozen_by={})
    nav = str(BeautifulSoup(html, 'html.parser').select_one('#batch-sections'))
    assert 'href="#selected"' in nav
    assert 'href="#returns"' not in nav


def test_candidate_factor_periods_and_base_from_frozen_batch():
    captured = json.loads((ROOT / 'tests/data/batch-factor-labels.json').read_text())
    batch_tpl = ENV.get_template('batch.html')
    batch = captured | {'id': 1, 'status': 'frozen', 'created_at': '2026-10-23',
                        'rule': {'version': 'screen-v1.6'}, 'groups': {}, 'h1_meta': None, 'universe': None}
    for raw in captured['rows']:
        row = {'score': 0, **raw}
        pool = dict(candidates=[row], prefix='', label='', selected=None, ranking=None, universe=None,
                    mechanical_codes=[], description='', overview=None, sparks={}, market_strip=None,
                    mechanical_label='', mechanical_short='')
        html = batch_tpl.render(batch=batch, results=None, pools=[pool], names={}, performance=None,
                                mechanical=True, csrf='', frozen_by={})
        assert html.count('2023–2025') == 2
        assert '2022→2025' in html and '初筛日 <span class="date">2026-10-23</span>' in html
        expected = ('1.82', '+31.7%', '282.13') if row['code'] == '300750.SZ' else ('1.30', '+163.7%', '2.50')
        assert f'>{expected[0]}</dd>' in html and f'>{expected[1]}</dd>' in html
        assert f'基数 {expected[2]} 亿' in html
        for missing in ('years', 'profit_dedt'):
            legacy = {key: value for key, value in row.items() if key != missing}
            pool_legacy = pool | {'candidates': [legacy]}
            html = batch_tpl.render(batch=batch, results=None, pools=[pool_legacy], names={}, performance=None,
                                    mechanical=True, csrf='', frozen_by={})
            assert '2023–2025' not in html and '2022→2025' not in html and '基数' not in html
            assert f'>{expected[0]}</dd>' in html and f'>{expected[1]}</dd>' in html
    template = (TEMPLATES / '_batch_pool.html').read_text()
    assert '经营现金流合计 ÷ 合并净利润合计' in template
    assert '扣非净利润的 3 年复合增速' in template
    assert 'PE（TTM，归母口径）' in template


def test_history_shows_observed_question_without_inferring_a_parent():
    html = str(MACROS.research_context('什么价格区间可以买入', None, None))
    assert '研究问题：什么价格区间可以买入' in html
    assert '未关联原报告' in html
    assert '查看原报告' not in html
    assert str(MACROS.research_context(None, None, None)).strip() == ''
    assert '未记录研究问题' in str(MACROS.research_context(None, 34, None))


def test_long_question_is_discoverable_without_losing_text():
    # Reuse a real captured disclosure excerpt, without making a research call.
    from support.reports import MATERIAL
    text = '\n'.join(MATERIAL.pages.values())
    assert len(text) > 100
    html = str(MACROS.research_context(text, None, None))
    assert text in html


def test_context_queries_execute_against_current_schema_without_writing_research(tmp_path):
    from a_share_research import db, reading
    from support.continuation import load

    conn = db.migrate_database(tmp_path / 'reading.db')
    load(conn)
    before = conn.total_changes
    for rows in (reading.followups(conn, '603606.SH', 37), reading.stock_reports(conn, '603606.SH')):
        assert rows
        assert all({'question', 'feedback_text'} <= set(row.keys()) for row in rows)
    assert conn.total_changes == before
    conn.close()


def test_candidate_matrix_links_flags_to_details():
    captured = json.loads((ROOT / 'tests/data/batch-candidate-matrix.json').read_text())
    batch = {'id': 1, 'status': 'frozen', 'created_at': '2026-10-23',
             'rule': {'version': 'screen-v1.1'}, 'groups': {}, 'h1_meta': None, 'universe': None}
    pool = dict(candidates=captured['rows'], prefix='', label='', selected={'codes': captured['l5']},
                mechanical_codes=captured['q5'], description='', overview=None, sparks={}, market_strip=None,
                mechanical_label='机械前五', mechanical_short='前五', ranking=None, universe=None)
    html = ENV.get_template('batch.html').render(
        batch=batch, results=None, pools=[pool], names={r['code']: r['name'] for r in captured['rows']},
        performance=None, mechanical=False, csrf='', frozen_by={})
    flagged = next(r for r in captured['rows'] if r.get('drawdown'))
    assert f'href="#cand-{flagged["code"]}"' in html and '60日跌超30%' in html


def test_research_library_shows_all_verdicts_once_and_home_keeps_coverage_reminders(web, owner_request, monkeypatch):
    from a_share_research import companies

    # Change one verdict in the isolated captured set so only this company qualifies.
    web.conn.execute("UPDATE reports SET verdict='值得继续研究' WHERE id=39")
    monkeypatch.setattr(companies, 'due_report', lambda today: ('2026-09-30', '2026 年三季报'))
    home = web.home(owner_request('/')).body.decode()
    assert '值得继续研究' not in home and 'id="card-' not in home
    assert home.count('未覆盖 2026 年三季报') == 1 and 'id="attention"' in home

    page = web.research_library(owner_request('/research-library'))
    html = page.body.decode()
    assert len(page.context['rows']) > 1
    assert BeautifulSoup(html, 'html.parser').get_text().count('值得继续研究') == 1 and 'id="card-' not in html
    assert 'href="/reports/39"' in html and 'id="attention"' not in html
    assert '暂不值得' in html or '需要谨慎' in html

    web.conn.execute("DELETE FROM reports")
    html = web.research_library(owner_request('/research-library')).body.decode()
    assert '还没有可查的研究记录' in html and '值得继续研究' not in html


def test_contextual_followup_preserves_risk_identity_and_escapes_source():
    from support.continuation import BODY
    risk = BODY[39]['risks'][0]
    macro = ENV.get_template('_macros.html').module
    html = macro.items([risk], {}, '风险', section='risks', followup=True)
    assert 'data-followup-location="risks[0]"' in html and 'href="#more"' in html
    assert 'data-followup-location' not in macro.items([risk], {}, '风险', section='risks')
    # Marked text-only hostile variant; no model or investment output is generated.
    hostile = dict(risk, text='"<script>alert(1)</script>')
    safe = macro.items([hostile], {}, '风险', section='risks', followup=True)
    assert '<script>' not in safe and '&lt;script&gt;' in safe


def test_report_page_exposes_prior_status(web):
    from a_share_research import reading
    from support.continuation import BODY
    # Exercise the prior-status field with a marked variant of the captured continuation.
    entry = {'ref': 'risks[0]', 'status': '仍存在', 'text': '风险条件仍在。', 'cites': BODY[39]['risks'][0]['cites']}
    body = BODY[39] | {'prior_status': [entry]}
    web.conn.execute("UPDATE reports SET body=? WHERE id=39", (json.dumps(body),))
    prior = reading.prior_agenda(web.conn, body)
    expected = reading.comparison(web.conn, reading.report(web.conn, 39))
    request = page_request('/reports/39')
    web.auth.start_session(request)
    response = web.report_page(request, 39)
    assert response.status_code == 200
    assert response.context['comparison'] == expected and response.context['prior_agenda'] == prior
    html = response.body.decode()
    assert entry['text'] in html and prior[0]['previous'] in html
    assert '<h2>与上次研究对照</h2>' in html


@pytest.mark.parametrize(('intent', 'title'), [('user_question', '你的问题'), ('discovery_screen', '研究问题')])
def test_report_page_titles_question_by_run_intent(web, intent, title):
    # An intent-only variant retains the full captured prior, including its old question_added marker.
    web.conn.execute("UPDATE runs SET intent=? WHERE id=(SELECT run_id FROM reports WHERE id=39)", (intent,))
    request = page_request('/reports/39')
    web.auth.start_session(request)
    response = web.report_page(request, 39)
    assert response.status_code == 200 and f'<h2>{title}</h2>' in response.body.decode()


def test_stock_page_renders_disclosure_checks_and_recovers(reading_server, monkeypatch):
    server = reading_server
    from support.scans import replay_disclosure as disclosure_replay
    from support.scans import run_scan

    from a_share_research import web

    conn, client, url, *_ = server
    code, body, source = disclosure_replay(conn)
    monkeypatch.setattr(web, 'current_session', lambda request: 'offline-owner')
    before = client.get(url + f'/stock/{code}')
    assert before.status_code == 200
    assert 'data-disclosure-' not in before.text
    run_scan(conn, source)
    response = client.get(url + f'/stock/{code}')
    assert response.status_code == 200
    html = response.text
    assert body['checkpoints'][0]['text'] in html and '偏离（低于）' in html
    assert '后续加仓条件' in html and '未达到' in html

    class Failure(type(source)):
        def disclosures(self, code, periods):
            raise RuntimeError('变体：取数失败 <script>')
    failed = run_scan(conn, Failure(source.items))
    page = client.get(url + f'/stock/{code}.SH')
    assert page.status_code == 200 and '披露机械核对未完成' in page.text
    assert '变体：取数失败 &lt;script&gt;' in page.text and f'扫描 #{failed["id"]}' in page.text
    run_scan(conn, source)
    assert '披露机械核对未完成' not in client.get(url + f'/stock/{code}.SH').text
    class Conflict(type(source)):
        def disclosures(self, code, periods):
            raw = super().disclosures(code, periods)
            # Explicit bound-doubling variant of the captured forecast.
            raw['forecast'][0]['net_profit_min'] *= 2
            raw['forecast'][0]['net_profit_max'] *= 2
            return raw
    run_scan(conn, Conflict(source.items))
    page = client.get(url + f'/stock/{code}.SH')
    assert '同一披露版本内容冲突' in page.text and '观测值 无可判数值' in page.text


def test_library_groups_matches_and_keeps_a_failed_review_separate(web, owner_request):
    from urllib.parse import urlsplit

    # This archived failure predates the optional facts block.
    run, failed = saved(web.conn, passed=False)
    before = web.conn.total_changes
    response = web.research_library(owner_request('/research-library'), q='东方电缆 现金流', page=1)
    listing = BeautifulSoup(response.body, 'html.parser')
    assert len(listing.select('main a[href="/stock/603606"]')) == 1
    assert len(listing.select('main a[href="/reports/39"]')) == 1
    assert len(listing.select(f'main a[href="/reports/{failed}"]')) == 1
    matches = listing.select('a.hit-excerpt')
    assert len(matches) == 4 and all('现金流' in link.mark.text for link in matches)
    target = urlsplit(matches[0]['href'])
    assert target.path == '/reports/39'
    report = web.report_page(owner_request(target.path, query=target.query), 39)
    page = BeautifulSoup(report.body, 'html.parser')
    assert page.select_one(f'#{target.fragment} details.source[open]')
    assert page.select_one(f'#summary a[href="/reports/{failed}"]')

    response = web.report_page(owner_request(f'/reports/{failed}'), failed)
    assert response.status_code == 200
    failure = BeautifulSoup(response.body, 'html.parser')
    assert '上次通过复核' in failure.select_one('#summary a[href="/reports/39"]').text
    assert not failure.select('.conclusion, .decision-change, #stance, #valuation, #business, #risks')
    assert FAILURE['problems'][0]['problem'] in failure.select_one('#research-scope').text
    assert failure.select_one(f'form[action="/runs/{run}/retry"]')
    assert web.conn.total_changes == before


def test_research_library_missing_verdict_keeps_clickable_report_text():
    from support.templates import render
    report = {'id': 7, 'code': '600519.SH', 'name': '贵州茅台', 'passed': 1, 'verdict': None,
              'created_at': '2026-11-22T10:00:00+08:00', 'coverage': '2026-09-30', 'own': 1, 'from_batch': 0}
    found = render('research_library.html', q='茅台', page=1, companies=[report], hits=[], error='',
                   scope_company=None, more=False, previous_url='/research-library', next_url='/research-library')
    table = render('research_library.html', q='', page=1, gaps=[], rows=[dict(
        code='600519', name='贵州茅台', held=False, report=report, close=None, close_date=None,
        threshold=None, distance=None, blocker=None, group='far', watch=None, ready=False)])
    for html in (found, table):
        link = BeautifulSoup(html, 'html.parser').select_one('a[href="/reports/7"]')
        assert link and link.get_text(' ', strip=True) == '查看报告 2026-11-22' and 'flag' not in link['class']


def test_remember_device_control_is_on_connections(reading_server):
    _, client, url, *_ = reading_server
    client.post('/auth/dev', headers={'Origin': url}, follow_redirects=False)
    home = client.get(url + '/')
    assert home.status_code == 200 and '记住此设备 30 天' not in home.text
    conn_page = client.get(url + '/connections')
    assert conn_page.status_code == 200 and '记住此设备 30 天' in conn_page.text


def test_frozen_batch_links_reports_by_name_but_not_deleted_runs(reading_server):
    conn, client, url, *_ = reading_server
    client.post('/auth/dev', headers={'Origin': url}, follow_redirects=False)
    captured = json.loads((ROOT / 'tests/data/batch-candidate-matrix.json').read_text())
    passed, unreviewed, failed = captured['rows'][:3]
    # Missing verdict and deleted failed run are variants of the captured batch rows.
    unreviewed['verdict'] = None
    failed.update(run_id=999999, report_id=None, verdict=None, research_status='failed', research_error='模型超时')
    rule = LARGE_RULE | {'version': 'screen-v1.3', 'small': {'picks': 3}}
    tracked = groups([passed, unreviewed, failed], l5=[], sq3=[passed['code']])
    # v1.3 retained the complete small-cap candidate list on its scored SQ3 group.
    tracked['SQ3']['candidates'] = [passed, unreviewed]
    historical = json.loads((ROOT / 'tests/data/hypotheses_v3.json').read_text())['batch']['selection']['ranking']
    cursor = conn.execute(
        "INSERT INTO batches (status, as_of, rule, groups, h1_meta, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ('frozen', '20261101', json.dumps(rule), json.dumps(tracked),
         json.dumps(historical), '2026-11-01T10:00:00+08:00', '2026-11-01T10:00:00+08:00'),
    )
    response = client.get(f'/batches/{cursor.lastrowid}')
    assert response.status_code == 200
    page = BeautifulSoup(response.text, 'html.parser')
    assert page.select_one('#small-candidates').get_text() == '候选 2 家'
    assert page.select_one('a[href="#comparison"]')
    assert [code.get_text() for code in page.select('#comparison ~ ol .code')] == historical['order']
    for row, label in ((passed, passed['verdict']), (unreviewed, '复核未通过')):
        assert page.find('a', href=f"/reports/{row['report_id']}", string=f"{row['name']}：{label}")
    assert '模型超时' in page.get_text() and not page.find('a', href='/runs/999999')


def test_mechanical_batch_page_shows_candidates_without_research_failures(web, monkeypatch):
    from a_share_research import batches, service

    monkeypatch.setattr(web, 'current_session', lambda request: 'offline-owner')
    ident = service.create_batch(web.conn, 'mechanical-page')
    captured = json.loads((ROOT / 'tests/data/batch-candidate-matrix.json').read_text())
    row = dict(captured['rows'][0])
    for field in ('report_id', 'verdict', 'research_status'):
        del row[field]
    prices = json.loads((ROOT / 'tests/data/screen-prices.json').read_text())
    web.conn.execute(
        "UPDATE batches SET status='tracking',groups=?,entry=?,marks=? WHERE id=?",
        (json.dumps(groups([row], small=[])), json.dumps(prices['entry']),
         json.dumps({'latest': prices['mark']}), ident))
    html = web.batch_page(page_request(f'/batches/{ident}'), ident).body.decode()
    for label in (batches.NEW_RULE['version'], row['name'], '大市值候选 Q20', '小市值候选 S10', '年度基线净值', '中证800全收益'):
        assert label in html
    assert 'Q5' not in html and 'SQ3' not in html
    values = batches.returns(batches.load(web.conn.execute('SELECT * FROM batches WHERE id=?', (ident,)).fetchone()))['values']
    for key in ('Q20', 'H00906.CSI'):
        assert f'{1 + values[key]:.4f}' in html
    assert '未通过复核或研究失败' not in html and '选定公司各自表现' not in html and '/freeze' not in html


def test_batch_hints_link_to_methods_and_count_cyclical_seats(reading_server):
    from a_share_research import batches, service

    conn, client, url, *_ = reading_server
    client.post('/auth/dev', headers={'Origin': url}, follow_redirects=False)
    batch_id = service.create_batch(conn, 'candidate-hints')
    row = dict(code='600001.SH', name='甲公司', industry='煤炭', pe=8, roe=5, cash=0.4, growth=0.6,
               score=0.6, cash_pct=0.33, roe_pct=0.4, growth_pct=0.6, pe_pct=0.8, small_group=True,
               group_size=2, cycle_peak=True, windfall={'min_growth': 0.5, 'max_pe': 10},
               return_60d=-0.33, drawdown=True)
    second = row | dict(code='600002.SH', name='乙公司', industry='钢铁', cash_pct=0.34, cycle_peak=False)
    universe = dict(funnel={}, rows=[], research_gaps=['600002.SH：提交失败'])
    conn.execute("UPDATE batches SET status='frozen',groups=?,universe=? WHERE id=?",
                 (json.dumps(groups([row], small=[second])), json.dumps(universe), batch_id))
    html = client.get(f'/batches/{batch_id}').text
    assert '候选盲研究提交缺口' in html and '600002.SH：提交失败' in html
    assert '周期行业 1/20 席' in html and '周期行业 1/10 席' in html
    assert '行业样本少，按全池分位（2 家）' in html
    assert html.count('href="/methods/cyclical-earnings-normalization"') == 3
    assert html.count('href="/methods/earnings-quality-and-cash-conversion"') == 1
    assert html.count('href="/methods/price-implied-expectations-analysis"') == 2
    # A frozen v1.4 row has no peak flag and used its original industry percentiles.
    historic_rule = {k: v for k, v in batches.NEW_RULE.items() if k != 'cyclical_industries'}
    historic_row = {k: v for k, v in row.items() if k != 'cycle_peak'}
    conn.execute("UPDATE batches SET rule=?,groups=?,universe=NULL WHERE id=?",
                 (json.dumps(historic_rule | {'version': 'screen-v1.4'}), json.dumps(groups([historic_row], small=[])), batch_id))
    html = client.get(f'/batches/{batch_id}').text
    assert '周期行业 1/20 席' in html and '周期行业 0/10 席' in html
    assert '行业样本少（2 家）' in html and '按全池分位' not in html and '周期高位' not in html
    # Single-pool batches (e.g. screen-v1.1) show 20-seat cyclical count and omit missing frozen coverage.
    conn.execute("UPDATE batches SET rule=?,groups=?,coverage=NULL,frozen_at='2026-10-01T10:00:00+08:00' WHERE id=?",
                 (json.dumps(LARGE_RULE), json.dumps(groups([row], l5=[])), batch_id))
    html = client.get(f'/batches/{batch_id}').text
    assert '周期行业 1/20 席' in html and '周期行业 0/10 席' not in html and '小市值组' not in html
    assert '近 90 日卖方覆盖' not in html
    conn.execute("UPDATE batches SET coverage='{}' WHERE id=?", (batch_id,))
    html = client.get(f'/batches/{batch_id}').text
    assert '本批冻结时未记录' in html and '尚未记录（冻结时保存）' not in html
    conn.execute("UPDATE batches SET status='failed', error='上游超时' WHERE id=?", (batch_id,))
    failed_html = client.get(f'/batches/{batch_id}').text
    assert '失败：上游超时' in failed_html and '没有完成：' not in failed_html


def test_method_page_requires_login_and_serves_reviewed_cards(reading_server, monkeypatch):
    from a_share_research.research_tools import method_cards

    _, client, url, *_ = reading_server
    root = ROOT / 'method-cards'
    monkeypatch.setenv('METHOD_CARDS_DIR', str(root))
    cards = method_cards(root)
    path = '/methods/cyclical-earnings-normalization'
    login = client.get(path, follow_redirects=False)
    assert login.status_code == 303 and login.headers['location'] == '/login'
    client.post('/auth/dev', headers={'Origin': url}, follow_redirects=False)
    for card in cards:
        page = client.get(f'/methods/{card["card"]}')
        assert page.status_code == 200 and f'<h1>{card["title"]}</h1>' in page.text
        assert str(escape(card['method']['text'].splitlines()[0])) in page.text
        assert all(f'href="{source}"' in page.text for source in card['source_urls'])
    assert client.get('/methods/unknown-slug').status_code == 404


def test_report_wait_price_is_shown_once_and_validity_is_escaped():
    from support.templates import render
    from support.valuation import RECORD

    body = dict(stance=dict(action='等价格', text='', cites=[]),
                stance_calc=dict(action='等价格', price=123.45, valid_until='2026-12-31<script>x</script>'))

    def header():
        html = render('report.html', report=RECORD | {'passed': True}, body=body, rows={}, comparison=None)
        return BeautifulSoup(html, 'html.parser').select_one('#summary')

    single = header()
    assert not single.select('script') and '&lt;script&gt;x&lt;/script&gt;' in str(single)
    assert '期望回报门槛价 123.45 元，有效至 2026-12-31<script>x</script>' in single.get_text()
    body['stance_calc']['valid_until'] = '2026-12-31'
    body['valuation_calc'] = dict(rule='valuation-v1', close=125)
    paired = header()
    assert '（有效至 2026-12-31）' in paired.get_text()
    assert '门槛价' not in paired.select_one('.stance-action').get_text()
    assert paired.get_text().count('123.45') == 1 and '123.45' in paired.select_one('dl').get_text()


def test_model_usage_uses_request_start_instead_of_receipt_or_queue_month(scan_db):
    from a_share_research import db, reading

    run = db.create_run(scan_db, '600519.SH', status='running')
    key = scan_db.execute("INSERT INTO api_keys(name,token_hash,created_at) VALUES('usage','timing','now')").lastrowid
    start = {'request_started_at': '2026-10-31T15:59:59Z'}
    after = {'request_started_at': '2026-10-31T16:00:00Z'}
    db.log_call(scan_db, run, 'author', identity=start, seconds=2)
    db.log_call(scan_db, run, 'classify', identity=after, seconds=1)
    scan_db.execute("UPDATE calls SET created_at='2026-11-01T00:00:02+08:00' WHERE run_id=?", (run,))
    scan_db.execute("INSERT INTO capital_decision_tasks (request_id,created_by,created_at,status,calls) "
                    "VALUES ('timing',?,'2026-10-31T23:58:00+08:00','failed',?)",
                    (key, json.dumps([{'identity': after, 'seconds': 4}])))
    nov, oct_ = reading.model_usage(scan_db)['months']
    assert nov['month'] == '2026-11' and nov['purposes']['capital']['seconds'] == 4
    assert nov['purposes']['research']['seconds'] == 1
    assert oct_['month'] == '2026-10' and oct_['total']['seconds'] == 2


def test_report_and_usage_pages_total_model_requests_by_month(web, owner_request):
    from a_share_research import db
    run_id, month = web.conn.execute("SELECT run_id, substr(created_at, 1, 7) FROM reports WHERE id=37").fetchone()
    web.conn.execute("DELETE FROM calls WHERE run_id=?", (run_id,))
    # pi usage shape from agent-runner/calls.ts; a failed request without usage still counts as a call.
    usage = {'input': 120000, 'output': 8000, 'cacheRead': 300000, 'cacheWrite': 0, 'totalTokens': 428000,
             'cost': {'input': 0, 'output': 0, 'cacheRead': 0, 'cacheWrite': 0, 'total': 0}}
    db.log_call(web.conn, run_id, 'explore', usage=usage, seconds=90.0)
    db.log_call(web.conn, run_id, 'review', usage=usage, seconds=30.0)
    db.log_call(web.conn, run_id, 'review', seconds=5.0, error='timeout')
    web.conn.execute("UPDATE calls SET created_at=? WHERE run_id=?", (f'{month}-15T21:00:00+08:00', run_id))
    key = web.conn.execute("INSERT INTO api_keys(name,token_hash,created_at) VALUES('cap','usage-test','now')").lastrowid
    web.conn.execute("INSERT INTO capital_decision_tasks (request_id, created_by, created_at, status, calls) "
                     "VALUES ('usage-test', ?, ?, 'done', ?)",
                     (key, f'{month}-16T15:10:00+08:00',
                      json.dumps([{'step': 'decide', 'seconds': 60.0, 'usage': usage | {'cost': {'total': 0.5}}}])))
    web.conn.execute(
        "INSERT INTO scans (status, requested_at, started_at, finished_at, summary) VALUES ('done', ?, ?, ?, ?)",
        (f'{month}-16T20:37:00+08:00', f'{month}-16T20:37:01+08:00', f'{month}-16T20:37:20+08:00',
         json.dumps({'label_calls': [
             {'created_at': f'{month}-16T20:37:10+08:00', 'step': 'announcement_label', 'seconds': 30.0,
              'usage': {'input': 60000, 'output': 4000, 'cacheRead': 100000, 'cost': {'total': 0.25}}},
             {'created_at': f'{month}-16T20:37:18+08:00', 'step': 'announcement_label', 'seconds': 5.0,
              'usage': None, 'error_kind': 'timeout'},
         ]})),
    )

    page = BeautifulSoup(web.report_page(owner_request('/reports/37'), 37).body, 'html.parser')
    line = page.select_one('.report-usage').get_text(' ', strip=True)
    assert '模型调用 3 次' in line and '模型耗时 2.1 分' in line
    assert '输入 240,000 / 输出 16,000 / 缓存读取 600,000 token' in line

    view = web.reading.model_usage(web.conn)
    first = next(m for m in view['months'] if m['month'] == month)
    research = first['purposes']['research']
    assert (research['runs'], research['calls'], research['input']) == (1, 3, 240000)
    assert (first['purposes']['capital']['runs'], first['purposes']['capital']['calls']) == (1, 1)
    assert (first['purposes']['announcement_label']['runs'],
            first['purposes']['announcement_label']['calls'],
            first['purposes']['announcement_label']['input'],
            first['purposes']['announcement_label']['cost']) == (1, 2, 60000, 0.25)
    assert view['priced'] is True
    assert (first['total']['runs'], first['total']['calls'], first['total']['cost']) == (3, 6, 0.75)
    passed_reports, = web.conn.execute(
        "SELECT count(*) FROM reports r JOIN runs u ON u.id=r.run_id "
        "WHERE substr(r.created_at, 1, 7)=? AND r.passed=1 AND u.status='done' AND u.replay_of IS NULL",
        (month,),
    ).fetchone()
    assert first['reports'] == passed_reports
    html = web.model_usage(owner_request('/usage'))
    assert html.status_code == 200
    text = BeautifulSoup(html.body, 'html.parser').get_text(' ', strip=True)
    assert month in text and '研究' in text and '公告标题标注' in text and '0.75' in text
    assert '0.2M' in text and f'当月通过报告 {passed_reports} 份' in text


def test_analysis_tables_keep_column_alignment_without_inline_styles():
    body = "| 指标 | 方向 | 数值 |\n| :--- | :---: | ---: |\n| 营收 | **增长** | 12 |"
    table = BeautifulSoup(template_filters.analysis_markdown(body), "html.parser").table
    assert not table.select("[style]")
    assert table.strong.text == "增长"
    for row in table.select("tr"):
        assert [cell["data-align"] for cell in row.select("th, td")] == ["left", "center", "right"]


def test_highlight_terms_escapes_html_and_marks_matches():
    rendered = template_filters.highlight_terms("经营<script>现金流</script>改善，现金流充裕", "现金流 改善")
    assert isinstance(rendered, Markup)
    assert "<script>" not in str(rendered)
    assert "&lt;script&gt;" in str(rendered)
    assert '<mark class="hit-mark">现金流</mark>' in str(rendered)
    assert '<mark class="hit-mark">改善</mark>' in str(rendered)


def test_highlight_terms_handles_empty_query():
    rendered = template_filters.highlight_terms("<b>原样转义</b>", "")
    assert str(rendered) == "&lt;b&gt;原样转义&lt;/b&gt;"


def test_highlight_terms_never_splits_html_entities():
    rendered = str(template_filters.highlight_terms("A&B <x> 现金流", "amp lt"))
    assert rendered == "A&amp;B &lt;x&gt; 现金流"
    # A term that is itself markup-significant is matched as text and escaped inside the mark.
    assert str(template_filters.highlight_terms("R&D 投入", "r&d")) == '<mark class="hit-mark">R&amp;D</mark> 投入'


def test_excerpt_keeps_the_text_around_each_match_without_markdown():
    text = "**现金流。** 前三季为 -4.23 亿元 。" + "甲" * 200 + "\n- 回款 - 弱于去年。" + "乙" * 200
    assert template_filters.plain_text("- **净额。** 低于 -4 亿元 。") == "净额。低于 -4 亿元。"
    shown = template_filters.excerpt(text, "现金流 回款")
    assert shown.startswith("现金流。前三季为 -4.23 亿元。甲") and "回款 - 弱于去年。乙" in shown
    assert "*" not in shown and shown.endswith("…") and len(shown) < 220
    assert template_filters.excerpt("短句", "未命中") == "短句"


def test_base_template_keeps_meta_refresh_and_applies_theme_before_paint(web):
    html = web.templates.get_template("base.html").render(
        refresh=4, refresh_key="running|gather|0|", csrf="", asset_version="test"
    )
    # The refresh must survive a script that fails to load; app.js cancels it with window.stop().
    assert '<meta http-equiv="refresh" content="4">' in html and "<noscript>" not in html
    assert 'data-refresh="4"' in html
    theme = '<script src="/static/theme.js?v=test"></script>'
    assert theme in html and html.index(theme) < html.index('<script src="/static/app.js?v=test" defer>')


def test_home_separates_missing_monitor_from_unvalued_portfolio():
    gap = '暂无绑定账户的已保存监控评估'
    view = dict(account=None, holdings=[], policy=None, attention=None, gaps=[gap])
    html = render('home.html', view=view)
    assert gap in html and '暂无待处理事项' not in html and '总资产' not in html
    figures = dict(total_assets=None, cash=None, cash_pct=None, stop_risk_pct=None)
    policy = dict(current=True, path='/policy/evaluations/1', as_of='2026-12-07T15:00:00+08:00', figures=figures)
    view.update(policy=policy, gaps=[], attention=dict(urgent=[], review=[], watch=[]))
    html = render('home.html', view=view)
    assert '缺少总资产估值' in html and 'id="portfolio-assets"' not in html
    view['attention'].update(urgent=[dict(who='华东医药', text='跌破止损线')], review=[dict(who='新乳业', text='需要复核')],
                             watch=[dict(who='观察公司', text='持续观察')])
    figures.update(total_assets=Decimal('1234567.8'), stock_value=976567.8, stock_pct=79.1, cash=258000, cash_pct=20.9,
                   stop_risk_pct=Decimal('3.25'), stop_risk_limit_pct=18, stop_risk=40123)
    html = render('home.html', view=view)
    assert html.index('总资产') < html.index('资金决定') < html.index('跌破止损线') < html.index('需要复核')
    assert html.index('<details class="watch-list">') < html.index('持续观察') < html.index('</details>')
    assert html.count('评估于') == 1 and html.count('1,234,568<small>元</small>') == 1
    assert '<span>79.1%</span>' in html and '<dd>3.2%' in html and '评估于 2026-12-07 15:00' in html
    figures.update(cash=None, cash_pct=None, stop_risk=None, stop_risk_limit_pct=None)
    legacy = render('home.html', view=view)
    assert '现金</dt><dd>未记录</dd>' in legacy and '上限' not in legacy


def test_medium_width_layout_and_signed_excess_on_portfolio_subpages():
    nav_html = render(
        "nav.html",
        error=None,
        start="",
        end="",
        scores={"rows": []},
        view={
            "as_of": "2026-12-07",
            "benchmark": "中证800",
            "basis": "按单位净值计",
            "gaps": [],
            "days": [{"date": "2026-12-07", "total_assets": "100000.00", "flow": "0", "nav": "1.0500", "benchmark": "5000.00"}],
            "periods": [
                {"label": "开户以来", "start": "2026-01-01", "end": "2026-12-07",
                 "account_return": Decimal("0.05"), "benchmark_return": Decimal("0.02"), "excess_percentage_points": Decimal("3.00")},
                {"label": "近3月", "start": "2026-09-07", "end": "2026-12-07",
                 "account_return": Decimal("0.03"), "benchmark_return": Decimal("0.01"), "excess_percentage_points": Decimal("2.00")},
                {"label": "近1月", "start": "2026-11-07", "end": "2026-12-07",
                 "account_return": Decimal("-0.01"), "benchmark_return": Decimal("0.01"), "excess_percentage_points": Decimal("-2.00")},
            ],
        },
    )
    assert '<body class="page-medium">' in nav_html
    assert '<td class="num pos">+2.00</td>' in nav_html
    assert '<td class="num flag">-2.00</td>' in nav_html


def _publish_candidate_report(conn, sample, request_id, *, run_request=UserQuestionRun(),
                              intent: str | None = None, requester=None):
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
    _, first, _, follow = json.loads((ROOT / 'tests/data/valuation-warning-reports-20261105.json').read_text())['reports'][:4]
    original = _publish_candidate_report(conn, first, 'first')
    unrelated = _publish_candidate_report(conn, follow, 'unrelated')
    def page():
        return BeautifulSoup(client.get('/stock/002946').text, 'html.parser')
    def detail(report_id):
        return BeautifulSoup(client.get(f'/reports/{report_id}').text, 'html.parser')
    assert not page().select('.decision-change')
    assert not detail(unrelated).select('.decision-change, #comparison')
    linked = follow | {'body': follow['body'] | {'parent_report_id': original}}
    report_id = _publish_candidate_report(conn, linked, 'linked')
    saved = page()
    change = saved.select_one('.decision-change')
    assert change and change.a['href'] == f'/reports/{original}' and '门槛' in change.get_text()
    summary = detail(report_id).select_one('#summary')
    assert summary.select_one('.decision-change') == change
    assert summary.select_one('.conclusion').text == saved.select_one('.card-thesis').text
    assert saved.select_one('details#records:not([open]) a[href="/reports/%s"]' % original)
    assert saved.select_one('.card-thesis') and saved.select_one('.card-section strong')
    for chapter in ('risks', 'checkpoints'):
        link = saved.select_one(f'#company-sections a[href="#{chapter}"]')
        assert link and saved.select_one(f'#{chapter} a[href^="/reports/{report_id}"]')
    secret = _publish_candidate_report(conn, first, 'aware', run_request=UserQuestionRun(holdings_context=True))
    mixed = _publish_candidate_report(conn, follow | {'body': follow['body'] | {'parent_report_id': secret}}, 'mixed')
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

    zijin, milk, repeat = json.loads((ROOT / 'tests/data/valuation-warning-reports-20261105.json').read_text())['reports'][:3]
    batch = service.create_batch(conn, 'candidate-library')
    _publish_candidate_report(conn, zijin, f'batch{batch}:601899', requester='screening-batch', run_request=BatchScreenRun())
    report = _publish_candidate_report(conn, repeat, 'ready:601899:2026-09-30', run_request=BlindSecondCheckRun())
    # Drop the stance to replay a pre-stance card with a frozen v2 hurdle.
    legacy = milk | {'body': {key: value for key, value in milk['body'].items() if key != 'stance_calc'}}
    _publish_candidate_report(conn, legacy, '20261103:002946', requester='event-discovery', run_request=DiscoveryScreenRun())

    star = json.loads((ROOT / 'tests/policy/fixtures/monitor/research-card-stance.json').read_text())['card']
    snap = dict(identity=policy['identity'], activation_id=activation['id'], account_scope='real')
    rec = conn.execute("""INSERT INTO capital_recommendations
        (request_id,created_at,created_by,snapshot,proposal,ruling) VALUES (?,?,?,?,?,'{}')""",
        ('request', db.now(), owner.key_id, json.dumps(snap), json.dumps({'research': [{'code': star['code']}]}))).lastrowid
    # Exactly 10% above the hurdle belongs to the near group, even on a blocked board.
    star['valuation_calc']['v2']['support_below'] = 20
    _publish_candidate_report(conn, star | {'body': dict(summary=star['summary'], stance_calc=star['stance_calc'],
                                                          valuation_calc=star['valuation_calc'])},
                              f'{rec}:{star["code"]}', requester='capital-decision', intent='capital_followup')
    conn.execute("INSERT INTO scans(status,requested_at,summary) VALUES ('done',?,?)", (db.now(), json.dumps({'closes': {
        '601899': dict(last_close=zijin['body']['valuation_calc']['close'], last_close_date=zijin['body']['market_date']),
        '002946': dict(last_close=milk['body']['valuation_calc']['close'], last_close_date=milk['body']['market_date']),
        '688578': dict(last_close=22, last_close_date=milk['body']['market_date'])}})))

    response = client.get('/research-library')
    assert response.status_code == 200
    page = BeautifulSoup(response.text, 'html.parser')
    assert page.select_one('nav [aria-current="page"]')['href'] == '/research-library'
    assert page.select_one('main a[href="/batches"]')
    assert [a.text for a in page.select('nav a')].count('候选库') == 0
    baseline = BeautifulSoup(client.get('/batches').text, 'html.parser')
    assert baseline.select_one('nav [aria-current="page"]').text == '研究'
    # Old bookmarks land on the merged page.
    moved = client.get('/candidates?filter=below', follow_redirects=False)
    assert moved.status_code == 301 and moved.headers['location'] == '/research-library'

    def row(code):
        return page.select_one(f'main tbody a[href="/stock/{code}"]').find_parent('tr')

    codes = [a['href'].split('/')[2] for a in page.select('main tbody th a')]
    assert codes[0] == '603606' and len(codes) == len(set(codes))
    assert '暂无研究' in row('603606').text
    groups = {body.select_one('.group th').contents[0].strip(): [a['href'].split('/')[2] for a in body.select('th a')]
              for body in page.select('main tbody')}
    assert groups['持仓'] == ['603606'] and {'002946', '601899'} <= set(groups['接近门槛']) and '600519' in groups['其余']
    assert '688578' in groups['接近门槛'] and '+10.0%' in row('688578').text
    assert '不超过 10%' in page.select_one('#group-near').text
    assert [a['href'] for a in page.select('nav[aria-label="公司分组"] a')] == [
        '#' + group['id'] for group in page.select('th[scope="rowgroup"]')]
    # The lead names why each company near its threshold still cannot open.
    lede = page.select_one('.library-lede').get_text(' ', strip=True)
    assert '目前没有开仓就绪的公司' in lede and f"接近门槛的 {len(groups['接近门槛'])} 家" in lede
    assert '缺研究立场' in row('002946').text and '1 家缺研究立场' in lede
    zijin_row = row('601899').get_text(' ', strip=True)
    for expected in ('29.25', '29.79', '-1.8%', repeat['verdict']):
        assert expected in zijin_row, expected
    assert row('601899').select_one(f'a[href="/reports/{report}"]') and '开仓就绪' not in zijin_row
    # Signed distances sort from low to high after the holding. Unpriced research comes last.
    assert codes[1:3] == ['002946', '601899'] and codes[-1] == '600519'
    assert '17.74' in row('002946').text and '开仓就绪' not in row('002946').text
    assert '科创板不可交易' in row('688578').text
    assert row('601899').select_one('time')['datetime'] == '2026-11-05'
    # The shared dates appear once above the table, so a row repeats only its own exception.
    shared = [t['datetime'] for t in page.select('.library-asof time')]
    assert zijin['body']['market_date'] == shared[0] and shared[0] not in row('601899').text
    coverage = {r['code'][:6]: r['coverage'] for r in conn.execute('SELECT code, coverage FROM reports ORDER BY id')}
    odd = [code for code in codes if code in coverage and coverage[code] != shared[1]]
    assert odd and all(f'财务至 {coverage[code] or "未记录"}' in row(code).text for code in odd)

    # Research time wins over insertion order. Equal timestamps use the newest record first.
    conn.execute("UPDATE reports SET created_at='2026-11-05T16:01:00+08:00' WHERE id=?", (first_id,))
    recent = BeautifulSoup(client.get('/research-library?recent=1').text, 'html.parser')
    assert recent.select_one('.library-sort [aria-current]')['href'] == '/research-library?recent=1'
    assert [a['href'].split('/')[2] for a in recent.select('main tbody th a')] == [
        '600519', '688578', '002946', '601899', '603606']
    assert not recent.select('.group') and '持仓' in recent.select_one('#company-603606').text
    assert not recent.select('nav[aria-label="公司分组"]')
    # The name and a risk paragraph both match. Keep the paragraph under one report link.
    matches = BeautifulSoup(client.get('/research-library', params={'q': '紫金'}).text, 'html.parser')
    assert len(matches.select(f'a[href="/reports/{report}"]')) == 1
    assert matches.select_one(f'a[href^="/reports/{report}?claim=risks:"] mark').text == '紫金'

    # A failed announcement scan keeps the research listed but never ready.
    conn.execute("INSERT INTO scans(status,requested_at,summary) VALUES ('failed',?,?)", (db.now(), json.dumps({
        'failures': [dict(code='601899', stage='announcements', reason='scan incomplete')]})))
    page = BeautifulSoup(client.get('/research-library').text, 'html.parser')
    assert '公告待核实' in row('601899').text and '开仓就绪' not in row('601899').text


def test_research_library_never_marks_ready_from_older_cards_behind_a_pre_stance_report(reading_server, monkeypatch):
    from datetime import date
    from a_share_research import ready_set

    conn, client, url, *_ = reading_server
    client.post('/auth/dev', headers={'Origin': url}, follow_redirects=False)
    monkeypatch.setattr(db, 'now', lambda: '2026-11-05T16:00:00+08:00')
    zijin, _, repeat = json.loads((ROOT / 'tests/data/valuation-warning-reports-20261105.json').read_text())['reports'][:3]
    _publish_candidate_report(conn, zijin, 'older-1:601899')
    _publish_candidate_report(conn, repeat, 'older-2:601899')
    legacy = repeat | {'body': {k: v for k, v in repeat['body'].items() if k != 'stance_calc'}}
    latest_id = _publish_candidate_report(conn, legacy, 'newest-pre-stance:601899')
    assert ready_set.period_evidence(conn, {'code': '601899', 'report_id': latest_id}, date(2026, 11, 5)).cards == []
    conn.execute("INSERT INTO scans(status,requested_at,summary) VALUES ('done',?,?)", (db.now(), json.dumps({
        'closes': {'601899': dict(last_close=repeat['body']['valuation_calc']['close'], last_close_date=repeat['body']['market_date'])}})))
    page = BeautifulSoup(client.get('/research-library').text, 'html.parser')
    row = page.select_one('main tbody a[href="/stock/601899"]').find_parent('tr')
    assert '开仓就绪' not in row.text and f'/reports/{latest_id}' in str(row)
