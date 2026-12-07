"""Research uses captured disclosures and reports. Ledger associations use the existing scoped book fixture."""
import json
import re
from html import unescape

import pytest

from a_share_research import db, integrity, overview, reading, scans, service, template_filters
from a_share_research.account import cycle_analysis
from a_share_research.policy import account_input, registry as policies
from a_share_research.tools.registry import Context, invoke
from support.account_analysis import request, rewrite
from support.policy import run_monitor as save_monitor
from support.positions import batch, event, state, submit
from support.scans import CATALOG, priced, run_scan
from support.web import page_request


def html(response, status=200):
    assert response.status_code == status and response.media_type == "text/html"
    return unescape(response.body.decode())


def test_owner_subscription_and_scan_routes_return_json_to_browser(web, owner_request, bound_book):
    subscriptions = scans.replace_subscriptions(web.conn, ['603606'], catalog=CATALOG)
    scan_id = scans.submit(web.conn)
    listing = web.subscription_detail(owner_request('/subscriptions'))
    weekly = web.weekly_scan_detail(owner_request('/scans/weekly'))
    scan = web.scan_detail(owner_request(f'/scans/{scan_id}'), scan_id)
    for response in (listing, weekly, scan):
        assert response.status_code == 200 and response.media_type == 'application/json'
    assert json.loads(listing.body) == subscriptions
    scope = json.loads(weekly.body)['scan_scope']
    assert {item['code'] for item in scope if 'holding' in item['origins']} == {'600001'}
    assert json.loads(scan.body) == scans.view(web.conn, scan_id)


def test_overview_display_formats():
    assert template_filters.shanghai_minute('2026-11-20 11:43:49.601366+08:00') == '2026-11-20 11:43'
    assert template_filters.shanghai_minute('2026-11-19T16:01:49Z') == '2026-11-20 00:01'
    assert template_filters.shanghai_minute('2026-11-01') == '2026-11-01'
    assert template_filters.decimal_format(1.266986874755609, '.2f') == '1.27'
    assert template_filters.decimal_format(0, '.2f') == '0.00'
    gap = {'field': 'industry_change_pct', 'minimum_action': 'supply a same-day industry comparison'}
    assert template_filters.monitor_gap(gap) == '行业涨跌幅 · 补充同一交易日的行业涨跌幅'
    assert template_filters.monitor_gap(dict(field='new_field', minimum_action='new hint')) == 'new_field · new hint'


