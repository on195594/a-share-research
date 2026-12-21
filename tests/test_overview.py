"""Overview, capital scores, navbar/attention rendering, and monitor/company views."""
import copy
from datetime import date, datetime, timedelta
from decimal import Decimal
from html import unescape
import json
import re
from types import SimpleNamespace

from bs4 import BeautifulSoup
import pytest

from a_share_research import capital_recommendations as cap_rec, gate, overview, reading, research_queries, scans, service, template_filters
from a_share_research.account import cycle_store, ledger as acct_ledger
from a_share_research.account.reconciliation import Opening, Snapshot, project
from a_share_research.policy import domain, identity as policy_identity, models, registry, service as policy_service
from a_share_research.tools.registry import Context, invoke
from support.account_analysis import request, rewrite
from support.continuation import BODY, RECORDS, read_body
from support.policy import NOW, run_monitor as save_monitor, scoped_parameters
from support.positions import batch, event, state, submit
from support.scans import AT, CapturedSources, captured_events, enqueue_scan, priced, run_scan
from support.templates import render as render_template
from support.web import page_request


def html(response, status=200):
    assert response.status_code == status and response.media_type == "text/html"
    return unescape(response.body.decode())


@pytest.fixture
def scores_harness(bound_book):
    database, conn, principal, directory, sha = bound_book

    class Harness:
        def __init__(self):
            self.database = database
            self.conn = conn
            self.principal = principal
            self.directory = directory
            self.sha = sha
            self.manifest = None
            self.active = None

        def activate_policy(self, *, max_position_risk_pct=6, max_portfolio_risk_pct=18, request_id='scores-policy'):
            params = scoped_parameters(
                max_position_risk_pct=max_position_risk_pct,
                max_portfolio_risk_pct=max_portfolio_risk_pct,
            ) | dict(drawdown_halt_amount=15000, slippage_bps=10)
            self.manifest = registry.register(conn, params)
            self.active = registry.activate(
                conn, self.manifest['identity'], expected_id=0, request_id=request_id, reason='test',
            )
            return self.manifest, self.active

        def save(self, close_day: str, legs: list[dict], *, scope: str = 'real', cash: str = '10000',
                 total_assets: str = '10000', held: dict[str, int] | None = None,
                 candidate_closes: dict[str, Decimal] | None = None, ready_codes: tuple[str, ...] = ('600002',),
                 origin_host: bool = False, reductions: dict | None = None, valid_until: str = '2026-12-31',
                 executed_override: list[int] | None = None, difference: str | None = None,
                 mark_date: str | None = None, adopt_assets: str | None = None, hold_assets: str | None = None,
                 sim_legs: list[dict] | None = None, checkpoints: dict | None = None,
                 first_fill: str | None = None, sim_result: dict | None = None, reason: str = '调整',
                 refs: dict | None = None):
            if self.manifest is None:
                self.activate_policy()
            held_map = held if held is not None else {'600001': 100}
            cand_map = candidate_closes if candidate_closes is not None else {'600002': Decimal('20')}
            holdings = {
                code: cap_rec.PricedHolding(n, n, Decimal('8'), 'A', Decimal('10'))
                for code, n in held_map.items()
            }
            snap = cap_rec.Snapshot(
                as_of=datetime.fromisoformat(f'{close_day}T15:00:00+08:00'),
                account_scope=scope,
                cash=Decimal(cash),
                total_assets=Decimal(total_assets),
                holdings=holdings,
                candidate_closes=cand_map,
                ready_codes=ready_codes,
                pool_high_water=Decimal(total_assets),
                pool_drawdown=Decimal('0'),
                identity=self.manifest['identity'],
                activation_id=self.active['id'],
                evidence_refs=refs or {'report_ids': [], 'monitor_evaluation_ids': []},
            )
            ruling_legs = []
            for i, leg in enumerate(legs):
                executed = leg['shares'] if executed_override is None else executed_override[i]
                status = 'executable' if executed > 0 else 'rejected'
                item = dict(index=i, side=leg['side'], code=leg['code'], requested_shares=leg['shares'],
                            executed_shares=executed, status=status, cash_delta=executed * (10 if leg['side'] == 'sell' else -20))
                if status == 'rejected':
                    item['detail'] = '无可执行量'
                ruling_legs.append(item)
            resolved_reductions = reductions if reductions is not None else (
                {'600001': {'required_shares': legs[0]['shares']}} if origin_host else {}
            )
            saved = cap_rec.save(
                conn,
                request_id=cap_rec.task_key(scope, close_day),
                created_by=principal.key_id,
                snapshot=snap,
                proposal=dict(
                    decision='change',
                    holdings={code: dict(reason=reason) for code in held_map},
                    changes=[dict(legs=legs, funding_source='现金', destination='调整',
                                  reason_vs_keep='示例', invalidating_evidence='证伪', valid_until=valid_until)],
                ),
                ruling=dict(legs=ruling_legs, reductions=resolved_reductions, cash_after=float(cash), total_stop_risk_pct=5.0),
                candidate_codes=snap.candidate_closes,
                close_day=close_day,
            )
            if sim_result is None and difference is not None:
                sim_result = dict(
                    legs=list(sim_legs or []),
                    trades=[],
                    first_fill=first_fill or mark_date or close_day,
                    finished=False,
                    mark=dict(
                        date=mark_date or close_day,
                        adopt_assets=adopt_assets or str(Decimal(total_assets) + Decimal(difference)),
                        hold_assets=hold_assets or f'{Decimal(total_assets):.2f}',
                        difference=difference,
                    ),
                    checkpoints=checkpoints or {},
                )
            if sim_result is not None:
                conn.execute('INSERT INTO capital_simulations(recommendation_id, account_id, state) VALUES (?,?,?)',
                             (saved['id'], 'a', gate.canonical(dict(result=sim_result))))
            return saved

        def post(self, events: list, *, voids: tuple[int, ...] = (), price: Decimal = Decimal('10')):
            cur_state = acct_ledger.state(conn, principal, 'a')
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
                after = project(Opening.model_validate(cur_state['projection']), events)
            snap = Snapshot(
                positions=after.positions,
                cash=after.cash,
                market_values={c: price * n for c, n in after.positions.items()},
                total_assets=after.cash + sum(price * n for n in after.positions.values()),
            )
            receipt = acct_ledger.submit(conn, principal, 'a', acct_ledger.Batch(
                expected_version=cur_state['version'], events=events, void_event_ids=list(voids),
                evidence_hashes=[sha], snapshot=snap), directory)
            assert receipt['status'] == 'posted', receipt
            return receipt

    return Harness()


def test_owner_scan_routes_return_json_to_browser(web, owner_request, bound_book):
    scan_id = enqueue_scan(web.conn)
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
    assert '评估基于账户版本 0，账本已更新到版本 2' in html(web.home(owner_request('/portfolio/overview')))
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
    current = research_queries.company_card(conn, code)['current']
    assert current['last_close_date'] and current['current_zone']
    assert company['research']['current'] == {k: current[k] for k in ('last_close', 'last_close_date', 'current_zone')}
    pending = {e['id']: e['review']['state'] for e in research_queries.open_events(conn, code)}
    assert pending
    assert pending.items() <= {e['id']: e['review']['state'] for e in company['announcements'] if e['review']}.items()
    assert all(e['id'] in {row['id'] for row in scan['events'] if row['code'] == code}
               for e in company['announcements'])
    assert overview.portfolio_overview(conn)['holdings'] is None

    path = f'/stock/{code}/overview'
    page = html(web.stock_page(owner_request(f'/stock/{code}'), code))
    research = company['research']
    announcement = company['announcements'][0]
    for value in (research['verdict'], reading.without_verdict(research['summary'], research['verdict']), research['current']['current_zone'],
                  research['current']['last_close_date'], research['zone_note'], research['period'], research['path'],
                  announcement['title'], announcement['source_url'], *company['account_gaps']):
        assert value in page
    assert path not in page


