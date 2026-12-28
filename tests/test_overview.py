"""Overview, capital scores, navbar/attention rendering, and monitor/company views."""
import copy
from datetime import date, datetime, timedelta
from decimal import Decimal
from html import unescape
import json
import re

from bs4 import BeautifulSoup
import pytest

from a_share_research import capital_recommendations as cap_rec, gate, holdings_context, overview, research_queries, service, template_filters
from a_share_research.account import cycle_store, ledger as acct_ledger
from a_share_research.account.reconciliation import Opening, Snapshot, project
from a_share_research.policy import domain, identity as policy_identity, registry, service as policy_service
from a_share_research.tools.registry import Context, invoke
from support.account_analysis import request, rewrite
from support.continuation import RECORDS
from support.policy import NOW, run_monitor as save_monitor, scoped_parameters
from support.positions import batch, event, state, submit
from support.scans import enqueue_scan, priced, run_scan
from support.templates import render as render_template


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
                 candidate_closes: dict[str, Decimal] | None = None,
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
                             (saved['id'], 'a', gate.canonical(dict(result=sim_result, paths=dict.fromkeys(
                                 ('adopt', 'hold'), dict(cash='0', realized_adjustment='0', positions={}))))))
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
                     quotes={'601899': quote('24.7'), '000963': quote('24.02'), '603606': None})
    page = template_filters.monitor_page(saved)
    assert page['figures']['cash'] == Decimal('12665.53')
    assert page['urgent'][0] == ('华东医药', '现价跌破第一档止损（低于止损线 3.2%）')
    assert [h['name'] for h in page['holdings']] == ['华东医药', '紫金矿业', '东方电缆']
    assert round(page['holdings'][0]['distance_pct'], 1) == Decimal('-3.2')
    assert page['holdings'][-1]['distance_pct'] is None and page['review']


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
    assert captured['market_value'] is None and old['valuation']['weight_pct'] is old['valuation']['gain_pct'] is None
    assert old['valuation']['daily_change_pct'] is None
    figures = invoke(ctx, 'account_portfolio_overview', {})['data']['figures']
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
    assert '评估之后账本有新入账' in html(web.home(owner_request('/portfolio/overview')))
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