def test_monitor_page_orders_alerts_names_partial_cause_and_sorts_stop_distance():
    # Shapes as saved by production monitor evaluation 1316 (2026-12-03), trimmed to the fields the page reads.
    comparison = lambda holding, ret, gap: {
        'candidate': {'code': '002468', 'report_id': 215}, 'candidate_neutral_return': 0.11705,
        'holding': {'code': holding}, 'holding_neutral_return': ret, 'net_advantage': gap}
    policy = {
        'account': {'portfolio_value': 98424.53, 'ledger_cash': 12665.53, 'total_stop_risk_pct': 14.09,
                    'risk_policy': {'max_portfolio_risk_pct': 18}, 'portfolio_value_as_of': '2026-12-03T15:36:00+08:00'},
        'holdings': [
            {'code': '601899', 'name': '紫金矿业', 'quote': {'price': 24.7}, 'stop_loss_15': 18.95, 'stop_loss_20': 17.332,
             'stop_risk_pct': 6.74, 'portfolio_weight_pct': 22.6},
            {'code': '000963', 'name': '华东医药', 'quote': {'price': 24.02}, 'stop_loss_15': 24.824, 'stop_loss_20': 23.364,
             'stop_risk_pct': 0.53, 'portfolio_weight_pct': 19.5},
            {'code': '603606', 'name': '东方电缆', 'quote': None, 'stop_loss_15': 32.125, 'stop_loss_20': 30.235,
             'stop_risk_pct': None, 'portfolio_weight_pct': None},
        ],
        'research': {'candidates': [{'code': '002468', 'card': {'name': '申通快递'}}], 'holdings': []},
        'escalations': [
            {'code': '601899', 'reason_code': 'l3_candidate', 'detail': 'L3 state requires verification (versioned)'},
            {'code': '603606', 'reason_code': 'l3_watch', 'detail':
             'L3 condition 35 is watch (as_of 2026-10-30, next_review 2027-04-30); no new risk'},
            {'code': '601899', 'reason_code': 'risk_budget_exceeded', 'detail':
             'scope=position; amount=6631.2 CNY; principal=5200.2 CNY; unrealized_gain=1431 CNY; ratio=6.73734%; limit=6%'},
            {'code': '000963', 'reason_code': 'price_stop_1', 'detail': 'current price reached the stored first stop line'},
        ],
        'data_gaps': [],
        'review_prompts': [
            {'code': '002468', 'kind': 'opportunity_cost', 'detail': '申通快递 002468 中性年化 11.71%……',
             'evidence': {'comparisons': [comparison('601600', 0.077, 0.032), comparison('603606', 0.059, 0.0498)]}},
            {'code': '002468', 'kind': 'research_opportunity', 'detail': '002468：进入买入区间', 'evidence': {}},
        ],
    }
    page = template_filters.monitor_page(policy)
    assert page['figures']['cash'] == 12665.53 and page['figures']['stop_risk_limit_pct'] == 18
    # Stop line before risk budget, both ahead of reviews; the watch row is set apart.
    assert page['urgent'] == [('华东医药', '现价已触及第一档止损参考价'),
                              ('紫金矿业', '单只止损参考风险 6631.2 元，占 6.74%，超过上限 6%（其中本金风险 5200.2 元、浮盈风险 1431 元）')]
    assert page['review'] == [('紫金矿业', 'L3 持仓论点待核实：有条件尚待核实')]
    assert [who for who, _ in page['watch']] == ['东方电缆']
    assert page['unverified'] == ['紫金矿业']
    switch, = page['switches']
    assert (switch['name'], switch['report_id']) == ('申通快递', 215)
    assert [name for name, _, _ in switch['rows']] == ['东方电缆', '601600']
    assert page['prompts'] == [('申通快递', '进入买入区间')]
    # Broken first stop leads, unpriced rows last.
    assert [h['name'] for h in page['holdings']] == ['华东医药', '紫金矿业', '东方电缆']
    assert round(page['holdings'][0]['distance_pct'], 1) == -3.2
    # A recorded gap explains partial data itself, so the L3 fallback stays silent.
    gapped = policy | {'data_gaps': [{'code': '601899', 'field': 'l3', 'minimum_action': 'active thesis version missing'}]}
    assert template_filters.monitor_page(gapped)['unverified'] == []
    # Evaluations saved before the ledger valued cash still render.
    old = policy | {'account': {k: v for k, v in policy['account'].items() if k not in ('ledger_cash', 'risk_policy')}}
    assert template_filters.monitor_page(old)['figures'] | {} == {
        'total_assets': 98424.53, 'cash': None, 'cash_pct': None, 'stop_risk_pct': 14.09,
        'stop_risk_limit_pct': None, 'priced_at': '2026-12-03T15:36:00+08:00'}


