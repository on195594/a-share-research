"""Reading UI checks on captured financial periods and observed browser text.

Condition-only cases exercise template branches, not invented research results.
"""
import json
import re
from decimal import Decimal
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from markupsafe import Markup

from a_share_research import db, research_queries, service, template_filters
from a_share_research.report import UserQuestionRun
from support.batches import LARGE_RULE, groups
from support.continuation import insert_captured_report
from support.delivery import FAILURE, saved
from support.scans import enqueue_scan
from support.templates import ENV, TEMPLATES, render
from support.web import page_request

ROOT = Path(__file__).resolve().parents[1]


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


def test_queue_positions_follow_the_worker_even_when_a_holding_review_jumps_ahead(web, monkeypatch):
    from a_share_research import worker

    conn = web.conn
    ordinary = service.submit(conn, '603606', 'ordinary')
    review = service.submit(conn, '600519', 'holding-2026-12-30-600519', independent=True)
    second = service.submit(conn, '600001', 'holding-2026-12-30-600001', independent=True)
    running = db.create_run(conn, '600002', 'already-started', status='running')
    db.create_run(conn, '600003', status='running')  # CLI, outside the worker queue
    for run, ahead in ((ordinary, 3), (review, 1), (second, 2)):
        assert f'前面还有 {ahead} 项任务' in run_progress(web, run)[0]
        for compact in (True, False):
            assert service.research_status(conn, run_id=run, compact=compact)['queue_ahead'] == ahead

    db.update_run(conn, running, status='done')
    claimed = []
    monkeypatch.setattr(worker, 'execute_research', lambda _, run: claimed.append(run))
    for run in (review, second, ordinary):
        assert service.research_status(conn, run_id=run)['queue_ahead'] == 0
        assert worker.run_once(conn, 'slow') and claimed[-1] == run
        db.update_run(conn, run, status='done')


def test_research_queue_reports_scan_and_batch_blockers_without_counting_legacy_runs(web):
    conn = web.conn
    conn.execute("INSERT INTO runs(kind, intent, code, request_id, status, created_at, request) "
                 "VALUES ('price', 'price', '603606.SH', 'price-ahead', 'running', ?, '{}')", (db.now(),))
    research = service.submit(conn, '603606', 'queued-research')
    html, idle_key = run_progress(web, research)
    assert '同一队列前面还有' not in html

    scan = enqueue_scan(conn)
    batch = service.create_batch(conn, 'queue-status-test', created_at='2026-11-30T12:00:00+08:00')
    assert run_progress(web, research)[1] == idle_key
    conn.execute("UPDATE scans SET status='running' WHERE id=?", (scan,))
    html, scan_key = run_progress(web, research)
    assert '当前有披露扫描正在执行' in html and scan_key != idle_key
    assert service.research_status(conn, run_id=research)['queue_blockers'] == {'scan': 1, 'batch': 0}
    conn.execute("UPDATE scans SET status='done' WHERE id=?", (scan,))
    conn.execute("UPDATE batches SET status='screening' WHERE id=?", (batch,))
    html, batch_key = run_progress(web, research)
    assert '当前有候选初筛正在执行' in html and batch_key not in (scan_key, idle_key)
    assert service.research_status(conn, run_id=research)['queue_blockers'] == {'scan': 0, 'batch': 1}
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
    template = (TEMPLATES / 'batch.html').read_text()
    assert '经营现金流合计 ÷ 合并净利润合计' in template
    assert '扣非净利润的 3 年复合增速' in template
    assert 'PE（TTM，归母口径）' in template


def test_research_library_shows_all_verdicts_once_and_home_none(web, owner_request):
    # Change one verdict in the isolated captured set so only this company qualifies.
    web.conn.execute("UPDATE reports SET verdict='值得继续研究' WHERE id=39")
    home = web.home(owner_request('/')).body.decode()
    assert '值得继续研究' not in home and 'id="card-' not in home

    page = web.research_library(owner_request('/research-library'))
    html = page.body.decode()
    assert len(page.context['rows']) > 1
    assert BeautifulSoup(html, 'html.parser').get_text().count('值得继续研究') == 1 and 'id="card-' not in html
    assert 'href="/reports/39"' in html and 'id="attention"' not in html
    assert '暂不值得' in html or '需要谨慎' in html

    web.conn.execute("DELETE FROM reports")
    html = web.research_library(owner_request('/research-library')).body.decode()
    assert '还没有可查的研究记录' in html and '值得继续研究' not in html