def test_corrupt_monitor_is_a_gap_in_overviews_and_a_conflict_on_its_deep_link(ledger_monitor, web, owner_request):
    configured = ledger_monitor
    (_, conn, _, _, _), _, _, _ = configured
    receipt = save_monitor(configured)
    conn.execute('DROP TRIGGER policy_evaluations_no_update')
    conn.execute("UPDATE policy_evaluations SET result='{}' WHERE id=?", (receipt['id'],))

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
    for value in (research['verdict'], research['summary'], research['current']['current_zone'],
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

    def visit(code, status=200):
        return html(web.stock_page(owner_request(f'/stock/{code}'), code), status)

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


def test_a_missing_thesis_is_listed_once_while_real_alerts_stay(ledger_monitor, web, owner_request):
    (_, conn, *_), _, _, _ = ledger_monitor
    save_monitor(ledger_monitor)
    view = overview.home_overview(conn)
    lines = [row['text'] for group in ('urgent', 'review') for row in view['attention'][group]]
    assert sum('论点' in text for text in lines) == 1, lines
    assert all('缺少在仓论点' not in gap for company in view['holdings'] for gap in company['gaps'])
    # The company's own read model keeps the fact; only the list that already alerts on it stays quiet.
    assert '本次持仓周期缺少在仓论点' in overview.company_overview(conn, '600001')['gaps']


def test_a_silenced_thesis_alert_leaves_one_line_for_the_missing_thesis(ledger_monitor, monkeypatch):
    (_, conn, *_), _, _, _ = ledger_monitor
    save_monitor(ledger_monitor)
    monkeypatch.setattr(overview.models, '_l3_unverified_quiet', lambda *args: True)
    view = overview.home_overview(conn)
    lines = [row['text'] for group in ('urgent', 'review') for row in view['attention'][group]]
    lines += [gap for company in view['holdings'] for gap in company['gaps']]
    assert sum('论点' in text for text in lines) == 1, lines


@pytest.mark.parametrize(('thresholds', 'note'), [
    ((234.0, 189.0), '未满足两研到价'),
    ((234.0, 210.0), ''),
])
def test_research_reminder_says_when_the_company_is_not_ready(monkeypatch, thresholds, note):
    from types import SimpleNamespace

    cards = [dict(stance_action='现在分批', threshold=t) for t in thresholds]
    monkeypatch.setattr(overview.research_queries, 'card_or_none',
                        lambda *args, **kwargs: dict(status='有效'))
    monkeypatch.setattr(overview.research_queries, 'ScanHistory',
                        lambda conn: SimpleNamespace(close=lambda code: {'last_close': 207.76}))
    monkeypatch.setattr(overview.ready_set, 'period_evidence',
                        lambda *args: overview.ready_set.PeriodEvidence(cards, '已独立二检'))
    saved = SimpleNamespace(snapshot=SimpleNamespace(
        research={}, holdings=[], review_prompts=[dict(kind='research_opportunity', code='300750')]))
    line, = overview._research_prompts(None, saved)
    assert line == dict(who='300750', text='进入测算支持区', note=note)
    # A stale or missing evaluation has nothing to remind about.
    assert overview._research_prompts(None, None) == []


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
    item = cap_rec.ReviewItem('R1', '600001', stop, '冻结时止损说明的文字不同', ('600001', stop))
    unmatched = cap_rec.ReviewItem('R2', '600001', 'daily_drop', '冻结时跌幅提醒', ('600001', 'daily_drop'))
    response = '核对了持仓风险，维持仓位。订单仍在增长'
    review_items = (unmatched,) if scenario == 'after_decision' else (item, unmatched)
    responses = {'R2': '已核对当日跌幅'} | ({'R1': response} if item in review_items else {})
    snapshot = cap_rec.Snapshot(
        as_of=now.replace(hour=15, minute=0), account_scope='real', cash=Decimal('10000'),
        total_assets=Decimal('10000') + price * 100, pool_high_water=Decimal('11000'), pool_drawdown=Decimal('0'),
        holdings={'600001': cap_rec.PricedHolding(100, 100, Decimal('8'), 'A', price)},
        candidate_closes={}, identity=active['identity'], activation_id=active['id'],
        evidence_refs={'report_ids': [], 'monitor_evaluation_ids': []}, review_items=review_items,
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
    # Frozen without a monitor, the decision cannot say whether any other alert came after it.
    assert not any(note.get('after_decision') for row in view['attention']['review'] for note in row.get('decision_notes', []))
    page = html(web.home(owner_request('/')))
    if scenario == 'after_decision':
        assert note['after_decision'] and '决定之后出现' in page
    else:
        assert note['response'] == response and all(page.count(part) == 1 for part in response.split('。'))
        assert note['conflict'] == conflict and (conflict is None or conflict in page)
        assert '决定回应' in page


@pytest.mark.parametrize(('change', 'status', 'answered'), [
    ('-3.5', 'current', True), ('-6.2', 'current', False), ('-3.5', 'expired', False)])
def test_an_answered_alert_returns_once_its_figures_or_the_ruling_change(monkeypatch, change, status, answered):
    from types import SimpleNamespace

    def drop(pct):
        return overview.models.DailyDropEscalation(code='600001', change_pct=pct)
    stop = overview.models.PriceStopEscalation(code='600001', reason_code='price_stop_1', price='8', stop_price='9')
    items = [dict(id=f'R{i}', code='600001', reason_code=s.reason_code, text=s.render_zh(), dedup_key=s.dedup_key)
             for i, s in enumerate((drop('-3.5'), stop))]
    recommendation = dict(changes=[], review_items=items, review_responses=dict(R0='维持', R1='维持'),
                          applicability=dict(status=status))
    monkeypatch.setattr(overview.models, 'monitor_attention_groups', lambda snapshot: dict(
        urgent=[('甲', s.render_zh(), [s]) for s in (drop(change), stop)], review=[], watch=[]))
    decided = research_queries.aware_shanghai('2026-12-22T22:37:00+08:00')
    alerts, _ = overview._decision_attention(SimpleNamespace(snapshot=SimpleNamespace(as_of='2026-12-22T18:00:00+08:00')),
                                             recommendation, decided)
    # A broken stop stays listed whatever the ruling said about it.
    assert [row['answered'] for row in alerts['urgent']] == [answered, False]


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
            legs=[dict(index=0, side='sell', code='600001', shares=100, price='10', status='filled')],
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
    lead = soup.select_one('.lead').get_text(strip=True)
    assert lead == '2 次建议，2 次照做更赚，0 次不动更赚最好的一次多赚 500 元。满 6 个月才能下结论，现在最久的一次才 0 天。'
    section_text = soup.find(attrs={'aria-labelledby': 'score-title'}).get_text(' ', strip=True)
    # The repeat sits inside the change that counts, with its own execution and result; it adds no entry.
    assert [r['group'] for r in scores['rows']] == [partial['id'], first['id'], first['id'], missed['id']]
    entries = soup.select('#score-rows > li')
    assert [(entry.select_one('.advice-date .date').get_text(), entry.select_one('.advice-you').get_text(),
             entry.select_one('summary .advice-result').get_text(' ', strip=True)) for entry in entries] == [
        (partial['close_day'][5:], '做了部分', '多赚 500 元'), (first['close_day'][5:], '做了', '多赚 100 元'),
        (missed['close_day'][5:], '没做', '多赚 100 元')]
    assert [link.get_text() for link in entries[1].select('.advice-others a')] == [repeat['close_day'][5:]]
    assert '满 3 个月 +50 元' in entries[1].get_text(' ', strip=True)
    assert '风控规则' in entries[2].summary.get_text() and '风控规则' not in entries[0].summary.get_text()
    # A partly followed plan says trade by trade what was left undone.
    assert [(row.th.get_text(' ', strip=True), row.td.get_text()) for row in entries[0].select('.advice-table tbody tr')] == [
        ('卖出 600001 100 股', '做了'), ('买入 600002 200 股', '没做')]
    assert '执行与模拟口径差' not in section_text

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
                    '带挂单价的建议按日线高低价和收盘价近似成交，旧建议按次日开盘价，与盘中实际成交有差',
                ],
            ),
            'execution_basis_gap_reason': None,
        },
    }
    followed_html = render_template('nav.html', view=None, scores=followed_scores, error=None, start='', end='', session=None)
    followed_text = BeautifulSoup(followed_html, 'html.parser').find(attrs={'aria-labelledby': 'score-title'}).get_text(' ', strip=True)
    assert '建议之外' not in followed_text and '执行与模拟口径差 · +350.00 元' in followed_text
    for gap_name in ('闲置现金模拟自动停放 515800，实盘未买入部分', '第二档价格自动模拟止损', '复权分红不含红利税', '带挂单价的建议按日线高低价和收盘价近似成交，旧建议按次日开盘价，与盘中实际成交有差'):
        assert gap_name in followed_text