def test_monitor_lines_render_saved_english_details_and_collapse_repeated_gaps():
    # Escalation details and gaps as saved by production monitor evaluation 519 (2026-11-20).
    gap = {'field': 'industry_change_pct', 'minimum_action': 'supply a same-day industry comparison'}
    policy = {
        'holdings': [{'code': '002050', 'name': '三花智控'}, {'code': '601899', 'name': '紫金矿业'},
                     {'code': '603606', 'name': '东方电缆'}],
        'escalations': [
            {'code': '002050', 'reason_code': 'daily_drop', 'detail': 'daily change -3.50% is at or below -3%'},
            {'code': '601899', 'reason_code': 'l3_candidate', 'detail': 'L3 state requires verification (versioned)'},
            {'code': '603606', 'reason_code': 'l3_watch', 'detail':
             'L3 condition 35 is watch (as_of 2026-10-30, next_review 2027-04-30); no new risk'},
            {'code': None, 'reason_code': 'risk_budget_exceeded', 'detail':
             'scope=portfolio; amount=81234.5 CNY; principal=unknown; unrealized_gain=unknown; ratio=8.41234%; '
             'limit=8%; denominator=967078 CNY; denominator_source=explicit; account_scope=all'},
            {'code': '601899', 'reason_code': 'new_reason', 'detail': 'unmapped detail'},
        ],
        'data_gaps': [dict(gap, code=code) for code in ('002050', '601899', '603606')],
    }
    assert template_filters.monitor_lines(policy) == [
        ('三花智控', '当日涨跌 -3.50%，已到 -3% 提醒线'),
        ('紫金矿业', 'L3 持仓论点待核实：有条件尚待核实'),
        ('东方电缆', 'L3 条件 #35 观察中（资料截至 2026-10-30，下次复核 2027-04-30），无新增风险'),
        ('', '组合止损参考风险 81234.5 元，占 8.41%，超过上限 8%'),
        ('紫金矿业', 'unmapped detail'),
        ('三花智控、紫金矿业、东方电缆', '行业涨跌幅 · 补充同一交易日的行业涨跌幅'),
    ]
    # Overview read models carry no holdings list; lines fall back to codes, and own_code drops self-prefix.
    assert template_filters.monitor_lines({'escalations': [], 'data_gaps': [dict(gap, code='002050')]}) == [
        ('002050', '行业涨跌幅 · 补充同一交易日的行业涨跌幅')]
    assert template_filters.monitor_lines({'escalations': [], 'data_gaps': [dict(gap, code='002050')]}, '002050') == [
        ('', '行业涨跌幅 · 补充同一交易日的行业涨跌幅')]

    # Tier gaps recorded as both escalation and data_gap collapse; P3, cache, alert and attribution render in Chinese.
    rich = {
        'holdings': [{'code': '002050', 'name': '三花智控'}],
        'escalations': [
            {'code': '002050', 'reason_code': 'tier_review_due',
             'detail': 'verify quarterly/interim L3 evidence and three-star timing for path A'},
            {'code': '002050', 'reason_code': 'alert_review_due', 'detail': 'alert price_stop2_liquidity_defer is due'},
            {'code': '002050', 'reason_code': 'risk_budget_exceeded',
             'detail': 'scope=position; amount=12000 CNY; principal=8000 CNY; unrealized_gain=4000 CNY; '
                       'ratio=2.4%; limit=2%; denominator=500000 CNY'},
        ],
        'data_gaps': [
            {'code': '002050', 'field': 'tier',
             'minimum_action': 'verify quarterly/interim L3 evidence and three-star timing for path A'},
            {'code': '002050', 'field': 'p3_liquidity_gate', 'minimum_action': 'complete P3 review: quote_untradeable'},
            {'code': None, 'field': 'industry_context', 'minimum_action': 'restore same-industry context (CACHE_STALE)'},
        ],
        'review_prompts': [
            {'code': '002050', 'detail': '002050 收盘价 25.00 处于测算透支区'},
            {'code': None, 'detail': '论点卡状态未知'},
        ],
    }
    assert template_filters.monitor_lines(rich) == [
        ('三花智控', '分档退出条件 · 核对路径 A 的季报或中报 L3 证据及三星时点'),
        ('三花智控', '预警「第二档止损流动性延迟复核」已到复核日'),
        ('三花智控', '单只止损参考风险 12000 元，占 2.4%，超过上限 2%（其中本金风险 8000 元、浮盈风险 4000 元）'),
        ('三花智控', 'P3 流动性复核 · 完成 P3 流动性复核（个股当前不可交易）'),
        ('', '行业对照资料 · 补充同行业对照资料（缓存已过期）'),
    ]
    assert template_filters.monitor_prompts(rich) == [
        ('三花智控', '收盘价 25.00 处于测算透支区'),
        ('', '论点卡状态未知'),
    ]


