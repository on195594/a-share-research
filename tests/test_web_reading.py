"""Reading UI checks on captured financial periods and observed browser text.

Condition-only cases exercise template branches, not invented research results.
"""
import json
import re
from http.cookies import SimpleCookie
from pathlib import Path

import pytest
from a_share_research.oauth_store import token_hash
from a_share_research.report import DiagnosticRun
from support.batches import LARGE_RULE, groups
from support.delivery import FAILURE
from support.templates import ENV, TEMPLATES
from support.web import page_request
from bs4 import BeautifulSoup
from markupsafe import escape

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


def test_price_queue_reports_capital_blockers_without_counting_research(web):
    from a_share_research import api_keys, db, service

    conn = web.conn
    db.create_run(conn, '603606.SH', 'running-research', status='running')
    price = service.submit_price(conn, '603606', 'queued-price')
    html, idle_key = run_progress(web, price)
    assert '同一队列前面还有' not in html and idle_key.endswith('|0|cap:0:0')

    caller = api_keys.authenticate(conn, api_keys.create(conn, 'queue-status-test'))
    conn.execute("INSERT INTO capital_decision_tasks(request_id, created_by, created_at, status, calls)"
                 " VALUES ('queue-status-test', ?, ?, 'queued', '[]')", (caller.key_id, db.now()))
    html, queued_key = run_progress(web, price)
    assert '前面有 1 项资金决定正在执行或排队' in html and queued_key.endswith('|0|cap:0:1')
    conn.execute("UPDATE capital_decision_tasks SET status='running'")
    html, running_key = run_progress(web, price)
    assert '前面有 1 项资金决定正在执行或排队' in html and running_key.endswith('|0|cap:1:0')
    conn.execute("UPDATE capital_decision_tasks SET status='done'")
    html, cleared_key = run_progress(web, price)
    assert '资金决定正在执行或排队' not in html and cleared_key == idle_key


def test_research_queue_reports_scan_and_batch_blockers_without_counting_price(web):
    from a_share_research import db, scans, service

    conn = web.conn
    price = service.submit_price(conn, '603606', 'price-ahead')
    db.update_run(conn, price, status='running')
    research = service.submit(conn, '603606', 'queued-research')
    html, idle_key = run_progress(web, research)
    assert '同一队列前面还有' not in html and idle_key.endswith('|0|scan:0,batch:0')

    scan = scans.submit(conn)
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


def test_diagnostic_queue_reports_formal_research_and_background_work(web):
    from a_share_research import db, scans, service

    conn = web.conn
    diagnostic = db.create_run(conn, '603606.SH', 'queued-diagnostic', **DiagnosticRun().db_fields())
    _, idle_key = run_progress(web, diagnostic)
    service.submit(conn, '603606', 'diagnostic-blocker-research')
    scans.submit(conn)
    service.create_batch(conn, 'diagnostic-blocker-batch', created_at='2026-11-30T12:00:00+08:00')
    html, blocked_key = run_progress(web, diagnostic)
    assert '同一队列前面还有 1 项任务' in html
    assert '当前有正式研究正在执行或排队、当前有披露扫描正在执行或排队、当前有候选初筛正在执行或排队' in html
    assert blocked_key != idle_key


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

    from a_share_research.material import financial_table
    template = (TEMPLATES / 'report.html').read_text()
    start = template.index('    <details class="block" id="data"')
    end = template.index('    </details>', start) + len('    </details>')
    table = ENV.from_string('{% from "_macros.html" import financial_period %}' + template[start:end])
    fin = {k: frame[frame.end_date <= '2026-09-30'] for k, frame in frames(CAPTURES['000858']).items()}
    html = table.render(fin=financial_table(fin, {}))
    assert all(period in html for period in ('2024-12-31', '2025-09-30', '2025-12-31', '2026-09-30'))
    assert '更正版本待核对' in html


def navigation(**present):
    template = (TEMPLATES / 'batch.html').read_text()
    start = template.index('{% if results or batch.groups')
    end = template.index('\n{% if results %}\n<section>', start)
    return ENV.from_string(template[start:end]).render(results=present.pop('results', None), batch=present)


def test_batch_navigation_only_links_to_present_focusable_sections():
    html = navigation(groups={"L5": {"seats": 5, "codes": []}})
    assert 'href="#selected"' in html
    assert 'href="#returns"' not in html