def test_company_bookmarks_and_json_negotiation(server):
    _, client, url = server
    path = '/stock/600002/overview'
    assert client.get(path).headers['location'] == '/login'
    assert client.get(path + '?format=json').headers['location'] == '/login'
    client.post('/auth/dev', headers={'Origin': url})
    moved = client.get(path)
    assert moved.status_code == 301 and moved.headers['location'] == '/stock/600002'
    assert 'Accept' in moved.headers['vary']
    data = client.get(path + '?format=json')
    assert data.status_code == 200 and data.json()['code'] == '600002'
    assert data.json()['path'] == '/stock/600002' and data.json()['evidence_path'] == '/stock/600002#evidence-600002'
    assert client.get(path, headers={'Accept': 'application/json'}).json() == data.json()
    assert client.get('/stock/abc/overview?format=json').status_code == 422
    assert client.get('/stock/abc').status_code == 404


def test_company_page_uses_blind_judgment_and_keeps_holdings_without_reports(bound_book, web, owner_request):
    from a_share_research import db
    from support.continuation import insert_captured_report
    from support.financials import build

    _, conn, *_ = bound_book

    def visit(code, status=200, report=None):
        return html(web.stock_page(owner_request(f'/stock/{code}'), code, report), status)

    assert '还没有研究过' in visit('600002', 404)
    held = visit('600001')
    assert '100 股' in held and '暂无通过复核的研究报告' in held and '开始研究' in held
    for code, aware in [('600001', False), ('600001', True), ('600002', False), ('600003', True)]:
        run = db.create_run(conn, code, status='done', payload={'holdings_context': aware})
        body = {'summary': '知仓结论' if aware else '核对回款速度',
                'table': [dict(id='T.cash', label='货币资金', unit='亿元', values={'2026-09-30': '99' if aware else '13'})]}
        if code != '600002':
            body['series'] = build()
        insert_captured_report(conn, run, code, '知仓样本' if aware else '盲研样本', '2026-09-30', True, '需要谨慎', body)
    held = visit('600001')
    assert held.count('核对回款速度') == 1 and '知仓结论' not in held and '知仓样本' not in held
    assert held.index('100 股') < held.index('核对回款速度') < held.index('待补证据与公告') < held.index('知仓研究')
    anchors = ['card-600001', 'evidence-600001', 'vitals', 'records']
    sections = BeautifulSoup(held, 'html.parser').find_all(id=anchors)
    assert [section['id'] for section in sections] == anchors and '重新研究' in held
    unheld = visit('600002')
    assert '核对回款速度' in unheld and '当前持仓' not in unheld and '账户来源' not in unheld
    aware = visit('600003')
    assert '知仓研究' in aware and '知仓结论' not in aware and '知仓样本' not in aware and '阅读完整报告' not in aware
    assert '保存的经营序列' in held
    assert 'id="vitals"' not in aware and 'id="vitals"' not in unheld
    assert '这份报告不属于当前公司' in visit('600001', 404, report=39)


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
    scan_id = enqueue_scan(conn)
    disclosure = captured_events(CapturedSources(), code)[0]
    conn.execute(
        "INSERT INTO scan_events(scan_id,code,doc_key,title,announced,url,kind,severity,detected_at,action) "
        "VALUES (?,?,?,?,?,?,?,?,?,'deferred')",
        (scan_id, code, disclosure['doc_key'], disclosure['title'], disclosure['announced'],
         disclosure['url'], disclosure['kind'], disclosure['severity'], AT),
    )
    stock = html(web.stock_page(owner_request(f'/stock/{code}'), code))
    assert disclosure['title'] in stock and '待补证据与公告' in stock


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
    assert view['policy']['path'] == evaluation_path
    # The fixture evaluation is unpriced: the stop line shows without a distance until a quote values the holding.
    assert holding['policy']['stop_distance_pct'] is None
    captured = evaluation['result']['holdings'][0]
    priced = evaluation | {'result': evaluation['result'] | {'holdings': [
        captured | {'market_value': captured['shares'] * 24, 'stop_loss_15': '25'}]}}
    assert overview._policy(priced, holding['position'], current=True)['stop_distance_pct'] == pytest.approx(-4)

    for endpoint, path, args, data in (
        (web.home, '/', (), view),
        (web.home, portfolio_path, (), view),
        (web.company_overview, company_path, (code,), invoke(ctx, 'research_company_overview', {'code': code})['data']),
        (web.monitor_detail, evaluation_path, (evaluation['id'],), evaluation),
        (web.receipt_detail, receipt_path, (posted['receipt_id'],), posted),
    ):
        anonymous = endpoint(page_request(path), *args)
        assert anonymous.status_code == 303 and anonymous.headers['location'] == '/login'
        response = endpoint(owner_request(path, accept='application/json'), *args)
        assert response.media_type == 'application/json' and json.loads(response.body) == data
    assert web.home(owner_request(portfolio_path, accept='application/json, */*')).media_type == 'application/json'

    portfolio = html(web.home(owner_request('/')))
    for dashboard in (portfolio, html(web.home(owner_request(portfolio_path)))):
        for anchor in ('decision-title', 'portfolio-todo', 'portfolio-holdings'):
            assert dashboard.count(f'id="{anchor}"') == 1
        assert 'href="/portfolio/overview"' not in dashboard
    company = html(web.stock_page(owner_request(f'/stock/{code}'), code))
    assert f'href="/stock/{code}"' in portfolio and company_path not in portfolio
    assert f'id="evidence-{code}"' in company
    for page in (portfolio, company):
        for value in (code, evaluation_path, receipt_path, latest['path'], *holding['gaps']):
            assert value in page
    assert evaluation['result']['as_of'][:10] in portfolio and evaluation['identity'] not in portfolio  # identity lives on the evaluation page
    assert '前收盘价 · 补充有效的前收盘价' in company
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
    assert overview.portfolio_overview(conn)['attention'] is not None
    assert invoke(ctx, 'account_portfolio_overview', {})['data']['attention'] is not None
    bought = submit(book, batch(book, [event(shares=100, price='12', broker_id='second-buy',
                                             occurred_at='2026-11-03T10:00:00+08:00')], cash='8800'))
    assert bought['status'] == 'posted', bought
    # A snapshot-only receipt keeps version 0, which the evaluation priced; after the trade its alerts no longer describe the holdings, on any surface.
    assert overview.portfolio_overview(conn)['attention'] is None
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
    receipt = save_monitor(configured)

    sleeve_company = overview.company_overview(conn, '515800')
    assert sleeve_company['held'] is True and sleeve_company['gaps'] == []
    portfolio = overview.portfolio_overview(conn)
    sleeve_row = next(h for h in portfolio['holdings'] if h['code'] == '515800')
    assert sleeve_row['gaps'] == []
    assert receipt['result']['research']['missing'] == ['600001']


def test_overview_reads_the_ledger_projection_and_detects_a_stale_cost_book(ledger_monitor):
    (_, conn, _, directory, sha), _, _, _ = ledger_monitor
    portfolio = overview.portfolio_overview(conn)
    holding, = portfolio['holdings']
    company = overview.company_overview(conn, holding['code'])
    # Evidence originals are checked by backups and the integrity check, not on every account read.
    (directory / sha).unlink()
    assert overview.portfolio_overview(conn) == portfolio
    assert overview.company_overview(conn, holding['code']) == company
    conn.execute("UPDATE account_books SET cost_projection=json_set(cost_projection,'$.cycles[0].cost_price','999') WHERE account_id='a'")
    stale = overview.company_overview(conn, holding['code'])
    assert stale['held'] is None and stale['account_gaps']