def test_reopening_detaches_thesis_and_monitor_from_the_closed_cycle(ledger_monitor, web, owner_request):
    configured = ledger_monitor
    (path, conn, principal, directory, sha), _, active, _ = configured
    book = (conn, principal, directory, sha)
    cycle_analysis.update(conn, principal, 'a', 'legacy:1', request(book, [rewrite(retire_l3_ids=[])]), directory)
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
    profile = conn.execute("SELECT profile_identity FROM policy_v0_account_openings WHERE account_id='a'").fetchone()[0]
    buy = event(price='10', broker_id='structural-reopen', occurred_at='2026-11-03T10:00:00+08:00')
    reopened = batch(book, [buy], version=1, shares=100, cash='10200',
                     entries={'0': dict(policy_identity=profile, framework='A通用', name='Structural reopened')})
    posted = submit(book, reopened)
    assert posted['status'] == 'posted'
    cycle_id = state(book)['projection']['cycles'][-1]['cycle_id']
    cycle_analysis.initialize(conn, principal, 'a', cycle_id, cycle_analysis.Initialize(
        expected_account_version=2, evidence_hashes=[sha]), directory)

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
    conn.execute('DELETE FROM account_source')
    for read, record_id in ((overview.monitor_detail, receipt['id']), (overview.receipt_detail, posted['receipt_id'])):
        with pytest.raises(service.RequestError, match='绑定账户'):
            read(conn, record_id)


def test_reopening_without_v0_framework_keeps_positions_readable_until_void_and_repost(ledger_monitor, tmp_path):
    configured = ledger_monitor
    (path, conn, principal, directory, sha), _, _, _ = configured
    book = (conn, principal, directory, sha)
    ctx = Context(conn, path, principal)
    assert submit(book, batch(book, [event('sell')], shares=0, cash='11200'))['status'] == 'posted'
    buy = event(price='10', broker_id='structural-reopen', occurred_at='2026-11-03T10:00:00+08:00')
    bare = batch(book, [buy], version=1, shares=100, cash='10200')
    posted = invoke(ctx, 'account_submit', {'batch': bare.model_dump(mode='json')})['data']
    assert posted['status'] == 'posted' and posted['version'] == 2
    cycle = state(book)['projection']['cycles'][-1]
    assert cycle['policy_identity'] is None and cycle['shares'] == 100

    assert integrity.check(path, tmp_path / 'pdf')[0] == []
    current = invoke(ctx, 'account_current', {})['data']
    assert current['codes'] == ['600001']
    gap, = current['policy_gaps']
    assert 'v0 政策框架待补' in gap and '600001' in gap and cycle['cycle_id'] in gap
    assert overview.holdings_snapshot(conn, '600001', frozen_at=db.now())['policy_gaps'] == [gap]
    assert overview.holdings_snapshot(conn, '603606', frozen_at=db.now())['policy_gaps'] == []
    portfolio = overview.portfolio_overview(conn)
    holding, = portfolio['holdings']
    assert holding['position']['cycle_id'] == cycle['cycle_id'] and holding['position']['shares'] == 100
    assert holding['position']['cost_price'] == '10' and holding['position']['buy_date'] == '2026-11-03'
    assert holding['position']['revision_id'] is None and holding['position']['theses'] == []
    assert gap in portfolio['gaps']
    company = invoke(ctx, 'research_company_overview', {'code': '600001'})['data']
    assert company['held'] and company['position'] == holding['position'] and gap in company['account_gaps']
    with pytest.raises(policies.PolicyError, match='v0 政策框架待补') as refused:
        save_monitor(configured)
    assert refused.value.status == 409 and cycle['cycle_id'] in str(refused.value)

    profile = conn.execute("SELECT profile_identity FROM policy_v0_account_openings WHERE account_id='a'").fetchone()[0]
    complete = {'0': dict(policy_identity=profile, framework='A通用', name='Structural reopened')}
    backfill = invoke(ctx, 'account_submit', {'batch': batch(book, [buy], version=2, shares=100, cash='10200',
                                                              entries=complete).model_dump(mode='json')})['data']
    assert backfill['status'] == 'conflict' and state(book)['version'] == 2
    buy_id, = conn.execute('SELECT max(id) FROM account_journal').fetchone()
    corrected = batch(book, [buy], version=2, shares=100, cash='10200', entries=complete, voids=[buy_id])
    assert invoke(ctx, 'account_submit', {'batch': corrected.model_dump(mode='json')})['data']['status'] == 'posted'
    cycle_id = state(book)['projection']['cycles'][-1]['cycle_id']
    cycle_analysis.initialize(conn, principal, 'a', cycle_id, cycle_analysis.Initialize(
        expected_account_version=3, evidence_hashes=[sha]), directory)
    assert invoke(ctx, 'account_current', {})['data']['policy_gaps'] == []
    receipt = save_monitor(configured)
    assert receipt['capture_context']['source']['account_version'] == 3
    assert integrity.check(path, tmp_path / 'pdf')[0] == []