def test_candidate_factor_periods_and_base_from_frozen_batch():
    captured = json.loads((ROOT / 'tests/data/batch-factor-labels.json').read_text())
    template = (TEMPLATES / '_batch_pool.html').read_text()
    start = template.index('{% set years =')
    end = template.index('</dl>', start) + len('</dl>')
    factors = ENV.from_string('{% import "_batch.html" as b %}' + template[start:end])
    for row in captured['rows']:
        html = factors.render(r=row, batch=captured)
        assert html.count('2023–2025') == 2
        assert '2022→2025' in html and '初筛日 <span class="date">2026-10-23</span>' in html
        expected = ('1.82', '+31.7%', '282.13') if row['code'] == '300750.SZ' else ('1.30', '+163.7%', '2.50')
        assert f'>{expected[0]}</dd>' in html and f'>{expected[1]}</dd>' in html
        assert f'基数 {expected[2]} 亿' in html
        for missing in ('years', 'profit_dedt'):
            legacy = {key: value for key, value in row.items() if key != missing}
            html = factors.render(r=legacy, batch=captured)
            assert '2023–2025' not in html and '2022→2025' not in html and '基数' not in html
            assert f'>{expected[0]}</dd>' in html and f'>{expected[1]}</dd>' in html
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
    template = (TEMPLATES / '_batch_pool.html').read_text()
    start = template.index('{% set heat =')
    end = template.index('{% if not mechanical %}<p class="legend-row', start)
    matrix = ENV.from_string('{% import "_batch.html" as b %}{% from "_charts.html" import verdict_pips %}'
                             + template[start:end])
    html = matrix.render(batch={'rule': {'version': 'screen-v1.1'}}, rows=captured['rows'],
                         selected_codes=captured['l5'], mechanical_codes=captured['q5'])
    flagged = next(r for r in captured['rows'] if r.get('drawdown'))
    assert f'href="#cand-{flagged["code"]}"' in html and '60日跌超30%' in html


def test_home_cards_only_the_shortlist_and_states_stale_coverage_once(tmp_path):
    from a_share_research import db, reading
    from support.continuation import load
    from support.templates import render
    conn = db.migrate_database(tmp_path / 'home.db')
    try:
        load(conn)
        reports = reading.latest_reports(conn)
        cards = reading.report_cards(conn, reports)
    finally:
        conn.close()
    assert len(cards) > 1
    # Marked variants: the captured set shares one bucket, so give the home page one of each kind.
    cards = [cards[0] | {'bucket': '值得继续研究'}] + [c | {'bucket': '需要谨慎'} for c in cards[1:]]
    due = ('2026-09-30', '2026 年三季报')
    stale = [c for c in cards if c['coverage'] < due[0]]
    assert stale
    html = render('home.html', companies=cards, stale=stale, due=due, pending=[], pending_more=False, active=[])
    assert re.findall(r'id="card-([^"]+)"', html) == [cards[0]['code']]
    assert 'href="/research-library">在研究库查看全部公司与历史判断' in html
    assert html.count('未覆盖 2026 年三季报') == 1 and f'{len(stale)} 家公司的研究资料未覆盖' in html
    assert 'id="attention"' in html


def test_home_excludes_failed_reports_from_cards(web):
    response = web.home_page(page_request('/'), 'owner')
    assert response.context['companies']

    web.conn.execute("UPDATE reports SET passed=0 WHERE id=39")
    response = web.home_page(page_request('/'), 'owner')
    failed = next(c for c in response.context['companies'] if c['id'] == 39)
    assert f'id="card-{failed["code"]}"' not in response.body.decode()
    web.conn.execute("DELETE FROM reports")
    assert web.home_page(page_request('/'), 'owner').context['companies'] == []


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


def test_stock_page_renders_disclosure_checks_and_recovers(reading_server, monkeypatch):  # noqa: F811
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


def test_research_library_missing_verdict_keeps_clickable_report_text():
    from support.templates import render
    html = render('research_library.html', q='', history=False, whole_library=False, page=1,
                  companies=[{'id': 7, 'code': '600519.SH', 'name': '贵州茅台', 'passed': 1, 'verdict': None,
                              'created_at': '2026-11-22T10:00:00+08:00', 'coverage': '2026-09-30',
                              'own': 1, 'from_batch': 0}],
                  hits=[], error='', scope_company=None, more=False,
                  history_url='/research-library', all_url='/research-library',
                  previous_url='/research-library', next_url='/research-library')
    assert 'href="/reports/7"' in html and '>查看报告</a>' in html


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