def test_portfolio_todo_groups_alerts_as_the_evaluation_page_does():
    # Shape of evaluations 1054 and 1433: a stop line hit, holding-level reviews and an L3 condition only under watch.
    # The dashboard shares its grouping with MCP. Watch items are outside the to-do count.
    stop_signal = dict(reason_code='price_stop_1', code='000963', price='24.02', stop_price='24.824')
    alerts = {'urgent': [dict(who='华东医药', text='现价跌破第一档止损（低于止损线 3.2%）')],
              'review': [dict(who='紫金矿业', text='L3 持仓论点待核实')],
              'watch': [dict(who='东方电缆', text='观察中')]}
    policy = {'path': '/policy/evaluations/1433', 'as_of': '2026-12-07T10:29:12+08:00', 'account_version': 5,
              'current': True, 'stale_reason': None, 'escalations': [], 'data_gaps': []}
    held = {'policy': None, 'research': None, 'held': True, 'position': None, 'gaps': [], 'announcements': []}
    lines = {'stop_risk_pct': None, 'stop_price': 24.824, 'stop_distance_pct': -3.08}
    view = {'holdings': [held | {'code': '002050', 'name': '三花智控', 'policy': policy | lines,
                                 'research': {'add_threshold': 23.2, 'add_distance_pct': 3.71}},
                         held | {'code': '601899', 'name': '紫金矿业',
                                 'policy': policy | {'stop_risk_pct': None, 'stop_price': 20.37, 'stop_distance_pct': None},
                                 'research': {'add_threshold': 21.5, 'add_distance_pct': None}}],
            'policy': policy, 'attention': alerts, 'account': None, 'gaps': []}
    page = re.sub(r'\s+', ' ', unescape(render_template('home.html', view=view, session=None)))
    # Levels in order: account actions, then what waits on the owner (stop lines first), then the holdings.
    todo = page.index('id="portfolio-todo"')
    holdings = page.index('>持仓 <span class="small muted">2 家')
    soup = BeautifulSoup(page, 'html.parser')
    assert soup.select_one('a[href="#portfolio-todo"]').text == '待处理 2'
    assert soup.select_one('a[href="#portfolio-holdings"]') and soup.select_one('#portfolio-holdings')
    assert page.index('投资政策') < todo < page.index('华东医药</strong> · ') < page.index('紫金矿业</strong> · ') < holdings
    assert '待处理 <span class="count">2</span>' in page and holdings > page.index('东方电缆 · 观察中') > page.index('紫金矿业</strong> · ')
    # A price under its stop line is flagged; the add threshold reads as a distance, not as a signal.
    assert re.search(r'class="num flag">-3\.1%<small>24\.82</small>', page) and '+3.7%<small>23.20</small>' in page
    # A missing quote must not turn a known threshold into a missing price or a zero distance.
    assert '—<small>20.37</small>' in page and '—<small>21.50</small>' in page
    # Stale monitor (newer ledger or switched policy activation) hides figures, metrics, alerts, and link flags.
    ledger_ref = {'version': 6, 'path': '/account/ledger', 'source_updated_at': '2026-11-12T16:41:00+08:00',
                  'latest_receipt': None, 'last_receipt': None}
    policy_switched = policy | {
        'current': False,
        'stale_reason': '评估基于政策启用编号 1，当前已切换至编号 2',
        'figures': {'total_assets': 98424.53, 'cash': 12665.53, 'cash_pct': 12.868,
                    'stop_risk_pct': 14.0898, 'stop_risk_limit_pct': 18, 'priced_at': None},
    }
    stale_variants = [
        (ledger_ref, policy | {'current': False, 'stale_reason': '评估基于账户版本 5，账本已更新到版本 6'},
         '账本已更新到版本 6', ('华东医药 · ', '现价跌破第一档止损（低于止损线 3.2%）', '占 <span class="num">25.0%</span>', '+12.3%', '4.56%')),
        (ledger_ref | {'version': 5}, policy_switched,
         '评估基于政策启用编号 1，当前已切换至编号 2', ('98,425', '占 <span class="num">25.0%</span>', '+12.3%', '4.56%')),
    ]
    for acct_ctx, variant_policy, reason_text, home_leaks in stale_variants:
        stale_company = held | {
            'code': '000963', 'name': '华东医药', 'position': {'shares': 500, 'buy_date': '2026-10-15'},
            'policy': variant_policy | {'weight_pct': 25.0, 'gain_pct': 12.3, 'stop_risk_pct': 4.56, 'escalations': [stop_signal]},
            'research': {'add_threshold': 22.4, 'add_distance_pct': 9.9},
        }
        stale_home = render_template('home.html', view=view | {
            'account': acct_ctx, 'policy': variant_policy, 'attention': None,
            'holdings': [view['holdings'][0], stale_company],
        }, session=None)
        assert '500 股' in stale_home and reason_text in stale_home
        assert '—<small>22.40</small>' in stale_home and '+9.9%' not in stale_home
        for leak in home_leaks:
            assert leak not in stale_home
        stale_detail = render_template('stock.html', code='000963', reports=[],
                                       company_overview=stale_company | {'account': acct_ctx, 'account_gaps': []})
        assert reason_text in stale_detail and '暂无记录' in stale_detail
        assert '现价跌破第一档止损' not in stale_detail and '4.56%' not in stale_detail

    current_detail = render_template(
        'stock.html', code='000963', reports=[],
        company_overview=held | {
            'code': '000963', 'name': '华东医药', 'position': {'shares': 500, 'buy_date': '2026-10-15'},
            'account': ledger_ref | {'version': 5},
            'policy': policy | {'weight_pct': 25.0, 'gain_pct': 12.3, 'stop_risk_pct': 4.56,
                                'escalations': [stop_signal], 'current': True, 'stale_reason': None},
            'account_gaps': [],
        },
        session=None,
    )
    assert '4.56%' in current_detail and '待补证据与公告' in current_detail and '现价跌破第一档止损（低于止损线 3.2%）' in current_detail
    # A trade the ledger refused is the owner's to fix, so it leads the list rather than sitting in the footer.
    refused = {'id': 9, 'status': 'missing_material', 'created_at': '2026-12-03T14:27:32+08:00', 'path': '/account/receipts/9'}
    unposted = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', '', render_template('home.html', session=None, view=view | {
        'account': ledger_ref | {'version': 5, 'latest_receipt': refused,
                                 'last_receipt': {'id': 8, 'created_at': '2026-12-01T11:48:40+08:00', 'path': '/account/receipts/8'}}})))
    assert unposted.index('待处理 3 ') < unposted.index('对账回执 #9 缺少材料，未入账') < unposted.index('华东医药 · ')
    view['policy'] = policy | {'figures': {'total_assets': 98424.53, 'cash': 12665.53, 'cash_pct': 12.868,
                                           'stop_risk_pct': 14.0898, 'stop_risk_limit_pct': 18, 'priced_at': None}}
    view['attention'] = {'urgent': [], 'review': [], 'watch': []}
    view['holdings'] = view['holdings'][:1]
    calm = re.sub(r'\s+', ' ', render_template('home.html', view=view, session=None))
    calm = re.sub(r'<[^>]+>', '', calm)
    assert '暂无待处理事项' in calm
    assert '98,425' in calm and '12.9%' in calm and '14.1%' in calm and '上限 18%' in calm