def test_new_cycle_without_analysis_names_the_initialization_tool(ledger_monitor):
    (path, conn, principal, directory, sha), _, _, calls = ledger_monitor
    book = (conn, principal, directory, sha)
    ctx = Context(conn, path, principal)
    assert submit(book, batch(book, [event('sell')], shares=0, cash='11200'))['status'] == 'posted'
    profile = conn.execute("SELECT profile_identity FROM policy_v0_account_openings WHERE account_id='a'").fetchone()[0]
    buy = event(price='10', broker_id='structural-reopen', occurred_at='2026-11-03T10:00:00+08:00')
    complete = {'0': dict(policy_identity=profile, framework='A通用', name='Structural reopened')}
    assert submit(book, batch(book, [buy], version=1, shares=100, cash='10200', entries=complete))['status'] == 'posted'
    cycle_id = state(book)['projection']['cycles'][-1]['cycle_id']

    gap, = invoke(ctx, 'account_current', {})['data']['policy_gaps']
    for expected in ('新周期尚未建立账户周期分析', '600001', cycle_id,
                     'account_cycle_analysis_initialize', '无需作废成交'):
        assert expected in gap
    portfolio = overview.portfolio_overview(conn)
    assert portfolio['gaps'].count(gap) == 1
    holding, = portfolio['holdings']
    assert holding['position']['revision_id'] is None and gap not in holding['gaps']
    company = overview.company_overview(conn, '600001')
    assert company['account_gaps'].count(gap) == 1 and gap not in company['gaps']
    with pytest.raises(account_input.AnalysisBaselineGap):
        account_input.read(conn, path.parent, conn.execute(
            'SELECT mode,source_sha256,updated_at,watermark FROM account_source').fetchone())
    with pytest.raises(policies.PolicyError) as refused:
        save_monitor(ledger_monitor)
    assert refused.value.status == 409 and str(refused.value) == gap and calls == []

    cycle_analysis.initialize(conn, principal, 'a', cycle_id, cycle_analysis.Initialize(
        expected_account_version=2, evidence_hashes=[sha]), directory)
    assert invoke(ctx, 'account_current', {})['data']['policy_gaps'] == []
    assert save_monitor(ledger_monitor)['capture_context']['source']['account_version'] == 2


def test_same_instant_open_and_add_recover_only_when_voided_and_reposted_together(ledger_monitor):
    (_, conn, principal, directory, sha), _, _, _ = ledger_monitor
    book = (conn, principal, directory, sha)
    assert submit(book, batch(book, [event('sell')], shares=0, cash='11200'))['status'] == 'posted'
    buys = [event(price='10', broker_id=f'structural-{name}', occurred_at='2026-11-03T10:00:00+08:00')
            for name in ('same-instant-open', 'same-instant-add')]
    assert submit(book, batch(book, buys, version=1, cash='9200'))['status'] == 'posted'
    with pytest.raises(policies.PolicyError, match='若同成交时刻已有后续加仓流水.*一并作废重提'):
        save_monitor(ledger_monitor)

    profile = conn.execute("SELECT profile_identity FROM policy_v0_account_openings WHERE account_id='a'").fetchone()[0]
    complete = {'0': dict(policy_identity=profile, framework='A通用', name='Structural reopened')}
    opening_id, addition_id = [row[0] for row in conn.execute('SELECT id FROM account_journal ORDER BY id')][-2:]
    alone = batch(book, buys[:1], version=2, cash='9200', entries=complete, voids=[opening_id])
    assert submit(book, alone)['status'] == 'conflict' and state(book)['version'] == 2
    together = batch(book, buys, version=2, cash='9200', entries=complete, voids=[opening_id, addition_id])
    assert submit(book, together)['status'] == 'posted'
    cycle = state(book)['projection']['cycles'][-1]
    assert cycle['shares'] == 200 and cycle['cycle_id'] == 'event:' + conn.execute(
        'SELECT business_id FROM account_journal WHERE id=?', (opening_id,)).fetchone()[0]
    cycle_analysis.initialize(conn, principal, 'a', cycle['cycle_id'], cycle_analysis.Initialize(
        expected_account_version=3, evidence_hashes=[sha]), directory)
    receipt = save_monitor(ledger_monitor)
    assert receipt['capture_context']['source']['account_version'] == 3
    assert [h['shares'] for h in receipt['input']['local']['holdings']] == [200]


