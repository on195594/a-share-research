"""Research uses captured disclosures and reports. Ledger associations use the existing scoped book fixture."""
import json
import re
from html import unescape

import pytest

from a_share_research import overview, reading, scans, service, template_filters
from a_share_research.account import cycle_store
from a_share_research.policy import models
from a_share_research.tools.registry import Context, invoke
from support.account_analysis import request, rewrite
from support.policy import run_monitor as save_monitor
from support.positions import batch, event, state, submit
from support.scans import AT, CapturedSources, captured_events, priced, run_scan
from support.web import page_request


def html(response, status=200):
    assert response.status_code == status and response.media_type == "text/html"
    return unescape(response.body.decode())


def test_owner_scan_routes_return_json_to_browser(web, owner_request, bound_book):
    scan_id = scans.submit(web.conn)
    weekly = web.weekly_scan_detail(owner_request('/scans/weekly'))
    scan = web.scan_detail(owner_request(f'/scans/{scan_id}'), scan_id)
    for response in (weekly, scan):
        assert response.status_code == 200 and response.media_type == 'application/json'
    scope = json.loads(weekly.body)['scan_scope']
    assert {item['code'] for item in scope if 'holding' in item['origins']} == {'600001'}
    assert '603606' in {item['code'] for item in scope if 'card' in item['origins']}
    assert json.loads(scan.body) == scans.view(web.conn, scan_id)


def test_overview_display_formats():
    assert template_filters.shanghai_minute('2026-11-20 11:43:49.601366+08:00') == '2026-11-20 11:43'
    assert template_filters.shanghai_minute('2026-11-19T16:01:49Z') == '2026-11-20 00:01'
    assert template_filters.shanghai_minute('2026-11-01') == '2026-11-01'
    assert template_filters.decimal_format(1.266986874755609, '.2f') == '1.27'
    assert template_filters.decimal_format(0, '.2f') == '0.00'


def test_monitor_page_orders_stops_and_renders_decimal_prices_from_a_saved_snapshot():
    from datetime import date
    from decimal import Decimal
    from policy.helpers import snapshot, stock
    from a_share_research.policy.domain import PriceQuote

    # 2026-12-03 评估 1316 的止损线、收盘价与资金余额；第三家公司构造缺报价变体。
    positions = [stock('601899', name='紫金矿业', price='20', stop_loss_15='18.95', stop_loss_20='17.332'),
                 stock('000963', name='华东医药', price='30', stop_loss_15='24.824', stop_loss_20='23.364'),
                 stock('603606', name='东方电缆', price='34', stop_loss_15='32.125', stop_loss_20='30.235')]
    day = date(2026, 12, 3)
    def quote(price):
        return PriceQuote(price=price, quote_date=day.isoformat(), quote_time='15:00:00', source='fixture')
    saved = snapshot(positions, day=day, ledger_cash=Decimal('12665.53'),
                     quotes={'601899': quote('24.7'), '000963': quote('24.02'), '603606': None}).model_dump(mode='json')
    page = template_filters.monitor_page(saved)
    assert page['figures']['cash'] == Decimal('12665.53')
    assert page['urgent'][0] == ('华东医药', '现价跌破第一档止损（低于止损线 3.2%）')
    assert [h['name'] for h in page['holdings']] == ['华东医药', '紫金矿业', '东方电缆']
    assert round(page['holdings'][0]['distance_pct'], 1) == Decimal('-3.2')
    assert page['holdings'][-1]['distance_pct'] is None and page['review']


def test_monitor_lines_use_typed_gaps_and_signals_and_collapse_repeated_lines():
    # 2026-11-20 评估 519 的行业缺口与单股跌幅，用显式字段构造网页投影。
    gap = dict(code='002050', field='industry_change_pct', action_code='supply_industry_comparison')
    text = '行业涨跌幅 · 补充同一交易日的行业涨跌幅'
    drop = dict(code='002050', reason_code='daily_drop', change_pct='-3.50')
    projection = dict(escalations=[drop], data_gaps=[gap, gap])
    assert template_filters.monitor_lines(projection, own_code='002050') == [
        ('', '当日涨跌 -3.50%，已到 -3% 提醒线'), ('', text)]
    with pytest.raises(ValueError):
        template_filters.monitor_lines(dict(escalations=[], data_gaps=[gap | {'field': 'unknown'}]))


def test_reopening_detaches_thesis_and_monitor_from_the_closed_cycle(ledger_monitor, web, owner_request):
    configured = ledger_monitor
    (path, conn, principal, directory, sha), _, active, _ = configured
    book = (conn, principal, directory, sha)
    cycle_store.update(conn, 'a', 'legacy:1', request(book, [rewrite(retire_l3_ids=[])]), actor_key_id=principal.key_id)
    receipt = save_monitor(configured)
    ctx = Context(conn, path, principal)
    old = invoke(ctx, 'account_portfolio_overview', {})['data']['holdings'][0]
    assert old['research'] is None
    assert old['position']['theses'][0]['l1'] == rewrite()['l1']
    assert old['policy']['id'] == receipt['id']
    assert old['policy']['as_of'] == receipt['result']['as_of']
    assert (old['policy']['identity'], old['policy']['activation_id']) == (active['identity'], active['id'])
    # Row and account figures are the evaluation's own valuation, not a second one.
    captured, account = receipt['result']['holdings'][0], receipt['result']['account']
    # This fixture has no quote, so the row shows neither weight nor gain rather than a guess.
    assert captured['market_value'] is None and old['policy']['weight_pct'] is old['policy']['gain_pct'] is None
    figures = invoke(ctx, 'account_portfolio_overview', {})['data']['policy']['figures']
    assert (figures['total_assets'], figures['cash'], figures['stop_risk_pct']) == (
        account['portfolio_value'], account['ledger_cash'], account['total_stop_risk_pct'])
    # Unpriced, the account has no total to divide by, so the page shows no figure cards.
    assert account['portfolio_value'] is None and figures['cash_pct'] is None

    assert submit(book, batch(book, [event('sell')], shares=0, cash='11200'))['status'] == 'posted'
    buy = event(price='10', broker_id='structural-reopen', occurred_at='2026-11-03T10:00:00+08:00')
    reopened = batch(book, [buy], version=1, shares=100, cash='10200',
                     entries={'0': dict(name='Structural reopened')})
    posted = submit(book, reopened)
    assert posted['status'] == 'posted'
    cycle_id = state(book)['projection']['cycles'][-1]['cycle_id']
    invoke(ctx, 'account_cycle_analysis_initialize', dict(cycle_id=cycle_id, initialize=dict(
        expected_account_version=2, framework='A', framework_confident=True, evidence_hashes=[sha])))

    conn.execute('PRAGMA query_only=ON')
    portfolio = overview.portfolio_overview(conn)
    holding, = portfolio['holdings']
    current = invoke(ctx, 'research_company_overview', {'code': old['code']})['data']
    assert holding['position'] == current['position']
    assert holding['position']['cycle_id'] == cycle_id
    assert holding['position']['theses'] == [] and holding['policy'] is None
    assert current['held'] and current['position']['shares'] == 100
    assert portfolio['policy']['id'] == receipt['id'] and portfolio['policy']['account_version'] == 0
    assert portfolio['account']['version'] == 2
    assert '评估基于账户版本 0，账本已更新到版本 2' in html(web.portfolio_overview(owner_request('/portfolio/overview')))
    assert not any('NAV' in gap for gap in portfolio['gaps'])
    assert overview.monitor_detail(conn, receipt['id']) == receipt
    assert overview.receipt_detail(conn, portfolio['account']['last_receipt']['id']) == posted
    conn.execute('PRAGMA query_only=OFF')
    conn.execute('UPDATE account_books SET is_bound=0')
    for read, record_id in ((overview.monitor_detail, receipt['id']), (overview.receipt_detail, posted['receipt_id'])):
        with pytest.raises(service.RequestError, match='绑定账户'):
            read(conn, record_id)