@pytest.mark.parametrize(('scenario', 'conflict'), [
    ('matched', None),
    ('after_decision', None),
    ('second_stop', '已破第二档止损，裁决未卖出'),
    ('add_at_stop', '已破止损，裁决仍为加仓'),
])
def test_home_projects_decision_responses_against_current_attention(ledger_monitor, web, owner_request, monkeypatch,
                                                                   scenario, conflict):
    (_, conn, principal, _, _), _, active, _ = ledger_monitor
    now = NOW.replace(hour=16, minute=5)
    monkeypatch.setattr(overview.db, 'now', now.isoformat)
    price = Decimal('7.5' if scenario == 'second_stop' else '8.25')
    stop = 'price_stop_2' if scenario == 'second_stop' else 'price_stop_1'

    def collect(capture, action, database):
        capture.now = now + timedelta(minutes=5 if scenario == 'after_decision' else -5)
        capture.quote_day = now.date()
        capture.quotes = {'600001': domain.PriceQuote(price=price, quote_date=now.date().isoformat(),
                                                     quote_time='15:00:00', source='fixture')}
        return capture

    monkeypatch.setattr(policy_service, '_collect', collect)
    item = cap_rec.ReviewItem('R1', '600001', stop, '冻结时止损说明的文字不同', ('600001', stop), True)
    unmatched = cap_rec.ReviewItem('R2', '600001', 'daily_drop', '冻结时跌幅提醒', ('600001', 'daily_drop'), False)
    response = '核对了持仓风险，维持仓位。订单仍在增长'
    review_items = (unmatched,) if scenario == 'after_decision' else (item, unmatched)
    responses = {'R2': '已核对当日跌幅'} | ({'R1': response} if item in review_items else {})
    snapshot = cap_rec.Snapshot(
        as_of=now.replace(hour=15, minute=0), account_scope='real', cash=Decimal('10000'),
        total_assets=Decimal('10000') + price * 100, pool_high_water=Decimal('11000'), pool_drawdown=Decimal('0'),
        holdings={'600001': cap_rec.PricedHolding(100, 100, Decimal('8'), 'A', price)},
        candidate_closes={}, ready_codes=(), addable_codes=('600001',), identity=active['identity'], activation_id=active['id'],
        evidence_refs={'report_ids': []}, review_items=review_items,
    )
    holdings = {'600001': dict(reason='等待下次复核')}
    proposal = dict(decision='keep', changes=[], keep_reason='等待下次复核', holdings=holdings, review_responses=responses)
    ruling = dict(legs=[], cash_after=10000, total_stop_risk_pct=0)
    if scenario == 'add_at_stop':
        leg = dict(side='buy', code='600001')
        proposal = dict(decision='change', holdings=holdings, review_responses=responses,
                        changes=[dict(legs=[leg | {'shares': 100}], funding_source='现金', destination='补仓',
                                      reason_vs_keep='价格已进入买入区间', invalidating_evidence='订单减少',
                                      valid_until='2026-11-12')])
        ruling['legs'] = [leg | dict(index=0, requested_shares=100, executed_shares=100, status='executable')]
    cap_rec.save(conn, request_id='home-review', created_by=principal.key_id, snapshot=snapshot, candidate_codes=(),
                 close_day=now.date().isoformat(), ruling=ruling, proposal=proposal)
    receipt = save_monitor(ledger_monitor)
    view = overview.home_overview(conn)
    stop_row = next(row for row in view['attention']['urgent'] if '止损' in row['text'])
    note, = stop_row['decision_notes']
    assert overview.attention(receipt) == overview.portfolio_overview(conn)['attention']
    assert [entry['id'] for entry in view['remaining_review_items']] == ['R2']
    page = html(web.home(owner_request('/')))
    if scenario == 'after_decision':
        assert note['after_decision'] and '决定之后出现' in page
    else:
        assert note['response'] == response and all(page.count(part) == 1 for part in response.split('。'))
        assert note['conflict'] == conflict and (conflict is None or conflict in page)
        assert '决定回应' in page


def test_home_does_not_mix_two_policy_windows(scores_harness, monkeypatch):
    h = scores_harness
    monkeypatch.setattr(overview.db, 'now', lambda: '2026-11-15T10:00:00+08:00')
    h.save('2026-11-12', [dict(side='buy', code='600002', shares=100, framework='A')])
    save_monitor(((h.database, h.conn, h.principal, h.directory, h.sha), h.manifest, h.active, []))
    # The effective window opens between reads. Neither view can mix policies within a request.
    windows = iter((None, h.active))
    monkeypatch.setattr(overview.account_view, 'active_activation', lambda conn: next(windows, h.active))
    before = overview.home_overview(h.conn)
    assert not before['policy']['current']
    assert before['recommendation']['applicability']['status'] == 'policy_unavailable'
    after = overview.home_overview(h.conn)
    assert after['policy']['current']
    assert after['recommendation']['applicability']['status'] == 'current'


def test_capital_scores_weighted_mean_and_owner_activity(scores_harness):
    h = scores_harness
    h.activate_policy(request_id='scores-policy')

    def sim(mark_date: str, adopt_assets: str, hold_assets: str, diff: str, *, checkpoints: dict | None = None):
        return dict(
            legs=[dict(index=0, side='sell', code='600001', shares=100, status='filled')],
            trades=[], first_fill=mark_date, finished=False,
            mark=dict(date=mark_date, adopt_assets=adopt_assets, hold_assets=hold_assets, difference=diff),
            checkpoints=checkpoints or {},
        )

    # 1. Host reduction (+100 on 10000 base = +1.00%).
    h.save('2026-11-12', [dict(side='sell', code='600001', shares=100)], origin_host=True,
           valid_until='2026-11-16', sim_result=sim('2026-11-20', '10100.00', '10000.00', '100.00'))
    # 2. First AI change (+100 on 10000 base at latest, +50 at 3m).
    h.save('2026-11-13', [dict(side='buy', code='600002', shares=100, framework='A')],
           valid_until='2026-11-16',
           sim_result=sim('2026-11-20', '10100.00', '10000.00', '100.00',
                          checkpoints={'3m': dict(date='2026-11-18', adopt_assets='10050.00',
                                                  hold_assets='10000.00', difference='50.00')}))
    # 3. Repeat of #2 on unchanged 600001 shares: excluded from weighted_mean_pct and not double-counted.
    h.save('2026-11-16', [dict(side='buy', code='600002', shares=100, framework='A')],
           valid_until='2026-11-20', sim_result=sim('2026-11-20', '10999.00', '10000.00', '999.00'))
    # 4. Second distinct AI change on a new book (+500 on 30000 base -> AI latest = (100+500)/(10000+30000)*100 = 1.5%).
    h.save('2026-11-17', [dict(side='sell', code='600001', shares=100), dict(side='buy', code='600002', shares=200, framework='A')],
           total_assets='30000', held={'600001': 200}, valid_until='2026-11-20',
           sim_result=sim('2026-11-20', '30600.00', '30100.00', '500.00'))

    h.post([
        event('buy', code='600002', shares=100, price='10', broker_id='pre', occurred_at='2026-11-12T14:00:00+08:00'),
        event('buy', code='600002', shares=100, price='20', broker_id='m2', occurred_at='2026-11-18T10:00:00+08:00'),
        event('sell', code='600001', shares=100, price='10', broker_id='m4', occurred_at='2026-11-18T10:05:00+08:00'),
        event('buy', code='600003', shares=300, price='10', broker_id='extra', occurred_at='2026-11-19T10:00:00+08:00'),
        event('buy', code='600003', shares=100, price='10', broker_id='void-me', occurred_at='2026-11-19T11:00:00+08:00'),
    ])
    void_id = h.conn.execute("SELECT id FROM account_journal WHERE event LIKE '%\"void-me\"%'").fetchone()[0]
    h.post([], voids=(void_id,))

    nav_view = dict(days=[dict(date='2026-11-17', total_assets='30000.00'), dict(date='2026-11-20', total_assets='30850.00')])
    scores = overview.capital_scores(h.conn, 'real', nav_view=nav_view)
    assert scores['execution_counts'] == {'unexecuted': 1, 'executed': 2, 'partial': 1}
    partial, repeat, first, missed = scores['rows']
    assert partial['execution'] == dict(status='partial', matched_shares=100, total_shares=300, repeat_of=None)
    assert first['execution']['status'] == 'executed'
    assert repeat['execution'] == first['execution'] | {'repeat_of': first['close_day']}
    assert missed['execution']['status'] == 'unexecuted'
    assert scores['execution_totals'] == {
        'unexecuted': {'latest': Decimal('100')}, 'executed': {'latest': Decimal('100'), '3m': Decimal('50')},
        'partial': {'latest': Decimal('500')}}
    for horizon in ['latest', *scores['horizons']]:
        assert sum(v.get(horizon, 0) for v in scores['execution_totals'].values()) == sum(
            v.get(horizon, 0) for v in scores['totals'].values())
    assert scores['weighted_mean_pct']['host']['latest'] == Decimal('1')
    assert scores['weighted_mean_pct']['ai']['latest'] == Decimal('1.5')
    assert scores['weighted_mean_pct']['ai']['3m'] == Decimal('0.5')

    activity = scores['owner_activity']
    assert activity['unmatched_trades'] == dict(
        count=1, total_amount=Decimal('3000.00'),
        items=[dict(date='2026-11-19', side='buy', code='600003', shares=300, amount=Decimal('3000.00'))],
    )
    assert activity['unexecuted_legs_count'] == 2 and activity['pending_legs_count'] == 0
    assert activity['execution_basis_gap'] is None
    assert activity['execution_basis_gap_reason'] == '最新模拟建议存在未全额成交腿，且窗口内存在未匹配建议成交，暂不归因为结构性口径差'
    assert overview.capital_scores(h.conn, 'real')['owner_activity']['execution_basis_gap'] is None

    # Nav page rendering for weighted mean, owner activity suppression, and execution basis gap when followed.
    nav_html = render_template('nav.html', view=None, scores=scores, error=None, start='', end='', session=None)
    soup = BeautifulSoup(nav_html, 'html.parser')
    totals = {card.dt.get_text(strip=True): [dd.get_text(strip=True) for dd in card.find_all('dd')]
              for card in soup.find(attrs={'aria-label': '建议增值合计'}).find_all('div')}
    assert totals['AI 自主 · 至今'] == ['+600.00', '单条加权均值 +1.50%', '3 个月 +50.00（+0.50%）']
    section_text = soup.find(attrs={'aria-labelledby': 'score-title'}).get_text(' ', strip=True)
    assert '部分执行 100/300 股' in section_text and '未执行的建议' in section_text and '+100.00 元' in section_text
    filters = soup.find(attrs={'aria-label': '按实盘执行状态筛选明细'})
    assert filters.get_text(' ', strip=True) == '全部 4 已执行 2 部分执行 1 未执行 1'
    assert [row['data-execution'] for row in soup.select('[aria-label="建议增值"] tbody tr')] == [
        row['execution']['status'] for row in scores['rows']]
    assert '账本未匹配建议成交 1 笔（合计 3,000.00 元）' in section_text
    assert '已过期未匹配执行腿 2 笔' in section_text
    assert '暂不归因为结构性口径差' in section_text and '已知结构性口径差异' not in section_text

    # When followed without unmatched trades or pending legs, nav.html renders execution basis gap.
    followed_scores = overview.capital_scores(h.conn, 'real', nav_view=nav_view) | {
        'owner_activity': {
            **activity,
            'unmatched_trades': dict(count=0, total_amount=Decimal('0.00'), items=[]),
            'unexecuted_legs_count': 0,
            'execution_basis_gap': dict(
                label='执行与模拟口径差', start_date='2026-11-17', end_date='2026-11-20',
                actual_change=Decimal('850.00'), adopt_change=Decimal('500.00'), gap=Decimal('350.00'),
                known_differences=[
                    '闲置现金模拟自动停放 515800，实盘未买入部分',
                    '第二档价格自动模拟止损',
                    '复权分红不含红利税',
                    '次日开盘价滑点与盘中实际成交价差',
                ],
            ),
            'execution_basis_gap_reason': None,
        },
    }
    followed_html = render_template('nav.html', view=None, scores=followed_scores, error=None, start='', end='', session=None)
    followed_text = BeautifulSoup(followed_html, 'html.parser').find(attrs={'aria-labelledby': 'score-title'}).get_text(' ', strip=True)
    assert '账本未匹配建议成交 0 笔' in followed_text and '执行与模拟口径差' in followed_text
    for gap_name in ('闲置现金模拟自动停放 515800，实盘未买入部分', '第二档价格自动模拟止损', '复权分红不含红利税', '次日开盘价滑点与盘中实际成交价差'):
        assert gap_name in followed_text