def test_report_stance_wait_line_escapes_without_safe():
    template_text = (ROOT / 'a_share_research/templates/report.html').read_text(encoding='utf-8')
    assert '| safe' not in template_text
    snippet = template_text[template_text.index('{% set show_wait_price ='):template_text.index('{% if sd and sd.has_prices %}')]
    tpl = ENV.from_string(snippet)
    html_both = tpl.render(
        body={'stance': {'action': '等价格'}},
        sc={'price': 123.45, 'valid_until': '2026-12-31<script>x</script>'},
        sd=None, rows={},
    )
    assert '期望回报门槛价 <span class="num">123.45</span> 元，有效至 2026-12-31&lt;script&gt;x&lt;/script&gt;' in html_both
    assert '<script>' not in html_both
    html_until_only = tpl.render(
        body={'stance': {'action': '等价格'}},
        sc={'price': 123.45, 'valid_until': '2026-12-31'},
        sd={'has_prices': True}, rows={},
    )
    assert '（有效至 2026-12-31）' in html_until_only
    assert '门槛价' not in html_until_only


def test_report_and_usage_pages_total_model_requests_by_month(web, owner_request):
    from a_share_research import db
    run_id, month = web.conn.execute("SELECT run_id, substr(created_at, 1, 7) FROM reports WHERE id=37").fetchone()
    web.conn.execute("DELETE FROM calls WHERE run_id=?", (run_id,))
    # pi usage shape from agent-runner/calls.ts; a failed request without usage still counts as a call.
    usage = {'input': 120000, 'output': 8000, 'cacheRead': 300000, 'cacheWrite': 0, 'totalTokens': 428000,
             'cost': {'input': 0, 'output': 0, 'cacheRead': 0, 'cacheWrite': 0, 'total': 0}}
    db.log_call(web.conn, run_id, 'explore', 'p', usage=usage, seconds=90.0)
    db.log_call(web.conn, run_id, 'review', 'p', usage=usage, seconds=30.0)
    db.log_call(web.conn, run_id, 'review', 'p', seconds=5.0, error='timeout')
    web.conn.execute("UPDATE calls SET created_at=? WHERE run_id=?", (f'{month}-15T21:00:00+08:00', run_id))
    key = web.conn.execute("INSERT INTO api_keys(name,token_hash,created_at) VALUES('cap','usage-test','now')").lastrowid
    web.conn.execute("INSERT INTO capital_decision_tasks (request_id, created_by, created_at, status, calls) "
                     "VALUES ('usage-test', ?, ?, 'done', ?)",
                     (key, f'{month}-16T15:10:00+08:00',
                      json.dumps([{'step': 'decide', 'seconds': 60.0, 'usage': usage | {'cost': {'total': 0.5}}}])))

    page = BeautifulSoup(web.report_page(owner_request('/reports/37'), 37).body, 'html.parser')
    line = page.select_one('.report-usage').get_text(' ', strip=True)
    assert '模型调用 3 次' in line and '模型耗时 2.1 分' in line
    assert '输入 240,000 / 输出 16,000 / 缓存读取 600,000 token' in line

    view = web.reading.model_usage(web.conn)
    first = next(m for m in view['months'] if m['month'] == month)
    research = first['purposes']['research']
    assert (research['runs'], research['calls'], research['input']) == (1, 3, 240000)
    assert (first['purposes']['capital']['runs'], first['purposes']['capital']['calls']) == (1, 1)
    assert view['priced'] is True
    assert (first['total']['runs'], first['total']['calls'], first['total']['cost']) == (2, 4, 0.5)
    passed_reports, = web.conn.execute(
        "SELECT count(*) FROM reports r JOIN runs u ON u.id=r.run_id "
        "WHERE substr(r.created_at, 1, 7)=? AND r.passed=1 AND u.status='done' AND u.replay_of IS NULL",
        (month,),
    ).fetchone()
    assert first['reports'] == passed_reports
    html = web.model_usage(owner_request('/usage'))
    assert html.status_code == 200
    text = BeautifulSoup(html.body, 'html.parser').get_text(' ', strip=True)
    assert month in text and '研究' in text and '0.2M' in text and f'当月通过报告 {passed_reports} 份' in text