@pytest.mark.parametrize('count', [1, 2])
def test_initialize_reopened_cycle_without_reposting_economic_events(ledger_monitor, count):
    (path, conn, principal, directory, sha), _, _, _ = ledger_monitor
    ctx = Context(conn, path, principal)
    book = conn, principal, directory, sha
    assert submit(book, batch(book, [event('sell')], shares=0, cash='11200'))['status'] == 'posted'
    buys = [event(price='10', broker_id=f'reopen-{i}', occurred_at='2026-11-03T10:00:00+08:00') for i in range(count)]
    purchase = batch(book, buys, version=1, shares=count*100, cash=str(11200-count*1000))
    assert invoke(ctx, 'account_submit', {'batch': purchase.model_dump(mode='json')})['data']['status'] == 'posted'
    cycle = state(book)['projection']['cycles'][-1]
    cycle_id = cycle['cycle_id']
    gap, = invoke(ctx, 'account_current', {})['data']['policy_gaps']
    assert cycle_id in gap and '600001' in gap
    company = overview.company_overview(conn, '600001')
    portfolio = overview.portfolio_overview(conn)
    assert gap in company['account_gaps'] and gap in portfolio['gaps']
    assert company['position']['cycle_id'] == cycle_id and company['position']['revision_version'] is None
    monitor = save_monitor(ledger_monitor)
    assert any(g['field'] == 'framework' and g['code'] == '600001' for g in monitor['result']['data_gaps'])
    initialize = dict(cycle_id=cycle_id, initialize=dict(expected_account_version=2, framework='A',
                                                         framework_confident=True, evidence_hashes=[sha]))
    revision = invoke(ctx, 'account_cycle_analysis_initialize', initialize)['data']
    assert revision['version'] == 0 and revision['snapshot']['policy_baseline']['framework'] == 'A通用'
    assert invoke(ctx, 'account_cycle_analysis_current', dict(cycle_id=cycle_id))['data'] == revision
    history = invoke(ctx, 'account_cycle_analysis_history', dict(cycle_id=cycle_id))['data']
    assert history['revisions'] == [revision] and history['next_after_version'] == 0
    assert not invoke(ctx, 'account_current', {})['data']['policy_gaps']
    assert not conn.execute('SELECT 1 FROM account_voids').fetchone()
    fresh = save_monitor(ledger_monitor, request_id='initialized')
    assert fresh['capture_context']['source']['account_version'] == 2
    assert not any(g['field'] == 'framework' for g in fresh['result']['data_gaps'])
    assert fresh['result']['holdings'][0]['shares'] == count*100


def test_archived_monitor_detail_keeps_a_readable_permalink(ledger_monitor, web, owner_request):
    (path, conn, _, _, _), *_ = ledger_monitor
    assert overview.monitor_detail(conn, 1316) == {'id': 1316, 'archived': True}
    assert '已归档' in html(web.monitor_detail(owner_request('/policy/evaluations/1316'), 1316))


@pytest.mark.parametrize("corruption", ["activation", "cross_day"])
def test_corrupt_monitor_is_a_gap_in_overviews_and_a_conflict_on_its_deep_link(ledger_monitor, web, owner_request, corruption):
    configured = ledger_monitor
    (_, conn, _, _, _), _, _, _ = configured
    receipt = save_monitor(configured)
    conn.execute('DROP TRIGGER policy_evaluations_no_update')
    if corruption == "activation":
        receipt['capture_context']['request']['expected_activation_id'] = 999999
    else:
        receipt['input']['quote_day'] = '2026-11-01'
        receipt['result'].update(action_status='trade_candidate', requires_user_confirmation=True)
    conn.execute("UPDATE policy_evaluations SET capture_context=?,input=?,result=? WHERE id=?",
                 tuple(json.dumps(receipt[k]) for k in ('capture_context', 'input', 'result')) + (receipt['id'],))

    portfolio = overview.portfolio_overview(conn)
    holding, = portfolio['holdings']
    company = overview.company_overview(conn, holding['code'])
    assert company['held'] and company['position'] == holding['position']
    assert portfolio['policy'] is None and company['policy'] is None
    assert company['account_gaps'] == portfolio['gaps']
    assert '评估记录或采集来源损坏' in company['account_gaps']
    assert '评估记录或采集来源损坏' not in company['gaps']

    path = f"/policy/evaluations/{receipt['id']}"
    assert '评估记录或采集来源损坏' in html(web.monitor_detail(owner_request(path), receipt['id']), 409)
    response = web.monitor_detail(owner_request(path, accept='application/json'), receipt['id'])
    assert response.status_code == 409 and json.loads(response.body)['detail'] == '评估记录或采集来源损坏'


def test_public_research_and_open_disclosures_survive_an_unavailable_account(web, owner_request):
    conn = web.conn
    priced(conn)
    code = '603606'
    scan = run_scan(conn)
    conn.execute('PRAGMA query_only=ON')
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        company = overview.company_overview(conn, code)
    finally:
        conn.set_trace_callback(None)
    assert sum('FROM scan_events e LEFT JOIN runs' in stmt for stmt in statements) == 1
    assert company['held'] is None and company['account_gaps'] == overview.portfolio_overview(conn)['gaps']
    assert not company['gaps'] and company['account_gaps']
    assert company['research']['path'] == f"/reports/{company['research']['report_id']}"
    current = service.company_card(conn, code)['current']
    assert current['last_close_date'] and current['current_zone']
    assert company['research']['current'] == {k: current[k] for k in ('last_close', 'last_close_date', 'current_zone')}
    pending = {e['id']: e['review']['state'] for e in scans.open_events(conn, code)}
    assert pending
    assert pending.items() <= {e['id']: e['review']['state'] for e in company['announcements'] if e['review']}.items()
    assert all(e['id'] in {row['id'] for row in scan['events'] if row['code'] == code}
               for e in company['announcements'])
    assert overview.portfolio_overview(conn)['holdings'] is None

    path = f'/stock/{code}/overview'
    page = html(web.company_overview(owner_request(path), code))
    research = company['research']
    announcement = company['announcements'][0]
    for value in (research['verdict'], reading.without_verdict(research['summary'], research['verdict']), research['current']['current_zone'],
                  research['current']['last_close_date'], research['zone_note'], research['period'], research['path'],
                  announcement['title'], announcement['source_url'], *company['account_gaps']):
        assert value in page
    assert f'href="{path}"' in html(web.stock_page(owner_request(f'/stock/{code}'), code))


def test_account_gaps_do_not_flag_an_unheld_company_or_its_missing_report(bound_book, web, owner_request):
    database, conn, principal, _, _ = bound_book
    ctx = Context(conn, database, principal)
    for code, status in (('603606', 200), ('000963', 404)):
        data = invoke(ctx, 'research_company_overview', {'code': code})['data']
        assert data['held'] is False and data['gaps'] == []
        assert not any('NAV' in gap for gap in data['account_gaps'])
        page = html(web.stock_page(owner_request(f'/stock/{code}'), code), status)
        assert f'href="/stock/{code}/overview"' not in page

    # A captured disclosure without a research card still needs review.
    code = '000963'
    scan_id = scans.submit(conn)
    disclosure = captured_events(CapturedSources(), code)[0]
    conn.execute(
        "INSERT INTO scan_events(scan_id,code,doc_key,title,announced,url,kind,severity,detected_at,action) "
        "VALUES (?,?,?,?,?,?,?,?,?,'deferred')",
        (scan_id, code, disclosure['doc_key'], disclosure['title'], disclosure['announced'],
         disclosure['url'], disclosure['kind'], disclosure['severity'], AT),
    )
    stock = html(web.stock_page(owner_request(f'/stock/{code}'), code), 404)
    assert f'href="/stock/{code}/overview"' in stock and '总览有待核对项' in stock


def test_held_company_without_research_links_to_saved_records_and_evidence(ledger_monitor, web, owner_request):
    configured = ledger_monitor
    (database, conn, principal, directory, sha), _, _, _ = configured
    book = conn, principal, directory, sha
    posted = submit(book, batch(book, [], shares=100, cash='10000'))
    assert posted['status'] == 'posted'
    rejected = submit(book, batch(book, [], shares=100, cash='10000', version=1))
    assert rejected['status'] == 'conflict'
    evaluation = save_monitor(configured)
    web.conn.execute('PRAGMA query_only=ON')
    ctx = Context(conn, database, principal)
    view = invoke(ctx, 'account_portfolio_overview', {})['data']
    holding, = view['holdings']
    code = holding['code']
    portfolio_path = '/portfolio/overview'
    company_path = f'/stock/{code}/overview'
    evaluation_path = holding['policy']['path']
    receipt_path = view['account']['last_receipt']['path']
    latest = view['account']['latest_receipt']
    assert latest['id'] == rejected['receipt_id'] and latest['id'] != posted['receipt_id']
    # MCP readers get the same wording the pages show, not just the raw codes.
    assert latest['status_text'] == '对账冲突' and view['attention'].keys() == {'urgent', 'review', 'watch'}
    assert view['policy']['status_text'] == models.monitor_status(models.MonitorSnapshot.model_validate(evaluation['result']))
    # The home page shows the same alerts while the evaluation matches the ledger.
    assert overview.portfolio_alerts(conn)['path'] == evaluation_path

    for endpoint, path, args, data in (
        (web.portfolio_overview, portfolio_path, (), view),
        (web.company_overview, company_path, (code,), invoke(ctx, 'research_company_overview', {'code': code})['data']),
        (web.monitor_detail, evaluation_path, (evaluation['id'],), evaluation),
        (web.receipt_detail, receipt_path, (posted['receipt_id'],), posted),
    ):
        anonymous = endpoint(page_request(path), *args)
        assert anonymous.status_code == 303 and anonymous.headers['location'] == '/login'
        response = endpoint(owner_request(path, accept='application/json'), *args)
        assert response.media_type == 'application/json' and json.loads(response.body) == data
    assert web.portfolio_overview(owner_request(portfolio_path, accept='application/json, */*')).media_type == 'application/json'

    portfolio = html(web.portfolio_overview(owner_request(portfolio_path)))
    company = html(web.company_overview(owner_request(company_path), code))
    # Each holding row opens the company overview, where the thesis and settled items live.
    assert f'href="{company_path}"' in portfolio
    assert f'id="evidence-{code}"' in company
    for page in (portfolio, company):
        for value in (code, evaluation_path, receipt_path, latest['path'], *holding['gaps']):
            assert value in page
    assert evaluation['result']['as_of'][:10] in portfolio and evaluation['identity'] not in portfolio  # identity lives on the evaluation page
    assert '前收盘价 · 补充有效的前收盘价' in company
    stock = html(web.stock_page(owner_request(f'/stock/{code}'), code), 404)
    assert f'href="{company_path}"' in stock
    monitor = html(web.monitor_detail(owner_request(evaluation_path), evaluation['id']))
    assert evaluation['request_id'] in monitor and evaluation['identity'] in monitor
    receipt = html(web.receipt_detail(owner_request(latest['path']), latest['id']))
    assert '本次变动' not in receipt  # a refused receipt changed nothing
    changed = html(web.receipt_detail(owner_request(receipt_path), posted['receipt_id']))
    assert '本次变动' in changed and '现金' in changed
    # The full stored record is one link away, not inlined into the page.
    for endpoint, path, record_id, page, original in (
        (web.monitor_detail, evaluation_path, evaluation['id'], monitor, evaluation),
        (web.receipt_detail, latest['path'], latest['id'], receipt, rejected),
    ):
        assert 'href="?format=json"' in page and '<pre' not in page
        response = endpoint(owner_request(path, query='format=json'), record_id)
        assert response.media_type == 'application/json' and json.loads(response.body) == original