def test_capital_scores_sum_each_unexecuted_book_once(scores_harness):
    h = scores_harness
    h.activate_policy(request_id='book-policy')

    def save_book(close_day, held, cash, sells, difference, sim_legs=()):
        legs = [*(dict(side='sell', code=code, shares=100) for code in sells),
                dict(side='buy', code='600002', shares=100, framework='A')]
        h.save(close_day, legs, cash=cash, held=held, difference=difference, mark_date='2026-12-11',
               adopt_assets='10000.00', hold_assets='10000.00', sim_legs=sim_legs, reason='换仓')

    book_holdings = {'600001': 800, '600003': 500}
    save_book('2026-12-04', book_holdings, '18571.11', ['600001', '600003'], None)
    save_book('2026-12-07', book_holdings, '18571.11', ['600001', '600003'], '450.44')
    pick = dict(index=1, side='buy', code='600002', shares=100, status='filled', peers=dict(batch_id=3, group='Q20'),
                selection=dict(date='2026-12-09', checkpoints={},
                               mark=dict(date='2026-12-11', stock='0.0172', pool='0.0495', top='0.0444', excess='-0.0323')))
    save_book('2026-12-08', book_holdings, '18571.11', ['600001'], '278.26', [pick])
    save_book('2026-12-09', book_holdings, '18571.110', ['600003'], '162.47')
    save_book('2026-12-10', book_holdings, '18571.11', ['600001', '600003'], '310.00')
    save_book('2026-12-11', book_holdings | {'600001': 400}, '28455.16', ['600001'], '-147.12')

    scores = overview.capital_scores(h.conn, 'real')
    assert scores['execution_counts'] == {'unknown': 6}
    assert '缺少' in scores['owner_activity']['missing_reason']
    assert scores['execution_totals']['unknown'] == scores['totals']['ai']
    assert scores['totals']['ai']['latest'] == Decimal('303.32')
    assert scores['weighted_mean_pct']['ai']['latest'] == Decimal('1.5166')
    assert [(row['close_day'], row['repeat_of'], row['same_book_as']) for row in scores['rows']] == [
        ('2026-12-11', None, None), ('2026-12-10', '2026-12-07', None),
        ('2026-12-09', None, '2026-12-07'), ('2026-12-08', None, '2026-12-07'),
        ('2026-12-07', None, None), ('2026-12-04', None, None)]
    assert [(item['code'], item['date'], item['pct']['excess']) for item in scores['selection']] == [
        ('600002', '2026-12-09', Decimal('-3.23'))]