def test_advice_explains_its_result_and_keeps_every_owner_version():
    from a_share_research.template_filters import advice_review

    def row(id, group, legs, *, amounts=None, corrects=None, trades=()):
        gain = sum((amounts or {}).values(), Decimal(0))
        return dict(id=id, group=group, counted=group == id, origin='owner' if corrects else 'ai', fills=[],
                    legs=[dict(index=i, code=c, side=s, executed_shares=n) for i, (c, s, n) in enumerate(legs)],
                    simulation=dict(first_fill='2026-11-16', mark=dict(date='2026-11-20', difference=str(gain)), trades=trades,
                                    legs=[dict(index=i, code=c, side=s, shares=n, price='10', status='filled')
                                          for i, (c, s, n) in enumerate(legs) if n]),
                    parts=dict(by_code=amounts or {}, closes={}, distributions=Decimal(0)),
                    correction=corrects and dict(corrects_id=corrects, reason='改'))

    swap = [('600001', 'sell', 100), ('600002', 'buy', 100), ('600003', 'buy', 0)]
    effect = {'600001': Decimal(50), '600002': Decimal(-80), '600009': Decimal(7)}
    review = advice_review(dict(rows=[
        row(9, 9, swap[:1], corrects=8),  # 8 was a decision to hold, which is not advice to trade.
        row(5, 5, swap[:1], corrects=4),
        row(4, 1, swap[:1]),
        row(3, 3, swap[:1], corrects=2),
        row(2, 2, swap[:1], corrects=1),
        row(1, 1, swap, amounts=effect),
    ]))
    assert [entry['id'] for entry in review['entries']] == [9, 1]
    advised = review['entries'][1]
    assert [v['id'] for v in advised['versions']] == [2, 3] and [v['id'] for v in advised['later']] == [4, 5]
    assert (review['total'], review['better'], review['worse'], review['worst']) == (1, 0, 1, Decimal(-23))
    # Largest effect first; a gain on a sale means the price fell, and a refused trade is not part of the summary.
    assert [(line['code'], line['moved']) for line in advised['gist']] == [('600002', -8), ('600001', -5)]
    assert advised['rest'] == 7 and [line['amount'] for line in advised['lines']] == [-80, 50, None]
    # Two trades of one stock, or a stop, leave no single price move to report.
    twice = advice_review(dict(rows=[row(1, 1, [swap[0], ('600001', 'buy', 100)], amounts={'600001': Decimal(9)})]))['entries'][0]
    assert [line['amount'] for line in twice['lines']] == [None, None] and twice['rest'] == 9
    halved = advice_review(dict(rows=[row(1, 1, swap[1:2], amounts={'600002': Decimal(-80)},
                                          trades=[dict(code='600002', source='stop')])]))['entries'][0]
    assert halved['lines'][0]['amount'] == -80 and halved['lines'][0]['moved'] is None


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