def test_trade_receipt_shows_changes_and_retires_alerts_of_the_older_evaluation(ledger_monitor, web, owner_request):
    configured = ledger_monitor
    (database, conn, principal, directory, sha), _, _, _ = configured
    book = conn, principal, directory, sha
    assert submit(book, batch(book, [], shares=100, cash='10000'))['status'] == 'posted'
    save_monitor(configured)
    ctx = Context(conn, database, principal)
    assert overview.portfolio_alerts(conn) is not None
    assert invoke(ctx, 'account_portfolio_overview', {})['data']['attention'] is not None
    bought = submit(book, batch(book, [event(shares=100, price='12', broker_id='second-buy',
                                             occurred_at='2026-11-03T10:00:00+08:00')], cash='8800'))
    assert bought['status'] == 'posted', bought
    # A snapshot-only receipt keeps version 0, which the evaluation priced; after the trade its alerts no longer describe the holdings, on any surface.
    assert overview.portfolio_alerts(conn) is None
    assert invoke(ctx, 'account_portfolio_overview', {})['data']['attention'] is None
    page = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', html(web.receipt_detail(
        owner_request(f"/account/receipts/{bought['receipt_id']}"), bought['receipt_id']))))
    assert '600001 100 股 200 股 +100 股' in page and '现金（元） 10,000.00 8,800.00 -1,200.00' in page
    # A receipt that moved neither shares nor cash says so instead of listing zero rows.
    same = submit(book, batch(book, [], version=bought['version'], cash='8800'))
    assert same['status'] == 'posted'
    unchanged = html(web.receipt_detail(owner_request(f"/account/receipts/{same['receipt_id']}"), same['receipt_id']))
    assert '持仓与现金未变' in unchanged


def test_benchmark_holding_is_exempt_from_missing_evaluation_gap_and_missing_cards(ledger_monitor):
    from decimal import Decimal
    from a_share_research.account import ledger as acct_ledger
    from a_share_research.account.reconciliation import Snapshot

    configured = ledger_monitor
    (_, conn, principal, directory, sha), _, _, _ = configured
    bought = acct_ledger.submit(conn, principal, 'a', acct_ledger.Batch(
        expected_version=0,
        events=[event(code='515800', shares=100, price='1', broker_id='buy-515800', occurred_at='2026-11-03T10:00:00+08:00')],
        evidence_hashes=[sha],
        snapshot=Snapshot(
            positions={'600001': 100, '515800': 100},
            cash='9900',
            market_values={'600001': Decimal('1000'), '515800': Decimal('100')},
            total_assets=Decimal('11000'),
        ),
    ), directory)
    assert bought['status'] == 'posted', bought
    save_monitor(configured)

    sleeve_company = overview.company_overview(conn, '515800')
    assert sleeve_company['held'] is True and sleeve_company['gaps'] == []
    portfolio = overview.portfolio_overview(conn)
    sleeve_row = next(h for h in portfolio['holdings'] if h['code'] == '515800')
    assert sleeve_row['gaps'] == []
    assert service.company_cards(conn, holdings=True)['missing'] == [{'code': '600001', 'origin': 'external'}]


def test_overview_uses_ledger_projection_while_policy_capture_verifies_evidence(ledger_monitor):
    configured = ledger_monitor
    from a_share_research.account import LedgerError

    (_, conn, _, directory, sha), _, _, _ = configured
    portfolio = overview.portfolio_overview(conn)
    holding, = portfolio['holdings']
    company = overview.company_overview(conn, holding['code'])
    evidence = directory / sha
    original = evidence.read_bytes()
    evidence.write_bytes(b'altered evidence fixture')

    assert overview.portfolio_overview(conn) == portfolio
    assert overview.company_overview(conn, holding['code']) == company
    with pytest.raises(LedgerError, match='无法核对账本凭证'):
        save_monitor(configured)

    moved = evidence.rename(directory / 'missing-fixture')
    assert overview.portfolio_overview(conn)['holdings'] is None
    moved.rename(evidence)
    evidence.write_bytes(original)
    conn.execute("UPDATE account_position_books SET version=version+1 WHERE account_id='a'")
    stale = overview.company_overview(conn, holding['code'])
    assert stale['held'] is None and stale['account_gaps']