def test_capital_scores_book_dedup_independent_of_trade_repeat_key(scores_harness):
    """Counterexample & boundaries: cash change, untraded shares change, origin switch, unvalued, same-book qty change."""
    h = scores_harness
    h.activate_policy(request_id='book-indep-policy')

    def pick(fill_day, excess):
        return dict(
            index=1, side='buy', code='600002', shares=100, status='filled', peers=dict(batch_id=3, group='Q20'),
            selection=dict(date=fill_day, checkpoints={},
                           mark=dict(date='2026-12-12', stock='0.0500', pool='0.0200', top='0.0300', excess=excess)))

    def save_day(close_day, held, cash, legs, difference, **kw):
        h.save(close_day, legs, held=held, cash=cash, difference=difference, mark_date='2026-12-12',
               adopt_assets='10000.00', hold_assets='10000.00', **kw)

    save_day('2026-12-01', {'600001': 800}, '10000', [dict(side='sell', code='600001', shares=100)], '10.00', valid_until='2026-12-02')
    save_day('2026-12-02', {'600001': 800}, '12000', [dict(side='sell', code='600001', shares=200)], '20.00', valid_until='2026-12-10')
    save_day('2026-12-03', {'600001': 800}, '12000', [dict(side='sell', code='600001', shares=100)], '50.00', valid_until='2026-12-10')
    save_day('2026-12-04', {'600001': 800, '600003': 300}, '12000', [dict(side='sell', code='600001', shares=100)], '40.00', valid_until='2026-12-10')
    save_day('2026-12-05', {'600001': 800, '600003': 300}, '12000', [dict(side='sell', code='600001', shares=100)], '15.00', origin_host=True, valid_until='2026-12-10')
    save_day('2026-12-06', {'600001': 800, '600003': 200}, '12000', [dict(side='sell', code='600001', shares=100)], None, executed_override=[0], valid_until='2026-12-10')
    save_day('2026-12-07', {'600001': 800, '600003': 200}, '12000', [dict(side='sell', code='600001', shares=100)], None, valid_until='2026-12-10')
    save_day('2026-12-08', {'600001': 800, '600003': 200}, '12000', [dict(side='sell', code='600001', shares=100)], '25.00', valid_until='2026-12-10')
    save_day('2026-12-09', {'600001': 800, '600003': 200}, '12000', [dict(side='sell', code='600001', shares=100)], None, valid_until='2026-12-10')
    save_day('2026-12-10', {'600001': 800}, '13000', [dict(side='buy', code='600002', shares=100, framework='A')], '5.00', valid_until='2026-12-15', sim_legs=[pick('2026-12-11', '0.0300')])
    save_day('2026-12-11', {'600001': 800}, '14000', [dict(side='buy', code='600002', shares=100, framework='A')], '7.00', valid_until='2026-12-15', sim_legs=[pick('2026-12-12', '0.0900')])

    h.post([event('sell', code='600001', shares=100, price='10', broker_id='ext-match', occurred_at='2026-12-09T10:00:00+08:00')])

    scores = overview.capital_scores(h.conn, 'real')
    assert scores['totals']['ai']['latest'] == Decimal('107.00')
    assert scores['totals']['host']['latest'] == Decimal('15.00')
    by_day = {row['close_day']: (row['repeat_of'], row['same_book_as']) for row in scores['rows']}
    assert by_day == {f'2026-12-{d:02d}': (('2026-12-02', None) if d == 3 else (None, None)) for d in range(1, 12)}
    assert [(item['code'], item['date'], item['pct']['excess']) for item in scores['selection']] == [
        ('600002', '2026-12-11', Decimal('3.00'))]
    assert scores['owner_activity']['unmatched_trades']['count'] == 0

    by_day = {row['close_day']: row for row in scores['rows']}
    assert by_day['2026-12-06']['execution']['status'] == 'no_trade'
    assert by_day['2026-12-02']['counted'] and not by_day['2026-12-03']['counted']
    # Same selection and money bucket, but a different size is not the same execution.
    assert by_day['2026-12-02']['execution'] == dict(status='unexecuted', matched_shares=0, total_shares=200, repeat_of=None)
    assert by_day['2026-12-03']['execution']['repeat_of'] == '2026-12-01'

    # Also verify full nav.html checkpoint cards & peer-selection table moved from capital_recommendations.
    first_fill = '2026-05-29'
    point = dict(date='2026-11-30', stock='0.1234', pool='0.0500', top='0.0800', excess='0.0734')
    fill = dict(index=0, code='600981', shares=100, side='sell', valid_until='2026-12-01', status='filled',
                reason=None, date=first_fill, price='20.00', cash_delta='1993.98')
    bought = dict(fill, code='000982', side='buy', peers=dict(batch_id=7, group='S10', pool=['000982'], top=['000982']),
                  selection=dict(date=first_fill, base={}, ratios={}, checkpoints={'6m': point}, mark=point))
    checkpoint_sim = dict(
        legs=[fill, bought], trades=[dict(path='adopt', source='recommendation', **fill)],
        mark=dict(date='2026-11-30', adopt_assets='14020.30', hold_assets='14000.00', difference='20.30'),
        checkpoints={'3m': dict(date='2026-08-31', adopt_assets='14005.20', hold_assets='14000.00', difference='5.20'),
                     '6m': dict(date='2026-11-30', adopt_assets='14020.30', hold_assets='14000.00', difference='20.30')},
        finished=False, first_fill=first_fill,
    )
    h.save('2026-05-27', [dict(side='sell', code='600001', shares=100)], scope='cp-scope',
           total_assets='14000', held={'600001': 100}, valid_until='2026-12-01', sim_result=checkpoint_sim)
    h.save('2026-05-28', [dict(side='sell', code='600001', shares=100)], scope='cp-scope',
           total_assets='14000', held={'600001': 100}, valid_until='2026-12-01', sim_result=checkpoint_sim)
    h.save('2026-05-29', [dict(side='sell', code='600001', shares=100)], scope='cp-scope',
           total_assets='14000', held={'600001': 600}, origin_host=True, valid_until='2026-12-01', sim_result=checkpoint_sim)
    cp_scores = overview.capital_scores(h.conn, 'cp-scope')
    assert cp_scores['execution_counts'] == {'unknown': 3}
    assert cp_scores['owner_activity']['missing_reason'] == '未绑定账本'
    cp_html = render_template('nav.html', view=None, scores=cp_scores, error=None, start='', end='', session=None)
    soup = BeautifulSoup(cp_html, 'html.parser')
    table = soup.find(attrs={'aria-label': '建议增值'}).table
    rows = table.tbody.find_all('tr')
    assert [r.th.get_text(strip=True) for r in rows] == ['2026-05-29', '2026-05-28', '2026-05-27']
    text = table.get_text(' ', strip=True)
    assert '宿主减仓' in text and 'AI 自主' in text and '不计入合计' in text
    assert '未知' in text and '未绑定账本' in text
    assert '未知 3' in soup.get_text(' ', strip=True) and '未执行的建议' not in soup.get_text()
    assert '卖出 600001 100 股' in text and '模拟成交' in text and '2 笔已成交' in text
    assert '6 个月（主期限）' in text and '12 个月 未到期' in text
    totals = soup.find(attrs={'aria-label': '建议增值合计'})
    assert [card.dt.get_text(strip=True) for card in totals.find_all('div')] == ['宿主减仓 · 至今', 'AI 自主 · 至今']
    for card in totals.find_all('div'):
        assert [v.get_text(strip=True) for v in card.find_all('dd')] == [
            '+20.30', '单条加权均值 +0.14%', '3 个月 +5.20（+0.04%）', '6 个月（主期限） +20.30（+0.14%）']
    picks = soup.find(attrs={'aria-label': 'AI 买入对比初筛池'}).table.tbody
    assert [[c.get_text(' ', strip=True) for c in r.find_all(['th', 'td'])] for r in picks.find_all('tr')][0] == [
        '000982', first_fill, '批次 7 S10 / SQ3 6 个月 2026-11-30', '+12.34%', '+5.00%', '+8.00%', '+7.34%']


def test_repeat_matches_only_inside_each_frozen_window(scores_harness):
    h = scores_harness
    legs = [dict(side='buy', code='600002', shares=200, framework='A')]
    h.save('2026-11-12', legs, valid_until='2026-11-13', difference='20.00')
    h.save('2026-11-17', legs, valid_until='2026-11-18', difference='99.00')
    # Posted late: the 16th and the morning before the new freeze belong to neither window.
    h.post([event('buy', code='600002', shares=50, price='10', broker_id=f'fill-{day}',
                  occurred_at=f'2026-11-{day}T10:00:00+08:00') for day in (13, 16, 17, 18)])

    scores = overview.capital_scores(h.conn, 'real')
    repeat, first = scores['rows']
    assert first['execution'] == dict(status='partial', matched_shares=100, total_shares=200, repeat_of=None)
    assert repeat['execution'] == first['execution'] | {'repeat_of': first['close_day']}
    assert overview.capital_detail(h.conn, repeat['id'])['execution'] == repeat['execution']
    assert [t['date'] for t in scores['owner_activity']['unmatched_trades']['items']] == ['2026-11-17', '2026-11-16']
    assert scores['totals']['ai']['latest'] == Decimal('20')


def test_new_volume_cannot_inherit_an_earlier_fill_or_spend_one_trade_twice(scores_harness):
    h = scores_harness
    for day, shares in [('2026-11-12', 100), ('2026-11-13', 200)]:
        h.save(day, [dict(side='buy', code='600002', shares=shares, framework='A')],
               valid_until='2026-11-19', difference='20.00')
    h.post([event('buy', code='600002', shares=100, price='10', broker_id='only',
                  occurred_at='2026-11-16T10:00:00+08:00')])
    scores = overview.capital_scores(h.conn, 'real')
    later, first = scores['rows']
    assert first['execution']['status'] == 'executed'
    assert later['execution'] == dict(status='unexecuted', matched_shares=0, total_shares=200, repeat_of=None)
    assert scores['execution_counts'] == {'executed': 1, 'unexecuted': 1}
    assert scores['totals']['ai']['latest'] == Decimal('20')
    assert overview.capital_detail(h.conn, later['id'])['execution'] == later['execution']