def test_corrupt_monitor_is_a_gap_in_overviews_and_a_conflict_on_its_deep_link(ledger_monitor, web, owner_request):
    configured = ledger_monitor
    (_, conn, _, _, _), _, _, _ = configured
    receipt = save_monitor(configured)
    conn.execute('DROP TRIGGER policy_evaluations_no_update')
    conn.execute("UPDATE policy_evaluations SET capture_context_hash=? WHERE id=?", ('0' * 64, receipt['id']))

    portfolio = overview.portfolio_overview(conn)
    holding, = portfolio['holdings']
    company = overview.company_overview(conn, holding['code'])
    assert company['held'] and company['position'] == holding['position']
    assert portfolio['policy'] is None and company['policy'] is None
    assert company['account_gaps'] == portfolio['gaps']
    assert '政策采集来源哈希不一致' in company['account_gaps']
    assert '政策采集来源哈希不一致' not in company['gaps']

    path = f"/policy/evaluations/{receipt['id']}"
    assert '政策采集来源哈希不一致' in html(web.monitor_detail(owner_request(path), receipt['id']), 409)
    response = web.monitor_detail(owner_request(path, accept='application/json'), receipt['id'])
    assert response.status_code == 409 and json.loads(response.body)['detail'] == '政策采集来源哈希不一致'