def test_portfolio_todo_groups_alerts_as_the_evaluation_page_does():
    # Shape of evaluations 1054 and 1433: a stop line hit, holding-level reviews and an L3 condition only under watch.
    # The portfolio page, the home page and MCP read one grouping, so the watch item must not count as to-do.
    from support.templates import ENV as TEMPLATE_ENV, render as render_template
    # Alert grouping is tested against persisted snapshots above. Here the same rendered lines feed all three pages.
    stop_signal = dict(reason_code='price_stop_1', code='000963', price='24.02', stop_price='24.824')
    alerts = {'urgent': [dict(who='华东医药', text='现价跌破第一档止损（低于止损线 3.2%）')],
              'review': [dict(who='紫金矿业', text='L3 持仓论点待核实')],
              'watch': [dict(who='东方电缆', text='观察中')]}
    policy = {'path': '/policy/evaluations/1433', 'as_of': '2026-12-07T10:29:12+08:00', 'account_version': 5,
              'current': True, 'stale_reason': None, 'escalations': [], 'data_gaps': []}
    held = {'policy': None, 'research': None, 'held': True, 'position': None, 'gaps': [], 'announcements': [],
            'evidence_path': '/stock/x/overview'}
    view = {'holdings': [held | {'code': '002050', 'name': '三花智控', 'policy': policy | {'stop_risk_pct': None}},
                         held | {'code': '601899', 'name': '紫金矿业', 'policy': policy | {'stop_risk_pct': None}}],
            'policy': policy, 'attention': alerts, 'account': None, 'gaps': []}
    page = re.sub(r'\s+', ' ', unescape(render_template('overview.html', view=view, session=None)))
    # Levels in order: account actions, then what waits on the owner (stop lines first), then the holdings.
    todo = page.index('>待处理')
    assert page.index('记一笔成交') < todo < page.index('华东医药 · ') < page.index('紫金矿业 · ') < page.index('持仓 2 家')
    assert re.search(r'待处理 <span[^>]*>2 项', page) and page.index('观察中：东方电缆') > page.index('紫金矿业 · ')
    # A ledger newer than the evaluation: current holdings no longer match it, so its alerts and stale metrics are hidden.
    ledger = {'version': 6, 'path': '/account/ledger', 'source_updated_at': '2026-11-12T16:41:00+08:00',
              'latest_receipt': None, 'last_receipt': None}
    stale_policy = policy | {'current': False, 'stale_reason': '评估基于账户版本 5，账本已更新到版本 6'}
    stale_company = held | {
        'code': '000963', 'name': '华东医药', 'position': {'shares': 500, 'buy_date': '2026-10-15'},
        'policy': stale_policy | {'weight_pct': 25.0, 'gain_pct': 12.3, 'stop_risk_pct': 4.56, 'escalations': [stop_signal]},
    }
    stale_view = view | {'account': ledger, 'policy': stale_policy, 'attention': None,
                         'holdings': [view['holdings'][0], stale_company]}
    newer = render_template('overview.html', view=stale_view, session=None)
    assert '500 股' in newer and '账本已更新到版本 6' in newer
    for leak in ('华东医药 · ', '现价跌破第一档止损（低于止损线 3.2%）', '占 <span class="num">25.0%</span>', '+12.3%', '4.56%'):
        assert leak not in newer
    stale_detail = render_template('overview.html', view=stale_company | {'account': ledger, 'account_gaps': []}, session=None)
    assert '账本已更新到版本 6' in stale_detail and '暂无待补证据与公告记录' in stale_detail
    for leak in ('现价跌破第一档止损（低于止损线 3.2%）', '4.56%', '<h3>待补证据与公告</h3>'):
        assert leak not in stale_detail
    # Same account version, stale because policy activation changed: still hides figures, metrics, alerts, and link flags.
    policy_switched = policy | {
        'current': False,
        'stale_reason': '评估基于政策启用编号 1，当前已切换至编号 2',
        'figures': {'total_assets': 98424.53, 'cash': 12665.53, 'cash_pct': 12.868,
                    'stop_risk_pct': 14.0898, 'stop_risk_limit_pct': 18, 'priced_at': None},
    }
    switched_company = stale_company | {'policy': policy_switched | {'weight_pct': 25.0, 'gain_pct': 12.3,
                                                                      'stop_risk_pct': 4.56, 'escalations': [stop_signal]}}
    switched_view = view | {'account': ledger | {'version': 5}, 'policy': policy_switched,
                            'attention': None, 'holdings': [switched_company]}
    switched_html = render_template('overview.html', view=switched_view, session=None)
    assert '评估基于政策启用编号 1，当前已切换至编号 2' in switched_html
    for leak in ('98,425', '占 <span class="num">25.0%</span>', '+12.3%', '4.56%'):
        assert leak not in switched_html
    switched_detail = render_template('overview.html', view=switched_company | {'account': ledger | {'version': 5}, 'account_gaps': []}, session=None)
    assert '评估基于政策启用编号 1，当前已切换至编号 2' in switched_detail
    for leak in ('现价跌破第一档止损（低于止损线 3.2%）', '4.56%', '<h3>待补证据与公告</h3>'):
        assert leak not in switched_detail
    switched_link = TEMPLATE_ENV.from_string(
        "{% from '_overview.html' import stock_overview_link %}{{ stock_overview_link(company) }}"
    ).render(company=switched_company | {'account': ledger | {'version': 5}})
    assert '总览有待核对项' not in switched_link
    current_detail = render_template(
        'overview.html',
        view=stale_company | {'account': ledger | {'version': 5},
                              'policy': stale_company['policy'] | {'current': True, 'stale_reason': None},
                              'account_gaps': []},
        session=None,
    )
    assert '4.56%' in current_detail and '<h3>待补证据与公告</h3>' in current_detail and '现价跌破第一档止损（低于止损线 3.2%）' in current_detail
    stale_link = TEMPLATE_ENV.from_string(
        "{% from '_overview.html' import stock_overview_link %}{{ stock_overview_link(company) }}"
    ).render(company=held | {'code': '000963', 'account': ledger,
                             'policy': stale_policy | {'escalations': [stop_signal]}})
    assert '总览有待核对项' not in stale_link
    # A trade the ledger refused is the owner's to fix, so it leads the list rather than sitting in the footer.
    refused = {'id': 9, 'status': 'missing_material', 'created_at': '2026-12-03T14:27:32+08:00', 'path': '/account/receipts/9'}
    unposted = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', '', render_template('overview.html', session=None, view=view | {
        'account': ledger | {'version': 5, 'latest_receipt': refused,
                             'last_receipt': {'id': 8, 'created_at': '2026-12-01T11:48:40+08:00', 'path': '/account/receipts/8'}}})))
    assert unposted.index('待处理 3 项') < unposted.index('对账回执 #9 缺少材料，未入账') < unposted.index('华东医药 · ')
    view['policy'] = policy | {'figures': {'total_assets': 98424.53, 'cash': 12665.53, 'cash_pct': 12.868,
                                           'stop_risk_pct': 14.0898, 'stop_risk_limit_pct': 18, 'priced_at': None}}
    view['attention'] = {'urgent': [], 'review': [], 'watch': []}
    view['holdings'] = view['holdings'][:1]
    calm = re.sub(r'\s+', ' ', render_template('overview.html', view=view, session=None))
    assert '暂无待处理事项' in calm
    assert '98,425' in calm and '占 12.9%' in calm and '14.1%' in calm and '上限 18%' in calm


def test_capital_scores_weighted_mean_and_owner_activity(bound_book):
    from datetime import datetime
    from decimal import Decimal
    from a_share_research import capital_recommendations as cap_rec, gate
    from a_share_research.account import ledger as acct_ledger
    from a_share_research.account.reconciliation import Opening, Snapshot, project
    from a_share_research.policy import registry
    from support.policy import scoped_parameters as risk_policy

    database, conn, principal, directory, sha = bound_book
    params = risk_policy(max_position_risk_pct=6, max_portfolio_risk_pct=18) | dict(drawdown_halt_amount=15000, slippage_bps=10)
    manifest = registry.register(conn, params)
    active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='scores-policy', reason='test')

    def save_change(close_day: str, total_assets: str, legs: list[dict], *, origin_host: bool = False,
                    valid_until: str = '2026-11-25', sim_result: dict | None = None, shares: int = 100):
        snap = cap_rec.Snapshot(
            as_of=datetime.fromisoformat(f'{close_day}T15:00:00+08:00'),
            account_scope='real',
            cash=Decimal('10000'),
            total_assets=Decimal(total_assets),
            holdings={'600001': cap_rec.PricedHolding(shares, shares, Decimal('8'), 'A', Decimal('10'))},
            candidate_closes={'600002': Decimal('20')}, ready_codes=('600002',),
            pool_high_water=Decimal(total_assets),
            pool_drawdown=Decimal('0'),
            identity=manifest['identity'],
            activation_id=active['id'],
            evidence_refs={'report_ids': [], 'monitor_evaluation_ids': []},
        )
        proposal = dict(
            decision='change',
            holdings={'600001': dict(reason='降低集中度')},
            changes=[dict(legs=legs, funding_source='现金', destination='调整', reason_vs_keep='示例',
                          invalidating_evidence='证伪', valid_until=valid_until)],
        )
        ruling_legs = [
            dict(index=i, side=leg['side'], code=leg['code'], requested_shares=leg['shares'],
                 executed_shares=leg['shares'], status='executable')
            for i, leg in enumerate(legs)
        ]
        reductions = {'600001': {'required_shares': legs[0]['shares']}} if origin_host else {}
        saved = cap_rec.save(
            conn,
            request_id=cap_rec.task_key('real', close_day),
            created_by=principal.key_id,
            snapshot=snap,
            proposal=proposal,
            ruling=dict(legs=ruling_legs, reductions=reductions, cash_after=10000.0, total_stop_risk_pct=5.0),
            candidate_codes=snap.candidate_closes,
            close_day=close_day,
        )
        if sim_result is not None:
            conn.execute('INSERT INTO capital_simulations(recommendation_id, account_id, state) VALUES (?,?,?)',
                         (saved['id'], 'a', gate.canonical(dict(result=sim_result))))

    def make_sim(mark_date: str, adopt_assets: str, hold_assets: str, diff: str, *, checkpoints: dict | None = None):
        return dict(
            legs=[dict(index=0, side='sell', code='600001', shares=100, status='filled')],
            trades=[],
            first_fill=mark_date,
            finished=False,
            mark=dict(date=mark_date, adopt_assets=adopt_assets, hold_assets=hold_assets, difference=diff),
            checkpoints=checkpoints or {},
        )

    # 1. Host reduction (+100 on 10000 base = +1.00%).
    save_change('2026-11-12', '10000', [dict(side='sell', code='600001', shares=100)], origin_host=True,
                valid_until='2026-11-16',
                sim_result=make_sim('2026-11-20', '10100.00', '10000.00', '100.00'))
    # 2. First AI change (+100 on 10000 base at latest, +50 at 3m).
    save_change('2026-11-13', '10000', [dict(side='buy', code='600002', shares=100, framework='A')],
                valid_until='2026-11-16',
                sim_result=make_sim('2026-11-20', '10100.00', '10000.00', '100.00',
                                    checkpoints={'3m': dict(date='2026-11-18', adopt_assets='10050.00',
                                                            hold_assets='10000.00', difference='50.00')}))
    # 3. Repeat of #2 on unchanged 600001 shares: must be excluded from weighted_mean_pct and not double-counted.
    save_change('2026-11-16', '10000', [dict(side='buy', code='600002', shares=100, framework='A')],
                valid_until='2026-11-20',
                sim_result=make_sim('2026-11-20', '10999.00', '10000.00', '999.00'))
    # 4. Second distinct AI change on a new book (+500 on 30000 base -> AI latest = (100+500)/(10000+30000)*100 = 1.5%).
    save_change('2026-11-17', '30000',
                [dict(side='sell', code='600001', shares=100),
                 dict(side='buy', code='600002', shares=200, framework='A')],
                valid_until='2026-11-20', shares=200,
                sim_result=make_sim('2026-11-20', '30600.00', '30100.00', '500.00'))

    # Ledger trades:
    # - Before earliest_as_of (2026-11-12T15:00): ignored.
    # - Matching #2 via repeat #3 extended valid_until (buy 600002 100 on 2026-11-18).
    # - Matching one leg of #4 (sell 600001 100 on 2026-11-18).
    # - Unmatched owner buy (600003 300 @ 10.00 = 3000.00 on 2026-11-19).
    # - Voided trade: excluded.
    pre_trade = event('buy', code='600002', shares=100, price='10', broker_id='pre',
                      occurred_at='2026-11-12T14:00:00+08:00')
    match_repeat = event('buy', code='600002', shares=100, price='20', broker_id='m2',
                         occurred_at='2026-11-18T10:00:00+08:00')
    match_4_sell = event('sell', code='600001', shares=100, price='10', broker_id='m4',
                         occurred_at='2026-11-18T10:05:00+08:00')
    extra_buy = event('buy', code='600003', shares=300, price='10', broker_id='extra',
                      occurred_at='2026-11-19T10:00:00+08:00')
    voided_buy = event('buy', code='600003', shares=100, price='10', broker_id='void-me',
                       occurred_at='2026-11-19T11:00:00+08:00')

    def post_events(events, *, voids=()):
        state = acct_ledger.state(conn, principal, 'a')
        if voids:
            placeholders = ','.join('?' for _ in voids)
            retained = [acct_ledger.Event.model_validate_json(r[0]) for r in conn.execute(
                'SELECT j.event FROM account_journal j LEFT JOIN account_voids v ON v.event_id=j.id '
                f'WHERE j.account_id=? AND v.event_id IS NULL AND j.id NOT IN ({placeholders}) ORDER BY j.id',
                ('a', *voids))]
            opening = Opening.model_validate_json(
                conn.execute("SELECT opening FROM account_books WHERE account_id='a'").fetchone()[0])
            after = project(opening, retained + events)
        else:
            after = project(Opening.model_validate(state['projection']), events)
        snap = Snapshot(
            positions=after.positions,
            cash=after.cash,
            market_values={c: Decimal(10) * n for c, n in after.positions.items()},
            total_assets=after.cash + sum(Decimal(10) * n for n in after.positions.values()),
        )
        receipt = acct_ledger.submit(conn, principal, 'a', acct_ledger.Batch(
            expected_version=state['version'], events=events, void_event_ids=list(voids),
            evidence_hashes=[sha], snapshot=snap), directory)
        assert receipt['status'] == 'posted', receipt

    post_events([pre_trade, match_repeat, match_4_sell, extra_buy, voided_buy])
    void_id = conn.execute("SELECT id FROM account_journal WHERE event LIKE '%\"void-me\"%'").fetchone()[0]
    post_events([], voids=[void_id])

    nav_view = dict(days=[
        dict(date='2026-11-17', total_assets='30000.00'),
        dict(date='2026-11-20', total_assets='30850.00'),
    ])
    scores = overview.capital_scores(conn, 'real', nav_view=nav_view)
    assert scores['weighted_mean_pct']['host']['latest'] == Decimal('1')
    assert scores['weighted_mean_pct']['ai']['latest'] == Decimal('1.5')
    assert scores['weighted_mean_pct']['ai']['3m'] == Decimal('0.5')

    activity = scores['owner_activity']
    assert activity['unmatched_trades'] == dict(
        count=1,
        total_amount=Decimal('3000.00'),
        items=[dict(date='2026-11-19', side='buy', code='600003', shares=300, amount=Decimal('3000.00'))],
    )
    # Unexecuted legs: #1 (sell 600001 100) + #4 buy leg (buy 600002 200); #2 matched via #3 repeat; #3 repeat not double-counted.
    assert activity['unexecuted_legs_count'] == 2
    assert activity['pending_legs_count'] == 0
    # Strict attribution: #4 buy leg was unexecuted and extra_buy occurred inside window -> execution_basis_gap is suppressed.
    assert activity['execution_basis_gap'] is None
    assert activity['execution_basis_gap_reason'] == '最新模拟建议存在未全额成交腿，且窗口内存在未匹配建议成交，暂不归因为结构性口径差'
    assert overview.capital_scores(conn, 'real')['owner_activity']['execution_basis_gap'] is None