def test_capital_scores_split_vs_single_sell_share_ai_book_but_keep_distinct_trade_keys(scores_harness):
    h = scores_harness
    h.activate_policy(max_position_risk_pct=9, max_portfolio_risk_pct=20, request_id='split-key-policy')
    h.post([event('buy', code='600001', shares=400, price='10', broker_id='prep-400', occurred_at='2026-11-30T10:00:00+08:00')])

    for day, leg_shares, diff, until in [('2026-12-01', [100, 100], '12.00', '2026-12-02'),
                                         ('2026-12-02', [200], '25.00', '2026-12-05')]:
        h.save(day, [dict(side='sell', code='600001', shares=s) for s in leg_shares],
               cash='5000', held={'600001': 500}, candidate_closes={}, ready_codes=(),
               reductions={'600001': {'required_shares': 100}}, valid_until=until,
               difference=diff, mark_date=day, adopt_assets='10000.00', hold_assets='10000.00', reason='减仓')

    h.post([event('sell', code='600001', shares=200, price='10', broker_id='single-only', occurred_at='2026-12-03T10:00:00+08:00')])

    scores = overview.capital_scores(h.conn, 'real')
    assert scores['execution_totals'] == {'unexecuted': {'latest': Decimal('12.00')}}
    assert scores['totals']['ai']['latest'] == Decimal('12.00')
    assert {r['close_day']: (r['origin'], r['repeat_of'], r['same_book_as']) for r in scores['rows']} == {
        '2026-12-01': ('ai', None, None), '2026-12-02': ('ai', None, '2026-12-01')}
    assert scores['owner_activity']['unmatched_trades']['count'] == 0
    assert scores['owner_activity']['unexecuted_legs_count'] == 2


def test_capital_scores_split_partial_pending_and_strict_basis_gap(scores_harness):
    h = scores_harness
    h.activate_policy(request_id='split-policy')

    def save_day(close_day: str, total_assets: str, holding_shares: int, legs: list[dict], *,
                 valid_until: str, difference: str | None = None):
        h.save(close_day, legs, total_assets=total_assets, held={'600001': holding_shares},
               candidate_closes={'600002': Decimal('20'), '600003': Decimal('15')},
               ready_codes=('600002', '600003'), valid_until=valid_until,
               difference=difference, mark_date='2026-11-20' if difference and close_day == '2026-11-17' else '2026-11-12',
               sim_legs=[dict(index=0, side='buy', code='600002', shares=200, status='filled')])

    save_day('2026-11-10', '0', 100, [dict(side='sell', code='600001', shares=100)], valid_until='2026-11-11', difference='500.00')
    save_day('2026-11-12', '10000', 200,
             [dict(side='sell', code='600001', shares=50), dict(side='buy', code='600002', shares=200, framework='A')],
             valid_until='2026-11-13')
    save_day('2026-11-13', '10000', 200,
             [dict(side='sell', code='600001', shares=50), dict(side='buy', code='600002', shares=150, framework='A')],
             valid_until='2026-11-16')
    save_day('2026-11-17', '20000', 300, [dict(side='buy', code='600002', shares=200, framework='A')],
             valid_until='2026-11-19', difference='400.00')
    future_valid = (date.today() + timedelta(days=3)).isoformat()
    save_day('2026-11-21', '20000', 400, [dict(side='buy', code='600003', shares=100, framework='A')], valid_until=future_valid)

    h.post([
        event('sell', code='600001', shares=100, price='10', broker_id='s-excess', occurred_at='2026-11-14T10:00:00+08:00'),
        event('buy', code='600002', shares=120, price='20', broker_id='b-split1', occurred_at='2026-11-14T10:05:00+08:00'),
        event('buy', code='600002', shares=80, price='20', broker_id='b-split2', occurred_at='2026-11-15T10:00:00+08:00'),
        event('buy', code='600002', shares=100, price='20', broker_id='f3-1', occurred_at='2026-11-18T10:00:00+08:00'),
        event('buy', code='600002', shares=100, price='20', broker_id='f3-2', occurred_at='2026-11-19T10:00:00+08:00'),
    ])

    nav_view = dict(days=[dict(date='2026-11-17', total_assets='20000.00'), dict(date='2026-11-20', total_assets='20550.00')])
    scores = overview.capital_scores(h.conn, 'real', nav_view=nav_view)
    # The 200-share order expired before the fills. Only the later 150-share order can match.
    assert scores['execution_counts'] == {'unexecuted': 2, 'executed': 2, 'pending': 1}
    assert scores['rows'][2]['execution'] == dict(status='executed', matched_shares=200, total_shares=200, repeat_of=None)
    assert scores['rows'][3]['execution'] == dict(status='unexecuted', matched_shares=0, total_shares=250, repeat_of=None)
    assert scores['rows'][0]['execution']['status'] == 'pending'
    assert scores['totals']['ai']['latest'] == Decimal('900.00')
    assert scores['weighted_mean_pct']['ai']['latest'] == Decimal('2')
    assert scores['rows'][-1]['share'] is None

    activity = scores['owner_activity']
    assert activity['unexecuted_legs_count'] == 3 and activity['pending_legs_count'] == 1
    assert activity['unmatched_trades'] == dict(
        count=2, total_amount=Decimal('1500.00'),
        items=[dict(date='2026-11-15', side='buy', code='600002', shares=50, amount=Decimal('1000.00')),
               dict(date='2026-11-14', side='sell', code='600001', shares=50, amount=Decimal('500.00'))],
    )
    assert activity['execution_basis_gap'] == dict(
        label='执行与模拟口径差', start_date='2026-11-17', end_date='2026-11-20',
        actual_change=Decimal('550.00'), adopt_change=Decimal('400.00'), gap=Decimal('150.00'),
        known_differences=[
            '闲置现金模拟自动停放 515800，实盘未买入部分',
            '第二档价格自动模拟止损',
            '复权分红不含红利税',
            '次日开盘价滑点与盘中实际成交价差',
        ],
    )
    assert activity['execution_basis_gap_reason'] is None


def test_capital_detail_reads_only_the_bound_original_and_subsequent_evidence(server, scores_harness, monkeypatch):
    from support.continuation import insert_captured_report

    conn, client, url = server
    h = scores_harness
    monkeypatch.setattr(overview.db, 'now', lambda: '2026-11-12T16:00:00+08:00')

    def report(*, aware=False, passed=True):
        run = overview.db.create_run(conn, '600002', status='done', payload={'holdings_context': aware})
        insert_captured_report(conn, run, '600002', '样本', '2026-09-30', passed, '观察', {})
        return conn.execute('SELECT id FROM reports WHERE run_id=?', (run,)).fetchone()[0]

    original = report()
    report()
    buy = [dict(side='buy', code='600002', shares=200, framework='A')]
    saved = h.save('2026-11-12', buy, difference='-15.30', valid_until='2026-11-13',
                   refs={'candidate_report_ids': [original]}, sim_legs=[dict(status='filled')])
    other = h.save('2026-11-12', buy, scope='other')
    monkeypatch.setattr(overview.db, 'now', lambda: '2026-11-16T16:00:00+08:00')
    later = report()
    report(aware=True)
    report(passed=False)
    conn.execute("INSERT INTO scan_events(scan_id,code,doc_key,title,announced,url,kind,severity,detected_at,action) "
                 "VALUES (?,'600002','d','业绩预告','2026-11-15','https://example.org/d','forecast',1,?,'deferred')",
                 (enqueue_scan(conn), overview.db.now()))
    latest = h.save('2026-11-13', buy, valid_until='2026-11-16')
    h.post([event('buy', code='600002', shares=100, occurred_at='2026-11-16T10:00:00+08:00')])
    conn.execute("""INSERT INTO capital_decision_tasks(request_id,scope,close_day,created_by,created_at,status,calls)
                    VALUES (?,'real','2026-11-16',?,?,'queued','[]')""",
                 (cap_rec.task_key('real', '2026-11-16'), h.principal.key_id, overview.db.now()))
    path = f"/capital/{saved['id']}"
    headers = {'Accept': 'application/json'}
    assert client.get(path, headers=headers).headers['location'] == '/login'
    client.post('/auth/dev', headers={'Origin': url})
    assert path in client.get('/account/nav').text
    home = client.get('/').text
    assert f"/capital/{latest['id']}" in home and '排队中' in home
    before = overview.capital_scores(conn, 'real')
    page = client.get(path)
    assert page.status_code == 200 and 'Accept' in page.headers['vary'] and '排队中' not in page.text
    assert all(text in page.text for text in ('部分执行 100/200 股', '-15.30', '示例', '当时没有记录引用的依据',
                                                f'/reports/{original}', f'/reports/{later}', 'https://example.org/d'))
    data = client.get(path, headers=headers).json()
    assert 'task' not in data and data['recommendation']['id'] == saved['id']
    assert data['execution'] == before['rows'][-1]['execution']
    company = next(c for c in data['companies'] if c['code'] == '600002')
    assert [r['id'] for r in company['reports']] == [original]
    assert [r['id'] for r in company['later_reports']] == [later]
    assert overview.capital_scores(conn, 'real') == before
    assert conn.execute('SELECT COUNT(*) FROM capital_decision_tasks').fetchone()[0] == 1
    for missing in (other['id'], 999, 2**63):
        for accept in ({}, headers):
            assert client.get(f'/capital/{missing}', headers=accept).status_code == 404