def test_library_filter_lives_in_the_url_and_never_reads_a_gap_as_empty(web, server, monkeypatch):
    from a_share_research import candidates

    _, client, url = server
    client.post('/auth/dev', headers={'Origin': url})
    library = candidates.library
    groups = {}

    def sorted_into_groups(conn, *, recent=False):
        view = library(conn, recent=recent)
        for n, row in enumerate(sorted(view['rows'], key=lambda r: r['code'])):
            row['group'] = groups.setdefault(row['code'], ('near', 'near', 'far')[n % 3])
            row['ready'] = n == 0
        return view | {'gaps': gaps}
    monkeypatch.setattr(candidates, 'library', sorted_into_groups)
    gaps = []

    def page(path):
        soup = BeautifulSoup(client.get(path).text, 'html.parser')
        return soup, [row['id'].removeprefix('company-') for row in soup.select('.library-table tr[id]')]
    _, everything = page('/research-library?recent=1')
    near = [code for code in everything if groups[code] == 'near']
    ready = min(everything)
    assert ready in near and len(near) < len(everything)

    soup, listed = page('/research-library?group=near&recent=1')
    assert listed == near and f'{len(near)} 家' in soup.select_one('#results').text
    options = {a.text.split()[0]: a for a in soup.select('.group-links a')}
    # Counts describe the library, not the current selection; each link keeps the other choice.
    assert options['其余'].text.split()[1] == str(len(everything) - len(near)) and '持仓' not in options
    assert options['接近门槛'].has_attr('aria-current')
    assert page(options['两研到价']['href'])[1] == [ready]
    assert page(soup.select('.library-sort a')[0]['href'])[1] and 'group=near' in soup.select('.library-sort a')[0]['href']
    assert page(options['全部']['href'])[1] == everything
    # The shortcut to a ready company leaves the filter only when the filter hides it.
    def shortcut(path):
        return page(path)[0].select_one('.library-lede a')['href']
    assert shortcut('/research-library?group=near') == shortcut('/research-library?group=ready') == f'#company-{ready}'
    away = shortcut('/research-library?group=far&recent=1')
    assert ready in page(away)[1] and away == f'/research-library?recent=1#company-{ready}'

    soup, listed = page('/research-library?group=held')
    assert not listed and '目前没有“持仓”的公司' in soup.text and '还没有可查的研究记录' not in soup.text
    gaps.append('持仓范围未核实：测试')
    soup, listed = page('/research-library?group=held')
    assert not listed and '不能确定哪些公司属于“持仓”' in soup.text and '未核实' in soup.select_one('#results').text
    assert '目前没有' not in soup.text and '0 家' not in soup.select_one('#results').text


@pytest.mark.parametrize('decision, executed, title', [
    ('keep', (), '维持现状'), ('change', (0, 100), '调仓'), ('change', (0, 0), '调仓全部被拒')])
def test_home_tells_a_refused_plan_from_a_kept_book(decision, executed, title):
    legs = [dict(code=f'60000{n}', name=None, side='buy', requested_shares=100, executed_shares=shares, detail='上限',
                 status='executable' if shares else 'rejected') for n, shares in enumerate(executed)]
    change = dict(legs=legs, funding_source='现金', destination='甲', reason_vs_keep='理由', invalidating_evidence='证据',
                  valid_until='2026-12-31', expired=False)
    recommendation = dict(id=1, close_day='2026-12-30', decision=decision, keep_reason='等待披露', changes=[change] if legs else [],
                          cash_after='1', total_stop_risk_pct=1.0, owner_responses={})
    html = render('_capital_decision.html', view={'task': None}, live=True, recommendation=recommendation)
    assert BeautifulSoup(html, 'html.parser').h2.get_text(' ', strip=True).split('·')[1].strip() == title


def test_followup_form_carries_the_report_number_but_none_of_its_judgment(web, owner_request):
    soup = BeautifulSoup(web.report_page(owner_request('/reports/39'), 39).body, 'html.parser')
    form = soup.select_one('#followup-form')
    sent = {f['name']: f.get('value', f.text) for f in form.select('[name]')}
    assert sent.keys() == {'csrf', 'request_id', 'q', 'parent_report_id', 'question'}
    assert sent['parent_report_id'] == '39' and sent['question'] == ''
    quote = soup.select_one('#question-dialog blockquote')
    assert soup.select('[data-followup-text]') and not quote.find_parent('form') and not quote.text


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


def test_method_page_requires_login_and_serves_reviewed_cards(reading_server, monkeypatch, tmp_path):
    _, client, url, *_ = reading_server
    root = ROOT / 'method-cards'
    monkeypatch.setenv('METHOD_CARDS_DIR', str(root))
    path = '/methods/cyclical-earnings-normalization'
    login = client.get(path, follow_redirects=False)
    assert login.status_code == 303 and login.headers['location'] == '/login'
    client.post('/auth/dev', headers={'Origin': url}, follow_redirects=False)
    for card in root.glob('*.md'):
        page = client.get(f'/methods/{card.stem}')
        assert page.status_code == 200
        html = BeautifulSoup(page.text, 'html.parser')
        _, meta, body = card.read_text().split('---', 2)
        assert f'title: {html.h1.get_text()}' in meta and body.strip().splitlines()[0] in html.article.get_text()
        sources = [link['href'] for link in html.select('article .source a')]
        expected = [word.strip('[],') for word in meta.split() if word.lstrip('[').startswith(('http://', 'https://'))]
        assert sources and sources == expected
    assert client.get('/methods/unknown-slug').status_code == 404

    monkeypatch.setenv('METHOD_CARDS_DIR', str(tmp_path))
    raw = (root / 'cyclical-earnings-normalization.md').read_text()
    for content in (raw.replace('status: stable', 'status: draft'), '# no frontmatter'):
        (tmp_path / 'cyclical-earnings-normalization.md').write_text(content)
        assert client.get(path).status_code == 404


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