def test_capital_scores_sum_each_unexecuted_book_once(bound_book):
    # Recommendations 4–11 (close days 2026-12-01 to 12-11): one unexecuted book drew near-identical changes
    # every day (trim 601899, add 002050), and their simulated differences were summed to 1,529.61 yuan.
    from datetime import datetime
    from decimal import Decimal
    from a_share_research import capital_recommendations as cap_rec, gate
    from a_share_research.policy import registry
    from support.policy import scoped_parameters as risk_policy

    _, conn, principal, _, _ = bound_book
    params = risk_policy(max_position_risk_pct=6, max_portfolio_risk_pct=18) | dict(drawdown_halt_amount=15000, slippage_bps=10)
    manifest = registry.register(conn, params)
    active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='book-policy', reason='test')

    def save(close_day, held, cash, sells, difference, sim_legs=()):
        legs = [*(dict(side='sell', code=code, shares=100) for code in sells),
                dict(side='buy', code='600002', shares=100, framework='A')]
        holdings = {code: cap_rec.PricedHolding(n, n, Decimal('8'), 'A', Decimal('10')) for code, n in held.items()}
        snap = cap_rec.Snapshot(
            as_of=datetime.fromisoformat(f'{close_day}T15:00:00+08:00'), account_scope='real', cash=Decimal(cash),
            total_assets=Decimal('10000'), holdings=holdings,
            candidate_closes={'600002': Decimal('20')}, ready_codes=('600002',), pool_high_water=Decimal('10000'),
            pool_drawdown=Decimal('0'), identity=manifest['identity'], activation_id=active['id'],
            evidence_refs={'report_ids': [], 'monitor_evaluation_ids': []})
        saved = cap_rec.save(
            conn, request_id=cap_rec.task_key('real', close_day), created_by=principal.key_id, snapshot=snap,
            proposal=dict(decision='change', holdings={code: dict(reason='换仓') for code in held},
                          changes=[dict(legs=legs, funding_source='减持回款', destination='600002', reason_vs_keep='示例',
                                        invalidating_evidence='证伪', valid_until='2026-12-31')]),
            ruling=dict(legs=[dict(index=i, side=leg['side'], code=leg['code'], requested_shares=leg['shares'],
                                   executed_shares=leg['shares'], status='executable') for i, leg in enumerate(legs)],
                        reductions={}, cash_after=float(cash), total_stop_risk_pct=5.0),
            candidate_codes=snap.candidate_closes, close_day=close_day)
        if difference is None:  # Valuation failed or has not run yet.
            return
        conn.execute('INSERT INTO capital_simulations(recommendation_id, account_id, state) VALUES (?,?,?)',
                     (saved['id'], 'a', gate.canonical(dict(result=dict(
                         legs=list(sim_legs), trades=[], first_fill=close_day, finished=False, checkpoints={},
                         mark=dict(date='2026-12-11', adopt_assets='10000.00', hold_assets='10000.00', difference=difference))))))

    book = {'600001': 800, '600003': 500}
    # Even with identical traded codes, an unvalued first change claims neither the key nor the book.
    save('2026-12-04', book, '18571.11', ['600001', '600003'], None)
    save('2026-12-07', book, '18571.11', ['600001', '600003'], '450.44')
    pick = dict(index=1, side='buy', code='600002', shares=100, status='filled', peers=dict(batch_id=3, group='Q20'),
                selection=dict(date='2026-12-09', checkpoints={},
                               mark=dict(date='2026-12-11', stock='0.0172', pool='0.0495', top='0.0444', excess='-0.0323')))
    # Same book, other legs: an alternative, not new money; its pick still gets a selection record.
    save('2026-12-08', book, '18571.11', ['600001'], '278.26', [pick])
    save('2026-12-09', book, '18571.110', ['600003'], '162.47')  # The cash string differs, the book does not.
    save('2026-12-10', book, '18571.11', ['600001', '600003'], '310.00')  # Exact key repeat points to 12-07, not 12-04.
    save('2026-12-11', book | {'600001': 400}, '28455.16', ['600001'], '-147.12')  # The owner traded: counted again.
    scores = overview.capital_scores(conn, 'real')
    assert scores['totals']['ai']['latest'] == Decimal('303.32')
    assert scores['weighted_mean_pct']['ai']['latest'] == Decimal('1.5166')
    assert [(row['close_day'], row['repeat_of'], row['same_book_as']) for row in scores['rows']] == [
        ('2026-12-11', None, None), ('2026-12-10', '2026-12-07', None),
        ('2026-12-09', None, '2026-12-07'), ('2026-12-08', None, '2026-12-07'),
        ('2026-12-07', None, None), ('2026-12-04', None, None)]
    assert [(item['code'], item['date'], item['pct']['excess']) for item in scores['selection']] == [
        ('600002', '2026-12-09', Decimal('-3.23'))]