def test_monitor_attention_and_detail_surface_concentration_and_prior_close():
    from policy.helpers import snapshot, stock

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
    assert overview.company_overview(conn, '600001')['policy'] is None
    assert overview.holdings_snapshot(conn, '600001', frozen_at=overview.db.now())['monitor'] is None
    assert web.home(owner_request('/portfolio/overview')).status_code == 200

    manifest = registry.register(conn, scoped_parameters())
    active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='init-policy', reason='test')
    configured = ((path, conn, principal, directory, sha), manifest, active, [])
    receipt = save_monitor(configured, request_id='mon-1')
    current = overview.portfolio_overview(conn)
    assert current['attention'] is not None
    assert current['policy']['path'] == f"/policy/evaluations/{receipt['id']}"
    assert current['policy']['current'] is True

    # Same policy re-activated (same identity, new activation_id) -> stale across all overview surfaces.
    registry.activate(conn, manifest['identity'], expected_id=active['id'], request_id='re-act', reason='refresh')
    portfolio_stale = overview.portfolio_overview(conn)
    assert portfolio_stale['attention'] is None
    assert portfolio_stale['policy']['current'] is False and portfolio_stale['policy']['figures'] is None
    assert '政策启用编号' in portfolio_stale['policy']['stale_reason']
    company_stale = overview.company_overview(conn, '600001')
    assert company_stale['policy']['current'] is False and company_stale['policy']['stop_risk_pct'] is None
    assert overview.holdings_snapshot(conn, '600001', frozen_at=overview.db.now())['monitor'] is None
    assert overview.monitor_detail(conn, receipt['id'])['id'] == receipt['id']
    assert '政策启用编号' in html(web.home(owner_request('/portfolio/overview')))
    assert '政策启用编号' in html(web.stock_page(owner_request('/stock/600001'), '600001'))

    # No active policy (even with saved monitor rows present) degrades gracefully without raising 500.
    monkeypatch.setattr(policy_identity, 'installed', lambda manifest: False)
    no_policy = overview.portfolio_overview(conn)
    assert no_policy['policy']['current'] is False and '尚未启用有效政策' in no_policy['policy']['stale_reason']
    assert no_policy['attention'] is None
    assert overview.holdings_snapshot(conn, '600001', frozen_at=overview.db.now())['monitor'] is None
    assert web.home(owner_request('/portfolio/overview')).status_code == 200

    # Tampered policy_versions manifest raises 409 RequestError in _policy_notice instead of returning None.
    conn.execute(
        "INSERT INTO policy_versions(identity, policy, created_at, created_by, manifest) "
        "VALUES ('tampered-policy', 'tampered', '2026-11-12', ?, '{}')",
        (principal.key_id,),
    )
    with pytest.raises(research_queries.RequestError) as tampered:
        overview._policy_notice(conn, {'identity': 'tampered-policy', 'pool_drawdown': '15000'})
    assert tampered.value.status == 409


@pytest.mark.parametrize('path,current', [('/capital/3', '/account/nav'), ('/account/nav', '/account/nav'), ('/account/receipts/3', '/'),
                                          ('/runs/3', '/research-library'), ('/reports/3', '/research-library'),
                                          ('/stock/600001', '/research-library'), ('/methods/m', '/research-library'),
                                          ('/connections', '/connections'),
                                          ('/policy/evaluations/3', '/'),
                                          ('/policy', '/'), ('/batches/7', '/research-library'),
                                          ('/policy-history', None), ('/', '/'),
                                          ('/portfolio/overview', '/'), ('/research', '/research-library')])
def test_menu_marks_the_section_a_page_belongs_to(web, path, current):
    rendered = web.templates.env.get_template('base.html').render(
        request=SimpleNamespace(url=SimpleNamespace(path=path)), csrf='x', asset_version='1')
    menu = BeautifulSoup(rendered, 'html.parser')
    marked = [link['href'] for link in menu.select('[aria-current="page"]')]
    assert marked == ([current] if current else [])


def test_evidence_dates_keep_all_recorded_disclosures_and_missing_distinct():
    body = copy.deepcopy(BODY[39])
    info = reading.evidence_context(body, '2026-06-30')
    expected = sorted({body['document']['announced']} | {s['document']['announced'] for s in body['sources'].values()})
    assert info['announced'] == expected and len(expected) > 1
    assert info['coverage'] == '2026-06-30' and info['gaps'] == body['gaps']
    body['document'].pop('announced')
    info = reading.evidence_context(body, None)
    assert info['missing_dates'] == 1 and info['coverage'] is None
    assert reading.evidence_context(read_body({}), None) == {'coverage': None, 'announced': [], 'missing_dates': 1, 'gaps': []}
    body['gaps'] += body['gaps']
    assert reading.evidence_context(body, None)['gaps'] == BODY[39]['gaps']


def test_home_legacy_and_failed_reports_preserve_evidence_and_hide_unapproved_claims():
    view = dict(account=None, policy=None, holdings=[], gaps=[], attention=None)
    empty_home = render_template('home.html', view=view, active=[])
    assert 'id="attention"' not in empty_home
    assert 'action="/research"' not in empty_home and '在研究库查看全部公司' not in empty_home
    queued_home = render_template('home.html', view=view, active=[{'id': 19, 'name': '新乳业', 'status': 'queued', 'step': None}])
    assert 'id="attention"' in queued_home

    legacy_record = next(r['report'] for r in RECORDS if r['report']['id'] == 11)
    legacy_html = render_template(
        'report.html', report=legacy_record, body=legacy_record['body'], feedback=None, feedback_label='',
        replay_of=None, rows={r['id']: r for r in legacy_record['body']['table']}, price=None,
        followups=[], comparison={}, market=[], fin=[])
    assert '公告可得日期未记录' in legacy_html and '基础披露抓取于：未记录' in legacy_html
    assert '公告日不完整</summary>' in legacy_html and '未记录明确的证据缺口。' in legacy_html

    failed_record = copy.deepcopy(next(r['report'] for r in RECORDS if r['report']['id'] == 39))
    failed_record['passed'] = 0
    failed_body = failed_record['body']
    failed_body['facts'] = {}
    failed_html = render_template(
        'report.html', report=failed_record, body=failed_body, feedback=None, feedback_label='',
        replay_of=None, rows={}, price=None, followups=[], comparison={}, market=[], fin=[],
        retry={'label': '重新运行这次研究', 'note': None})
    assert failed_body['summary'] not in failed_html and '不展示结论' in failed_html
    assert failed_body['gaps'][0] in failed_html