def test_public_research_and_open_disclosures_survive_an_unavailable_account(web, owner_request):
    conn = web.conn
    priced(conn)
    code = '603606'
    scans.replace_subscriptions(conn, [code], catalog=CATALOG)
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
    scans.replace_subscriptions(conn, [code], catalog=CATALOG)
    run_scan(conn)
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
    assert view['policy']['status_text'] == template_filters.monitor_status(evaluation['result'])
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
    from a_share_research.policy.registry import PolicyError

    (_, conn, _, directory, sha), _, _, _ = configured
    portfolio = overview.portfolio_overview(conn)
    holding, = portfolio['holdings']
    company = overview.company_overview(conn, holding['code'])
    evidence = directory / sha
    original = evidence.read_bytes()
    evidence.write_bytes(b'altered evidence fixture')

    assert overview.portfolio_overview(conn) == portfolio
    assert overview.company_overview(conn, holding['code']) == company
    with pytest.raises(PolicyError, match='证据无法核对'):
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
    from a_share_research import overview
    result = {'action_status': 'review_candidate', 'review_status': 'review_required', 'data_status': 'partial',
              'holdings': [{'code': '601899', 'name': '紫金矿业'}, {'code': '000963', 'name': '华东医药'},
                           {'code': '603606', 'name': '东方电缆'}],
              'data_gaps': [], 'escalations': [
                  {'candidate': 'review', 'code': '601899', 'reason_code': 'l3_candidate',
                   'detail': 'L3 state requires verification (versioned)'},
                  {'candidate': 'action', 'code': '000963', 'reason_code': 'price_stop_1', 'detail': 'price at stop 1'},
                  {'candidate': 'review', 'code': '603606', 'reason_code': 'l3_watch', 'detail': 'watch'}]}
    alerts = overview.attention({'result': result})
    assert [a['who'] for a in alerts['urgent']] == ['华东医药'] and [a['who'] for a in alerts['review']] == ['紫金矿业']
    assert [a['who'] for a in alerts['watch']] == ['东方电缆']
    policy = {'path': '/policy/evaluations/1433', 'as_of': '2026-12-07T10:29:12+08:00', 'account_version': 5,
              'escalations': [], 'data_gaps': []}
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
    ledger = {'mode': 'ledger', 'version': 6, 'path': '/account/ledger', 'source_updated_at': '2026-11-12T16:41:00+08:00',
              'latest_receipt': None, 'last_receipt': None}
    stale_company = held | {
        'code': '000963', 'name': '华东医药', 'position': {'shares': 500, 'buy_date': '2026-10-15'},
        'policy': policy | {'weight_pct': 25.0, 'gain_pct': 12.3, 'stop_risk_pct': 4.56, 'escalations': [result['escalations'][1]]},
    }
    stale_view = view | {'account': ledger, 'attention': None, 'holdings': [view['holdings'][0], stale_company]}
    newer = render_template('overview.html', view=stale_view, session=None)
    assert '500 股' in newer and '账本已更新到版本 6' in newer
    for leak in ('华东医药 · ', 'price at stop 1', '占 <span class="num">25.0%</span>', '+12.3%', '4.56%'):
        assert leak not in newer
    stale_detail = render_template('overview.html', view=stale_company | {'account': ledger, 'account_gaps': []}, session=None)
    assert '账本已更新到版本 6' in stale_detail and '暂无待补证据与公告记录' in stale_detail
    for leak in ('price at stop 1', '4.56%', '<h3>待补证据与公告</h3>'):
        assert leak not in stale_detail
    current_detail = render_template(
        'overview.html', view=stale_company | {'account': ledger | {'version': 5}, 'account_gaps': []}, session=None,
    )
    assert '4.56%' in current_detail and '<h3>待补证据与公告</h3>' in current_detail and 'price at stop 1' in current_detail
    stale_link = TEMPLATE_ENV.from_string(
        "{% from '_overview.html' import stock_overview_link %}{{ stock_overview_link(company) }}"
    ).render(company=held | {'code': '000963', 'account': ledger,
                             'policy': policy | {'escalations': [result['escalations'][1]]}})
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
    from a_share_research.policy.v0.risk_budget import policy as risk_policy
    from support.positions import event

    database, conn, principal, directory, sha = bound_book
    params = risk_policy(6, 18) | dict(drawdown_halt_amount=15000, slippage_bps=10)
    manifest = registry.register(conn, params)
    active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='scores-policy', reason='test')

    def save_change(close_day: str, total_assets: str, legs: list[dict], *, origin_host: bool = False,
                    valid_until: str = '2026-11-25', sim_result: dict | None = None):
        snap = cap_rec.Snapshot(
            as_of=datetime.fromisoformat(f'{close_day}T15:00:00+08:00'),
            account_scope='structural-scope',
            cash=Decimal('10000'),
            total_assets=Decimal(total_assets),
            holdings={'600001': cap_rec.PricedHolding(100, 100, Decimal('8'), 'A', Decimal('10'))},
            candidate_closes={'600002': Decimal('20')}, ready_codes=('600002',),
            pool_high_water=Decimal(total_assets),
            pool_drawdown=Decimal('0'),
            identity=manifest['identity'],
            activation_id=active['id'],
            evidence_refs={'report_ids': [], 'monitor_evaluation_ids': []},
        )
        proposal = dict(
            decision='change',
            holdings={'600001': dict(action='reduce', reason='降低集中度')},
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
            request_id=service.capital_request_id('structural-scope', close_day),
            created_by=principal.key_id,
            snapshot=snap,
            proposal=proposal,
            ruling=dict(legs=ruling_legs, reductions=reductions, cash_after=10000.0, total_stop_risk_pct=5.0),
            candidate_codes=snap.candidate_closes,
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
    # 4. Second distinct AI change (+500 on 30000 base -> combined AI latest = (100+500)/(10000+30000)*100 = 1.5%).
    save_change('2026-11-17', '30000',
                [dict(side='sell', code='600001', shares=100),
                 dict(side='buy', code='600002', shares=200, framework='A')],
                valid_until='2026-11-20',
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
    scores = overview.capital_scores(conn, 'structural-scope', nav_view=nav_view)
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
    assert overview.capital_scores(conn, 'structural-scope')['owner_activity']['execution_basis_gap'] is None


def test_capital_scores_split_partial_pending_and_strict_basis_gap(bound_book):
    from datetime import date, datetime, timedelta
    from decimal import Decimal
    from a_share_research import capital_recommendations as cap_rec, gate
    from a_share_research.account import ledger as acct_ledger
    from a_share_research.account.reconciliation import Opening, Snapshot, project
    from a_share_research.policy import registry
    from a_share_research.policy.v0.risk_budget import policy as risk_policy
    from support.positions import event

    _, conn, principal, directory, sha = bound_book
    params = risk_policy(6, 18) | dict(drawdown_halt_amount=15000, slippage_bps=10)
    manifest = registry.register(conn, params)
    active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='split-policy', reason='test')

    def save_change(close_day: str, total_assets: str, holding_shares: int, legs: list[dict], *,
                    valid_until: str, sim_result: dict | None = None):
        snap = cap_rec.Snapshot(
            as_of=datetime.fromisoformat(f'{close_day}T15:00:00+08:00'),
            account_scope='structural-scope',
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
            holdings={'600001': dict(action='reduce', reason='调整')},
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
            request_id=service.capital_request_id('structural-scope', close_day),
            created_by=principal.key_id,
            snapshot=snap,
            proposal=proposal,
            ruling=dict(legs=ruling_legs, reductions={}, cash_after=10000.0, total_stop_risk_pct=5.0),
            candidate_codes=snap.candidate_closes,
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
    scores = overview.capital_scores(conn, 'structural-scope', nav_view=nav_view)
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
    from support.templates import render as render_template
    from a_share_research import overview, template_filters

    conc = {'kind': 'industry', 'industry': '电气设备', 'codes': ['002050', '603606'],
            'stock_value_pct': 46.2, 'stop_risk_pct': 9.4, 'stop_risk_limit_pct': 9.0}
    result = {
        'as_of': '2026-12-06T22:03:48+08:00',
        'action_status': 'review_candidate', 'data_status': 'partial', 'review_status': 'review_required',
        'account': {'portfolio_value': 100000.0, 'ledger_cash': 10000.0, 'total_stop_risk_pct': 12.0,
                    'risk_policy': {'max_portfolio_risk_pct': 18}, 'portfolio_value_as_of': '2026-12-04T15:35:00+08:00',
                    'concentration': [conc]},
        'holdings': [
            {'code': '002050', 'name': '三花智控', 'quote': {'price': 32.0, 'status': 'prior_close'},
             'stop_loss_15': 28.0, 'stop_loss_20': 26.0, 'stop_risk_pct': 5.0, 'portfolio_weight_pct': 25.0},
            {'code': '603606', 'name': '东方电缆', 'quote': {'price': 34.0, 'status': 'prior_close'},
             'stop_loss_15': 30.0, 'stop_loss_20': 28.0, 'stop_risk_pct': 4.4, 'portfolio_weight_pct': 21.2},
        ],
        'data_gaps': [],
        'escalations': [{'code': '603606', 'reason_code': 'l3_watch',
                         'detail': 'L3 condition 35 is watch (as_of 2026-10-30, next_review 2027-04-30); no new risk'}],
        'review_prompts': [],
    }
    page = template_filters.monitor_page(result)
    assert page['prior_close'] is True
    assert page['watch'][0] == ('三花智控、东方电缆', '行业集中 电气设备：占股票市值 46%，止损风险 9.4% / 提示线 9%')
    assert page['watch'][1][0] == '东方电缆'
    alerts = overview.attention({'result': result})
    assert alerts['watch'][0] == {'who': '三花智控、东方电缆', 'text': '行业集中 电气设备：占股票市值 46%，止损风险 9.4% / 提示线 9%'}

    view = {'id': 1410, 'identity': 'policy:test', 'activation_id': 51, 'request_id': 'req-1410',
            'created_at': '2026-12-06T22:03:48+08:00', 'capture_context': {'source': {'account_version': 5}},
            'result': result}
    detail_html = render_template('monitor_detail.html', view=view, session=None)
    assert '休市或开盘前按最近已完成交易日收盘价计价，须待开市取得当日行情后再复核' in detail_html
    assert '三花智控、东方电缆 · 行业集中 电气设备' in detail_html

    fresh_result = result | {'holdings': [h | {'quote': {'price': 32.0, 'status': 'fresh'}} for h in result['holdings']]}
    assert template_filters.monitor_page(fresh_result)['prior_close'] is False
    fresh_html = render_template('monitor_detail.html', view=view | {'result': fresh_result}, session=None)
    assert '休市或开盘前按最近已完成交易日收盘价计价' not in fresh_html