def test_capital_scores_book_dedup_independent_of_trade_repeat_key(bound_book):
    """Counterexample & boundaries: cash change, untraded shares change, origin switch, unvalued, same-book qty change."""
    import re
    from datetime import datetime
    from decimal import Decimal
    from a_share_research import capital_recommendations as cap_rec, gate
    from a_share_research.account import ledger as acct_ledger
    from a_share_research.account.reconciliation import Opening, Snapshot, project
    from a_share_research.policy import registry
    from support.policy import scoped_parameters as risk_policy
    from support.templates import render as render_template

    _, conn, principal, directory, sha = bound_book
    params = risk_policy(max_position_risk_pct=6, max_portfolio_risk_pct=18) | dict(drawdown_halt_amount=15000, slippage_bps=10)
    manifest = registry.register(conn, params)
    active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='book-indep-policy', reason='test')

    def save(close_day: str, held: dict[str, int], cash: str, legs: list[dict], difference: str | None, *,
             origin_host: bool = False, valid_until: str = '2026-12-31', sim_legs: list[dict] | None = None,
             executed_override: list[int] | None = None):
        holdings = {code: cap_rec.PricedHolding(n, n, Decimal('8'), 'A', Decimal('10')) for code, n in held.items()}
        snap = cap_rec.Snapshot(
            as_of=datetime.fromisoformat(f'{close_day}T15:00:00+08:00'), account_scope='real', cash=Decimal(cash),
            total_assets=Decimal('10000'), holdings=holdings,
            candidate_closes={'600002': Decimal('20')}, ready_codes=('600002',), pool_high_water=Decimal('10000'),
            pool_drawdown=Decimal('0'), identity=manifest['identity'], activation_id=active['id'],
            evidence_refs={'report_ids': [], 'monitor_evaluation_ids': []})
        ruling_legs = []
        for i, leg in enumerate(legs):
            executed = leg['shares'] if executed_override is None else executed_override[i]
            status = 'executable' if executed > 0 else 'rejected'
            item = dict(index=i, side=leg['side'], code=leg['code'], requested_shares=leg['shares'],
                        executed_shares=executed, status=status)
            if status == 'rejected':
                item['detail'] = '无可执行量'
            ruling_legs.append(item)
        reductions = {'600001': {'required_shares': legs[0]['shares']}} if origin_host else {}
        saved = cap_rec.save(
            conn, request_id=cap_rec.task_key('real', close_day), created_by=principal.key_id, snapshot=snap,
            proposal=dict(decision='change', holdings={code: dict(reason='调整') for code in held},
                          changes=[dict(legs=legs, funding_source='减持回款', destination='现金', reason_vs_keep='示例',
                                        invalidating_evidence='证伪', valid_until=valid_until)]),
            ruling=dict(legs=ruling_legs, reductions=reductions, cash_after=float(cash), total_stop_risk_pct=5.0),
            candidate_codes=snap.candidate_closes, close_day=close_day)
        if difference is None:
            return
        conn.execute('INSERT INTO capital_simulations(recommendation_id, account_id, state) VALUES (?,?,?)',
                     (saved['id'], 'a', gate.canonical(dict(result=dict(
                         legs=list(sim_legs or []), trades=[], first_fill=close_day, finished=False, checkpoints={},
                         mark=dict(date='2026-12-12', adopt_assets='10000.00', hold_assets='10000.00', difference=difference))))))

    pick = lambda fill_day, excess: dict(
        index=1, side='buy', code='600002', shares=100, status='filled', peers=dict(batch_id=3, group='Q20'),
        selection=dict(date=fill_day, checkpoints={},
                       mark=dict(date='2026-12-12', stock='0.0500', pool='0.0200', top='0.0300', excess=excess)))

    # 1–2. Counterexample (cash only changes: 10000 -> 12000) with identical 800-share held 600001 sell (100 then 200).
    # Must sum 10 + 20 = 30, without marking 12-02 as repeat_of, while 12-02 still extends 12-01's owner trade window.
    save('2026-12-01', {'600001': 800}, '10000', [dict(side='sell', code='600001', shares=100)], '10.00',
         valid_until='2026-12-02')
    save('2026-12-02', {'600001': 800}, '12000', [dict(side='sell', code='600001', shares=200)], '20.00',
         valid_until='2026-12-10')
    # 3. Same book as 12-02 (800 shares, cash 12000), different sell quantity (100): must NOT be summed again.
    save('2026-12-03', {'600001': 800}, '12000', [dict(side='sell', code='600001', shares=100)], '50.00',
         valid_until='2026-12-10')
    # 4. Untraded holding 600003 changes (new book, same traded key): must be summed (+40 -> AI=70).
    save('2026-12-04', {'600001': 800, '600003': 300}, '12000', [dict(side='sell', code='600001', shares=100)], '40.00',
         valid_until='2026-12-10')
    # 5. Origin switches from ai to host on identical holdings+cash+key: must be summed under host (+15).
    save('2026-12-05', {'600001': 800, '600003': 300}, '12000', [dict(side='sell', code='600001', shares=100)], '15.00',
         origin_host=True, valid_until='2026-12-10')
    # 6–8. Unvalued (None) and unexecutable (0 shares) on a new book claim nothing; 12-08 claims it (+25 -> AI=95);
    # 12-09 unvalued after 12-08 stays unvalued without falsely contradicting totals.
    save('2026-12-06', {'600001': 800, '600003': 200}, '12000', [dict(side='sell', code='600001', shares=100)], None,
         executed_override=[0], valid_until='2026-12-10')
    save('2026-12-07', {'600001': 800, '600003': 200}, '12000', [dict(side='sell', code='600001', shares=100)], None,
         valid_until='2026-12-10')
    save('2026-12-08', {'600001': 800, '600003': 200}, '12000', [dict(side='sell', code='600001', shares=100)], '25.00',
         valid_until='2026-12-10')
    save('2026-12-09', {'600001': 800, '600003': 200}, '12000', [dict(side='sell', code='600001', shares=100)], None,
         valid_until='2026-12-10')
    # 9–10. Historical selection comparison dedup stays on traded key even when cash changes (both counted in totals: +5 + +7 = +12 -> AI=107).
    save('2026-12-10', {'600001': 800}, '13000', [dict(side='buy', code='600002', shares=100, framework='A')], '5.00',
         valid_until='2026-12-15', sim_legs=[pick('2026-12-11', '0.0300')])
    save('2026-12-11', {'600001': 800}, '14000', [dict(side='buy', code='600002', shares=100, framework='A')], '7.00',
         valid_until='2026-12-15', sim_legs=[pick('2026-12-12', '0.0900')])

    # Owner sells 100 shares of 600001 on 2026-12-09: matches 12-01's root leg through 12-02's extended valid_until window.
    state = acct_ledger.state(conn, principal, 'a')
    trade = event('sell', code='600001', shares=100, price='10', broker_id='ext-match', occurred_at='2026-12-09T10:00:00+08:00')
    after = project(Opening.model_validate(state['projection']), [trade])
    snap = Snapshot(
        positions=after.positions, cash=after.cash,
        market_values={c: Decimal(10) * n for c, n in after.positions.items()},
        total_assets=after.cash + sum(Decimal(10) * n for n in after.positions.values()),
    )
    receipt = acct_ledger.submit(conn, principal, 'a', acct_ledger.Batch(
        expected_version=state['version'], events=[trade], evidence_hashes=[sha], snapshot=snap), directory)
    assert receipt['status'] == 'posted', receipt

    scores = overview.capital_scores(conn, 'real')
    assert scores['totals']['ai']['latest'] == Decimal('107.00')
    assert scores['totals']['host']['latest'] == Decimal('15.00')
    by_day = {row['close_day']: (row['repeat_of'], row['same_book_as']) for row in scores['rows']}
    assert by_day == {
        '2026-12-01': (None, None),
        '2026-12-02': (None, None),
        '2026-12-03': ('2026-12-02', None),
        '2026-12-04': (None, None),
        '2026-12-05': (None, None),
        '2026-12-06': (None, None),
        '2026-12-07': (None, None),
        '2026-12-08': (None, None),
        '2026-12-09': (None, None),
        '2026-12-10': (None, None),
        '2026-12-11': (None, None),
    }
    # Historical selection comparison keeps first valued pick per traded key.
    assert [(item['code'], item['date'], item['pct']['excess']) for item in scores['selection']] == [
        ('600002', '2026-12-11', Decimal('3.00'))]
    # Owner trade matching stayed independent of money-book dedup: 12-09 sell matched 12-01 via extended window.
    assert scores['owner_activity']['unmatched_trades']['count'] == 0
    # Rendered nav table matches totals: 12-02 has no "不计入合计", 12-03 shows "重复 2026-12-02，不计入合计".
    html = re.sub(r'\s+', ' ', render_template('nav.html', view=None, scores=scores, error=None, start='', end='', session=None))
    row_1202 = html.split('<th scope="row"><span class="date">2026-12-02</span></th>')[1].split('</tr>')[0]
    row_1203 = html.split('<th scope="row"><span class="date">2026-12-03</span></th>')[1].split('</tr>')[0]
    assert '不计入合计' not in row_1202
    assert '重复' in row_1203 and '2026-12-02' in row_1203 and '不计入合计' in row_1203