def test_capital_scores_split_partial_pending_and_strict_basis_gap(scores_harness):
    h = scores_harness
    h.activate_policy(request_id='split-policy')

    def save_day(close_day: str, total_assets: str, holding_shares: int, legs: list[dict], *,
                 valid_until: str, difference: str | None = None):
        h.save(close_day, legs, total_assets=total_assets, held={'600001': holding_shares},
               candidate_closes={'600002': Decimal('20'), '600003': Decimal('15')},
               valid_until=valid_until,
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
            '带挂单价的建议按日线高低价和收盘价近似成交，旧建议按次日开盘价，与盘中实际成交有差',
        ],
    )
    assert activity['execution_basis_gap_reason'] is None


def test_review_page_names_securities_known_only_to_the_ledger(server, scores_harness):
    conn, client, url = server
    h = scores_harness
    name = overview.ledger.holding_names(conn, 'a')['600001']
    h.save('2026-11-12', [dict(side='sell', code='600001', shares=100)])
    client.post('/auth/dev', headers={'Origin': url})
    assert f'{name} 100 股' in BeautifulSoup(client.get('/account/nav').text, 'html.parser').get_text(' ', strip=True)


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
                   refs={'candidate_report_ids': [original]}, sim_legs=[dict(index=0, shares=100, price='10', status='filled')])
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
    assert '部分执行 100/200 股' in BeautifulSoup(page.text, 'html.parser').get_text(' ', strip=True)
    assert all(text in page.text for text in ('-15.30', '示例',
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
    assert holdings_context.freeze(conn, '600001', frozen_at=overview.db.now())['monitor'] is None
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
    assert portfolio_stale['policy']['current'] is False and portfolio_stale['figures']['stop_risk_pct'] is None
    assert '政策启用编号' in portfolio_stale['policy']['stale_reason']
    company_stale = overview.company_overview(conn, '600001')
    assert company_stale['policy']['current'] is False and company_stale['policy']['stop_risk_pct'] is None
    assert holdings_context.freeze(conn, '600001', frozen_at=overview.db.now())['monitor'] is None
    assert overview.monitor_detail(conn, receipt['id'])['id'] == receipt['id']
    assert '政策启用编号' in html(web.home(owner_request('/portfolio/overview')))
    assert '政策启用编号' in html(web.stock_page(owner_request('/stock/600001'), '600001'))

    # No active policy (even with saved monitor rows present) degrades gracefully without raising 500.
    monkeypatch.setattr(policy_identity, 'installed', lambda manifest: False)
    no_policy = overview.portfolio_overview(conn)
    assert no_policy['policy']['current'] is False and '尚未启用有效政策' in no_policy['policy']['stale_reason']
    assert no_policy['attention'] is None
    assert holdings_context.freeze(conn, '600001', frozen_at=overview.db.now())['monitor'] is None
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


def test_home_legacy_and_failed_reports_preserve_evidence_and_hide_unapproved_claims():
    view = dict(account=None, policy=None, holdings=[], gaps=[], attention=None)
    empty_home = render_template('home.html', view=view, failed_runs=[])
    assert '研究失败' not in empty_home
    assert 'action="/research"' not in empty_home and '在研究库查看全部公司' not in empty_home
    failed_home = render_template('home.html', view=view, failed_runs=[{'id': 19, 'name': '新乳业', 'status': 'failed'}])
    assert '/runs/19' in failed_home and '研究失败' in failed_home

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


def test_home_still_reads_an_archived_daily_brief(ledger_monitor, web, owner_request, monkeypatch):
    """Briefs stopped on 2026-12-28; the newest saved valuation may still be one until the next evaluation."""
    (path, conn, principal, directory, sha), _, active, _ = ledger_monitor
    book = (conn, principal, directory, sha)

    def collect(capture, action, database):
        capture.now, capture.quote_day = NOW.replace(hour=14), NOW.date()
        prices = {'600001': ('9', '10'), domain.BENCHMARK: ('1.1', '1')}
        capture.quotes = capture.valuation_quotes = {
            code: domain.PriceQuote(price=Decimal(price), quote_date=NOW.date().isoformat(), quote_time='13:59:00',
                                    previous_close=Decimal(previous), source='sina')
            for code, (price, previous) in prices.items()}
        return capture

    monkeypatch.setattr(policy_service, '_collect', collect)
    save_monitor(ledger_monitor)
    fund = event(code=domain.BENCHMARK, shares=1000, price='1')
    bought = batch(book, [fund], shares=100, cash='9000')
    snapshot = Snapshot(positions={'600001': 100, domain.BENCHMARK: 1000}, cash='9000',
                        market_values={'600001': 1200, domain.BENCHMARK: 1000}, total_assets=Decimal('11200'))
    receipt = submit(book, bought.model_copy(update=dict(snapshot=snapshot)))
    assert receipt['status'] == 'posted', receipt
    assert overview.portfolio_overview(conn)['attention'] is None

    taken = policy_service.evaluate_monitor(conn, principal, path, 'evening', active['id'])
    result, context = taken['result'], taken['capture_context']
    dividends = result.pop('dividends')
    context['request']['action'], context['mode'] = 'policy.daily_brief', 'service_daily_brief_capture'
    brief = conn.execute("""INSERT INTO policy_evaluations(identity,activation_id,created_at,created_by,request_id,input,result,capture_context)
        SELECT identity,activation_id,created_at,created_by,'brief',input,?,? FROM policy_evaluations WHERE id=? RETURNING id""", (
        json.dumps(dict(status='ready', text='简报', snapshot=result, dividends=dividends)), json.dumps(context), taken['id'])).fetchone()
    view = overview.home_overview(conn)
    assert (view['policy']['id'], view['policy']['current']) == (brief['id'], True) and view['attention'] is not None
    lines = {h['code']: h['valuation'] for h in view['holdings']}
    held = lines[domain.BENCHMARK]
    assert (held['price'], held['market_value'], held['source']) == (Decimal('1.1'), 1100, 'evaluation')
    assert held['daily_change_pct'] == pytest.approx(10)
    figures = view['figures']
    assert [Decimal(str(figures[k])) for k in ('stock_value', 'fund_value', 'cash', 'total_assets')] == [900, 1100, 9000, 11000]
    # The brief carries no research comparison.
    assert overview.research_reminders(conn) is None
    page = html(web.home(owner_request('/')))
    assert '指数基金' in page and '距止损' in page and '待下次评估更新' not in page
    assert '需要处理' in html(web.monitor_detail(owner_request(f"/policy/evaluations/{brief['id']}"), brief['id']))


def test_posting_a_trade_keeps_dated_values_but_withholds_the_evaluations_judgment(ledger_monitor, web, owner_request,
                                                                                  monkeypatch):
    configured = ledger_monitor
    (_, conn, principal, directory, sha), _, _, _ = configured
    book = (conn, principal, directory, sha)
    day = NOW.date().isoformat()

    def collect(capture, action, database):
        capture.now, capture.quote_day = NOW.replace(hour=14), NOW.date()
        capture.quotes = {'600001': domain.PriceQuote(price=Decimal('9'), quote_date=day, quote_time='13:59:00',
                                                     previous_close=Decimal('10'), source='sina')}
        return capture

    def scan_close(price):
        conn.execute("INSERT INTO scans(status, requested_at, summary) VALUES ('done', ?, ?)",
                     (overview.db.now(), json.dumps({'closes': {'600001': {'last_close': price, 'last_close_date': day}}})))

    monkeypatch.setattr(policy_service, '_collect', collect)
    save_monitor(configured)
    scan_close(9.5)
    before = overview.portfolio_overview(conn)
    held = before['holdings'][0]
    # While it applies, the evaluation is the only price source: its stops and values share one quote.
    assert (held['valuation']['price'], held['valuation']['source']) == (Decimal('9'), 'evaluation')
    assert held['valuation']['daily_change_pct'] is not None and held['policy']['stop_price'] is not None
    assert Decimal(before['figures']['total_assets']) == Decimal(before['figures']['cash']) + 9 * held['position']['shares']

    assert submit(book, batch(book, [event(price='10')], shares=200, cash='9000'))['status'] == 'posted'
    after = overview.portfolio_overview(conn)
    held = after['holdings'][0]
    value = held['valuation']
    # The same day's close is newer than an intraday quote, and it values today's shares and cost.
    assert (value['price'], value['as_of'], value['source'], value['market_value']) == (Decimal('9.5'), day, 'scan_close', 1900)
    assert value['gain'] == 1900 - 200 * Decimal(str(held['position']['cost_price']))
    assert (after['figures']['cash'], after['figures']['total_assets']) == (9000, 10900)
    assert after['figures']['stop_risk_pct'] is after['figures']['stop_risk_limit_pct'] is None
    assert held['policy']['stop_price'] is held['policy']['stop_risk_pct'] is None and after['attention'] is None
    assert overview.company_overview(conn, '600001')['valuation'] == value
    page = html(web.home(owner_request('/')))
    assert '1,900' in page and '10,900' in page and '距止损' not in page

    # A payout after the close makes that price incomparable, so nothing is valued rather than guessed.
    payout = event('dividend', shares=0, price=0, cash='10', broker_id='payout',
                   occurred_at=f'{NOW.date() + timedelta(days=1)}T09:00:00+08:00')
    monkeypatch.setattr(acct_ledger.db, 'now', lambda: f'{NOW.date() + timedelta(days=1)}T16:00:00+08:00')
    receipt = submit(book, batch(book, [payout], version=1, shares=200, cash='9010'))
    assert receipt['status'] == 'posted', receipt
    unpriced = overview.portfolio_overview(conn)
    assert unpriced['holdings'][0]['valuation']['price'] is None
    assert unpriced['figures']['total_assets'] is None and unpriced['figures']['cash'] == 9010
    assert '暂不合计总资产' in html(web.home(owner_request('/')))