def test_highlight_terms_escapes_html_and_marks_matches():
    rendered = template_filters.highlight_terms("经营<script>现金流</script>改善，现金流充裕", "现金流 改善")
    assert isinstance(rendered, Markup)
    assert "<script>" not in str(rendered)
    assert "&lt;script&gt;" in str(rendered)
    assert '<mark class="hit-mark">现金流</mark>' in str(rendered)
    assert '<mark class="hit-mark">改善</mark>' in str(rendered)


def test_home_separates_missing_monitor_from_unvalued_portfolio():
    gap = '暂无绑定账户的已保存监控评估'
    view = dict(account=None, holdings=[], policy=None, attention=None, gaps=[gap])
    html = render('home.html', view=view)
    assert gap in html and '暂无待处理事项' not in html and '总资产' not in html
    figures = dict(total_assets=None, cash=None, cash_pct=None, stop_risk_pct=None)
    policy = dict(current=True, path='/policy/evaluations/1', as_of='2026-12-07T15:00:00+08:00')
    view.update(policy=policy, figures=figures, gaps=[], attention=dict(urgent=[], review=[], watch=[]))
    unpriced = BeautifulSoup(render('home.html', view=view), 'html.parser').get_text(' ', strip=True)
    assert '暂不合计总资产' in unpriced and '暂无待处理事项' in unpriced
    assert '总资产' not in unpriced.replace('暂不合计总资产', '')
    view['attention'].update(urgent=[dict(who='华东医药', text='跌破止损线')], review=[dict(who='新乳业', text='需要复核')],
                             watch=[dict(who='观察公司', text='持续观察')])
    figures.update(total_assets=Decimal('1234567.8'), stock_value=976567.8, stock_pct=79.1, cash=258000, cash_pct=20.9,
                   stop_risk_pct=Decimal('3.25'), stop_risk_limit_pct=18, stop_risk=40123)
    page = BeautifulSoup(render('home.html', view=view), 'html.parser')
    text = page.get_text(' ', strip=True)
    assert '总资产 1,234,568 元' in text and '股票 79.1%' in text and '组合止损风险 3.2%' in text
    assert '2026-12-07 15:00' in text and '跌破止损线' in text and '需要复核' in text
    assert any('持续观察' in group.text and '跌破止损线' not in group.text for group in page.find_all('details'))
    figures.update(cash=None, cash_pct=None, stop_risk=None, stop_risk_limit_pct=None)
    legacy = BeautifulSoup(render('home.html', view=view), 'html.parser').get_text(' ', strip=True)
    assert '现金 未记录' in legacy and '上限' not in legacy


def test_pending_items_merge_by_company_without_hiding_a_stop_or_conflict():
    company = dict(code='600990', name='甲公司', gaps=['本次持仓周期缺少在仓论点'], announcements=[
        dict(id=1, title='重大合同公告', unresolved=True, source_url=None), dict(id=2, title='已读公告', unresolved=False)])
    stop = dict(code='600990', reason_code='price_stop_1', text='跌破第一档止损', response='维持', conflict=None)
    clash = dict(code='600991', reason_code='thesis', text='论点待复核', response=None, conflict='裁决仍为加仓')
    view = dict(holdings=[company], gaps=['600990 周期 event:abc123 待初始化政策框架', '账本待核对'],
                attention=dict(urgent=[], review=[dict(who=None, text='现金偏低'), dict(who='甲公司', text='估值偏高')], watch=[]),
                recommendation=dict(applicability=dict(status='current')), remaining_review_items=[stop, clash])
    pending = template_filters.pending(view)
    groups = {g['who']: g for g in pending['groups']}
    assert list(groups) == ['甲公司', '组合', '600991', '账户'] and [g['count'] for g in groups.values()] == [5, 1, 1, 1]
    first = groups['甲公司']
    assert first['path'] == '/stock/600990' and [i['text'] for i in first['shown']] == ['跌破第一档止损']
    assert [i['text'] for i in first['folded']] == ['估值偏高', '待初始化政策框架', '本次持仓周期缺少在仓论点', '重大合同公告']
    assert [i['text'] for i in groups['600991']['shown']] == ['论点待复核']
    # A stop stays listed although the ruling answered it; anything else answered without a conflict is set apart.
    assert pending['answered'] == []
    drop = dict(code='600990', reason_code='daily_drop', text='当日跌 4%', response='维持', conflict=None)
    view['remaining_review_items'] = [stop, clash, drop, drop | dict(text='无回应', response=None)]
    pending = template_filters.pending(view)
    assert [i['text'] for i in pending['answered']] == ['当日跌 4%']
    assert '跌破第一档止损' in str(pending['groups']) and '无回应' in str(pending['groups'])
    # Responses to a ruling that no longer applies describe an old price, not today's work.
    view['recommendation']['applicability']['status'] = 'ledger_changed'
    assert '跌破第一档止损' not in str(template_filters.pending(view))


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
    assert '两研到价' not in row.text and f'/reports/{latest_id}' in str(row)