def test_capital_scores_split_vs_single_sell_share_ai_book_but_keep_distinct_trade_keys(bound_book):
    from datetime import datetime
    from decimal import Decimal
    from a_share_research import capital_recommendations as cap_rec, gate
    from a_share_research.account import ledger as acct_ledger
    from a_share_research.account.reconciliation import Opening, Snapshot, project
    from a_share_research.policy import registry
    from support.policy import scoped_parameters as risk_policy

    _, conn, principal, directory, sha = bound_book
    params = risk_policy(max_position_risk_pct=9, max_portfolio_risk_pct=20) | dict(drawdown_halt_amount=15000, slippage_bps=10)
    manifest = registry.register(conn, params)
    active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='split-key-policy', reason='test')

    def save_day(close_day: str, leg_shares: list[int], difference: str, valid_until: str):
        snap = cap_rec.Snapshot(
            as_of=datetime.fromisoformat(f'{close_day}T15:00:00+08:00'),
            account_scope='real', cash=Decimal('5000'), total_assets=Decimal('10000'),
            holdings={'600001': cap_rec.PricedHolding(500, 500, Decimal('8'), 'A', Decimal('10'))},
            candidate_closes={}, ready_codes=(), pool_high_water=Decimal('10000'), pool_drawdown=Decimal('0'),
            identity=manifest['identity'], activation_id=active['id'],
            evidence_refs={'report_ids': [], 'monitor_evaluation_ids': []},
        )
        legs = [dict(side='sell', code='600001', shares=s) for s in leg_shares]
        ruling_legs = [
            dict(index=i, side='sell', code='600001', requested_shares=s, executed_shares=s, status='executable')
            for i, s in enumerate(leg_shares)
        ]
        saved = cap_rec.save(
            conn, request_id=cap_rec.task_key('real', close_day), created_by=principal.key_id, snapshot=snap,
            proposal=dict(decision='change', holdings={'600001': dict(reason='减仓')},
                          changes=[dict(legs=legs, funding_source='减持', destination='现金',
                                        reason_vs_keep='示例', invalidating_evidence='无', valid_until=valid_until)]),
            ruling=dict(legs=ruling_legs, reductions={'600001': {'required_shares': 100}},
                        cash_after=7000.0, total_stop_risk_pct=5.0),
            candidate_codes=snap.candidate_closes, close_day=close_day,
        )
        conn.execute('INSERT INTO capital_simulations(recommendation_id, account_id, state) VALUES (?,?,?)',
                     (saved['id'], 'a', gate.canonical(dict(result=dict(
                         legs=[], trades=[], first_fill=close_day, finished=False, checkpoints={},
                         mark=dict(date=close_day, adopt_assets='10000.00', hold_assets='10000.00', difference=difference))))))

    # Pre-position ledger to hold 500 shares before the recommendations are frozen.
    init_state = acct_ledger.state(conn, principal, 'a')
    prep_buy = event('buy', code='600001', shares=400, price='10', broker_id='prep-400', occurred_at='2026-11-30T10:00:00+08:00')
    prep_after = project(Opening.model_validate(init_state['projection']), [prep_buy])
    prep_snap = Snapshot(positions=prep_after.positions, cash=prep_after.cash,
                         market_values={c: Decimal(10) * n for c, n in prep_after.positions.items()},
                         total_assets=prep_after.cash + sum(Decimal(10) * n for n in prep_after.positions.values()))
    assert acct_ledger.submit(conn, principal, 'a', acct_ledger.Batch(
        expected_version=init_state['version'], events=[prep_buy], evidence_hashes=[sha], snapshot=prep_snap),
        directory)['status'] == 'posted'

    # Day 1: split 100+100 (valid until 12-02, expired on 12-03). Day 2: single 200 on same book (valid until 12-05).
    save_day('2026-12-01', [100, 100], '12.00', '2026-12-02')
    save_day('2026-12-02', [200], '25.00', '2026-12-05')

    # Owner sells 200 on 2026-12-03: matches day 2's single-leg window, NOT day 1's expired split-leg window.
    state = acct_ledger.state(conn, principal, 'a')
    trade = event('sell', code='600001', shares=200, price='10', broker_id='single-only', occurred_at='2026-12-03T10:00:00+08:00')
    after = project(Opening.model_validate(state['projection']), [trade])
    snap = Snapshot(positions=after.positions, cash=after.cash,
                    market_values={c: Decimal(10) * n for c, n in after.positions.items()},
                    total_assets=after.cash + sum(Decimal(10) * n for n in after.positions.values()))
    assert acct_ledger.submit(conn, principal, 'a', acct_ledger.Batch(
        expected_version=state['version'], events=[trade], evidence_hashes=[sha], snapshot=snap), directory)['status'] == 'posted'

    scores = overview.capital_scores(conn, 'real')
    assert scores['totals']['ai']['latest'] == Decimal('12.00')
    by_day = {r['close_day']: (r['origin'], r['repeat_of'], r['same_book_as']) for r in scores['rows']}
    assert by_day == {'2026-12-01': ('ai', None, None), '2026-12-02': ('ai', None, '2026-12-01')}
    # Because trade repeat keys preserve leg multiplicity, day 2 did NOT extend day 1's split legs (2 legs expired unmatched).
    assert scores['owner_activity']['unmatched_trades']['count'] == 0
    assert scores['owner_activity']['unexecuted_legs_count'] == 2


def test_capital_scores_split_partial_pending_and_strict_basis_gap(bound_book):
    from datetime import date, datetime, timedelta
    from decimal import Decimal
    from a_share_research import capital_recommendations as cap_rec, gate
    from a_share_research.account import ledger as acct_ledger
    from a_share_research.account.reconciliation import Opening, Snapshot, project
    from a_share_research.policy import registry
    from support.policy import scoped_parameters as risk_policy

    _, conn, principal, directory, sha = bound_book
    params = risk_policy(max_position_risk_pct=6, max_portfolio_risk_pct=18) | dict(drawdown_halt_amount=15000, slippage_bps=10)
    manifest = registry.register(conn, params)
    active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='split-policy', reason='test')

    def save_change(close_day: str, total_assets: str, holding_shares: int, legs: list[dict], *,
                    valid_until: str, sim_result: dict | None = None):
        snap = cap_rec.Snapshot(
            as_of=datetime.fromisoformat(f'{close_day}T15:00:00+08:00'),
            account_scope='real',
            cash=Decimal('10000'),
            total_assets=Decimal(total_assets),
            holdings={'600001': cap_rec.PricedHolding(holding_shares, holding_shares, Decimal('8'), 'A', Decimal('10'))},
            candidate_closes={'600002': Decimal('20'), '600003': Decimal('15')}, ready_codes=('600002', '600003'),
            pool_high_water=Decimal(total_assets),
            pool_drawdown=Decimal('0'),
            identity=manifest['identity'],
            activation_id=active['id'],
            evidence_refs={'report_ids': [], 'monitor_evaluation_ids': []},
        )
        proposal = dict(
            decision='change',
            holdings={'600001': dict(reason='调整')},
            changes=[dict(legs=legs, funding_source='现金', destination='调整', reason_vs_keep='示例',
                          invalidating_evidence='证伪', valid_until=valid_until)],
        )
        ruling_legs = [
            dict(index=i, side=leg['side'], code=leg['code'], requested_shares=leg['shares'],
                 executed_shares=leg['shares'], status='executable')
            for i, leg in enumerate(legs)
        ]
        saved = cap_rec.save(
            conn,
            request_id=cap_rec.task_key('real', close_day),
            created_by=principal.key_id,
            snapshot=snap,
            proposal=proposal,
            ruling=dict(legs=ruling_legs, reductions={}, cash_after=10000.0, total_stop_risk_pct=5.0),
            candidate_codes=snap.candidate_closes,
            close_day=close_day,
        )
        if sim_result is not None:
            conn.execute('INSERT INTO capital_simulations(recommendation_id, account_id, state) VALUES (?,?,?)',
                         (saved['id'], 'a', gate.canonical(dict(result=sim_result))))

    def make_sim(mark_date: str, adopt_assets: str, hold_assets: str, diff: str):
        return dict(
            legs=[dict(index=0, side='buy', code='600002', shares=200, status='filled')],
            trades=[], first_fill=mark_date, finished=False,
            mark=dict(date=mark_date, adopt_assets=adopt_assets, hold_assets=hold_assets, difference=diff),
            checkpoints={},
        )

    # 1. Zero-base simulation: contributes to totals (RMB) but excluded from weighted_mean_pct, and share is None.
    save_change('2026-11-10', '0', 100, [dict(side='sell', code='600001', shares=100)],
                valid_until='2026-11-11',
                sim_result=make_sim('2026-11-12', '500.00', '0.00', '500.00'))
    # 2. Root recommendation with expired window unless extended by repeat (different share count).
    save_change('2026-11-12', '10000', 200,
                [dict(side='sell', code='600001', shares=50),
                 dict(side='buy', code='600002', shares=200, framework='A')],
                valid_until='2026-11-13')
    save_change('2026-11-13', '10000', 200,
                [dict(side='sell', code='600001', shares=50),
                 dict(side='buy', code='600002', shares=150, framework='A')],
                valid_until='2026-11-16')
    # 3. Latest simulated recommendation on 2026-11-17 (distinct holding_shares=300 so not repeat_of).
    save_change('2026-11-17', '20000', 300,
                [dict(side='buy', code='600002', shares=200, framework='A')],
                valid_until='2026-11-19',
                sim_result=make_sim('2026-11-20', '20400.00', '20000.00', '400.00'))
    # 4. Active pending leg (future valid_until, simulation=None) must count as pending, not expired unexecuted.
    future_valid = (date.today() + timedelta(days=3)).isoformat()
    save_change('2026-11-21', '20000', 400,
                [dict(side='buy', code='600003', shares=100, framework='A')],
                valid_until=future_valid)

    state = acct_ledger.state(conn, principal, 'a')
    events = [
        # Matches #2 via repeat window: sell 100 covers 50-share leg (50 excess unmatched @ 10 = 500.00),
        # and split buys 120 + 80 fill 200-share leg.
        event('sell', code='600001', shares=100, price='10', broker_id='s-excess', occurred_at='2026-11-14T10:00:00+08:00'),
        event('buy', code='600002', shares=120, price='20', broker_id='b-split1', occurred_at='2026-11-14T10:05:00+08:00'),
        event('buy', code='600002', shares=80, price='20', broker_id='b-split2', occurred_at='2026-11-15T10:00:00+08:00'),
        # Cleanly follows #3 with split fills (100 + 100 = 200) inside (2026-11-17, 2026-11-20].
        event('buy', code='600002', shares=100, price='20', broker_id='f3-1', occurred_at='2026-11-18T10:00:00+08:00'),
        event('buy', code='600002', shares=100, price='20', broker_id='f3-2', occurred_at='2026-11-19T10:00:00+08:00'),
    ]
    after = project(Opening.model_validate(state['projection']), events)
    snap = Snapshot(
        positions=after.positions, cash=after.cash,
        market_values={c: Decimal(10) * n for c, n in after.positions.items()},
        total_assets=after.cash + sum(Decimal(10) * n for n in after.positions.values()),
    )
    receipt = acct_ledger.submit(conn, principal, 'a', acct_ledger.Batch(
        expected_version=state['version'], events=events, evidence_hashes=[sha], snapshot=snap), directory)
    assert receipt['status'] == 'posted', receipt

    nav_view = dict(days=[
        dict(date='2026-11-17', total_assets='20000.00'),
        dict(date='2026-11-20', total_assets='20550.00'),
    ])
    scores = overview.capital_scores(conn, 'real', nav_view=nav_view)
    # Totals include zero-base (+500 + +400 = +900), while weighted_mean_pct uses only base_assets > 0 (400 / 20000 = 2%).
    assert scores['totals']['ai']['latest'] == Decimal('900.00')
    assert scores['weighted_mean_pct']['ai']['latest'] == Decimal('2')
    assert scores['rows'][-1]['share'] is None  # zero-base row at 2026-11-10

    activity = scores['owner_activity']
    # #1 expired sell (100), #4 pending buy (100), and only 50 excess shares unmatched from #2 sell.
    assert activity['unexecuted_legs_count'] == 1
    assert activity['pending_legs_count'] == 1
    assert activity['unmatched_trades'] == dict(
        count=1, total_amount=Decimal('500.00'),
        items=[dict(date='2026-11-14', side='sell', code='600001', shares=50, amount=Decimal('500.00'))],
    )
    assert activity['execution_basis_gap'] == dict(
        label='执行与模拟口径差',
        start_date='2026-11-17',
        end_date='2026-11-20',
        actual_change=Decimal('550.00'),
        adopt_change=Decimal('400.00'),
        gap=Decimal('150.00'),
        known_differences=[
            '闲置现金模拟自动停放 515800，实盘未买入部分',
            '第二档价格自动模拟止损',
            '复权分红不含红利税',
            '次日开盘价滑点与盘中实际成交价差',
        ],
    )
    assert activity['execution_basis_gap_reason'] is None


def test_monitor_attention_and_detail_surface_concentration_and_prior_close():
    from datetime import date, datetime
    from types import SimpleNamespace
    from policy.helpers import snapshot, stock
    from support.templates import render as render_template

    # 周日读取上周五的两个报价；两家公司属于同一个行业，触发组合集中度提醒。
    day = date(2026, 12, 4)
    holdings = [stock('002050', name='三花智控', price=32), stock('603606', name='东方电缆', price=34)]
    industry = SimpleNamespace(status='ok', value={h.cycle.code: '电气设备' for h in holdings}, error_code=None,
                               freshness_days=0, source='fixture', fetched_at='2026-12-04T15:35:00+08:00')
    options = dict(day=day, quote_day=day, industry_result=industry)
    weekend = snapshot(holdings, **options, now=datetime.fromisoformat('2026-12-06T22:03:48+08:00'))
    fresh = snapshot(holdings, **options)
    for snap, prior_close in ((weekend, True), (fresh, False)):
        result = snap.model_dump(mode='json')
        page = template_filters.monitor_page(result)
        assert page['prior_close'] is prior_close
        assert '行业集中 电气设备' in page['watch'][0][1]
        alerts = overview.attention({'result': result})
        assert alerts['watch'][0] == dict(zip(('who', 'text'), page['watch'][0]))
        view = dict(id=1410, identity='policy:test', activation_id=51, request_id='req-1410',
                    created_at=snap.as_of, capture_context={'source': {'account_version': 5}}, result=result)
        detail = render_template('monitor_detail.html', view=view, session=None)
        assert ('休市或开盘前按最近已完成交易日收盘价计价' in detail) is prior_close
        assert '行业集中 电气设备' in detail


def test_overview_without_active_policy_and_stale_monitor_controls(bound_book, web, owner_request, monkeypatch):
    from a_share_research.policy import domain, identity as policy_identity, registry, service as policy_service
    from support.policy import NOW, observe, scoped_parameters

    path, conn, principal, directory, sha = bound_book
    now = NOW.replace(hour=16)

    def collect(capture, action, database):
        capture.now, capture.quote_day = now, now.date()
        capture.quotes = {'600001': domain.PriceQuote(price=10, quote_date=now.date().isoformat(),
                                                     quote_time='15:00:00', source='sina')}
        return capture

    monkeypatch.setattr(policy_service, '_collect', collect)
    # Before any policy is activated, read-only overview/alerts/holdings_snapshot return empty refs without 500.
    portfolio_empty = overview.portfolio_overview(conn)
    assert portfolio_empty['policy'] is None and portfolio_empty['attention'] is None
    assert '暂无绑定账户的已保存监控评估' in portfolio_empty['gaps']
    assert overview.portfolio_alerts(conn) is None
    assert overview.company_overview(conn, '600001')['policy'] is None
    assert overview.holdings_snapshot(conn, '600001', frozen_at=overview.db.now())['monitor'] is None
    assert web.portfolio_overview(owner_request('/portfolio/overview')).status_code == 200

    manifest = registry.register(conn, scoped_parameters())
    active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='init-policy', reason='test')
    configured = ((path, conn, principal, directory, sha), manifest, active, [])
    receipt = save_monitor(configured, request_id='mon-1')
    assert overview.portfolio_alerts(conn)['path'] == f"/policy/evaluations/{receipt['id']}"
    assert overview.portfolio_overview(conn)['policy']['current'] is True

    # Same policy re-activated (same identity, new activation_id) -> stale across all overview surfaces.
    reactivated = registry.activate(conn, manifest['identity'], expected_id=active['id'], request_id='re-act', reason='refresh')
    assert overview.portfolio_alerts(conn) is None
    portfolio_stale = overview.portfolio_overview(conn)
    assert portfolio_stale['attention'] is None
    assert portfolio_stale['policy']['current'] is False
    assert portfolio_stale['policy']['figures'] is None
    assert '政策启用编号' in portfolio_stale['policy']['stale_reason']
    company_stale = overview.company_overview(conn, '600001')
    assert company_stale['policy']['current'] is False and company_stale['policy']['stop_risk_pct'] is None
    assert overview.holdings_snapshot(conn, '600001', frozen_at=overview.db.now())['monitor'] is None
    assert overview.monitor_detail(conn, receipt['id'])['id'] == receipt['id']
    assert '政策启用编号' in html(web.portfolio_overview(owner_request('/portfolio/overview')))
    assert '政策启用编号' in html(web.company_overview(owner_request('/stock/600001/overview'), '600001'))

    # Fresh monitor under new activation becomes current, then observation invalidates it.
    configured2 = ((path, conn, principal, directory, sha), manifest, reactivated, [])
    receipt2 = save_monitor(configured2, request_id='mon-2')
    assert overview.portfolio_alerts(conn)['path'] == f"/policy/evaluations/{receipt2['id']}"
    observe((path, conn, principal, directory, sha))
    assert overview.portfolio_alerts(conn) is None
    assert overview.portfolio_overview(conn)['policy']['current'] is False

    # No active policy (even with saved monitor rows present) degrades gracefully without raising 500.
    monkeypatch.setattr(policy_identity, 'installed', lambda manifest: False)
    no_policy = overview.portfolio_overview(conn)
    assert no_policy['policy']['current'] is False and '尚未启用有效政策' in no_policy['policy']['stale_reason']
    assert no_policy['attention'] is None
    assert overview.portfolio_alerts(conn) is None
    assert overview.holdings_snapshot(conn, '600001', frozen_at=overview.db.now())['monitor'] is None
    assert web.portfolio_overview(owner_request('/portfolio/overview')).status_code == 200
