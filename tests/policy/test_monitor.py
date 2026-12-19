"""Monitor engine, domain routing, concentration, daily brief, and presentation contracts."""
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
from types import SimpleNamespace
from typing import get_args

import pytest
from pydantic import TypeAdapter, ValidationError

from a_share_research import market, template_filters
from a_share_research.account.cycle_models import CycleAlert, CycleAnalysisState, CyclePolicyBaseline, L3Condition, Thesis
from a_share_research.account.positions import Cycle, PositionSeed, replay
from a_share_research.account.reconciliation import Event
from a_share_research.core.providers import sina_quotes, tushare_fundamentals
from a_share_research.policy import domain, framework_catalog, models, monitor_engine as engine, portfolio_scenario, position_size
from policy.helpers import snapshot, stock

D = Decimal
NOW = datetime.fromisoformat('2026-12-10T10:00:00+08:00')
CODE = '000963'
POLICY = dict(policy_id='sample', source='policy_file', account_scope='paper', currency='CNY',
              confirmed_at='2026-01-01T00:00:00+08:00', effective_from='2026-01-01T00:00:00+08:00',
              confirmation_ref='test', max_position_risk_pct=2, max_portfolio_risk_pct=8,
              field_sources=dict(max_position_risk_pct='policy_file', max_portfolio_risk_pct='policy_file'))
INDUSTRY_CACHE = Path('unused-industry-cache.json')
SUNDAY = datetime.fromisoformat('2026-12-06T10:00:00+08:00')
FRIDAY = '2026-12-04'
INDUSTRIES = {'601012': '电气设备', '300750': '电气设备', '600900': '水力发电',
              '002050': '家用电器', '601899': '铜', '000963': '医药商业', '600519': '白酒'}
BREADTH = dict(limit_down_count=10, universe=5000, eligible_count=4800, unresolved_count=0, coverage='full',
               status='final', source='official exchange', as_of=NOW.isoformat(), is_final=True)
SIGNAL = TypeAdapter(models.Escalation)


def baseline(**seed):
    return CyclePolicyBaseline(policy_identity='policy:fixture', framework='A通用', framework_confident=True,
                               stop_loss_pct=(D('.85'), D('.8')), main_entry_ratio=D('.3'), **seed)


def seeded(**overrides):
    fields = dict(seed_reference_cost=D(10), seed_stop_loss=(D('8.456'), D('7.901')),
                  seed_initial_shares=60, seed_main_entry_basis=D(1000), seed_additions_since_main=D(0))
    return baseline(**(fields | overrides))


def facts(shares=100, *, code=CODE, policy=None, events=(), distributions=None, analysis=None):
    cycle = Cycle(cycle_id='cycle-' + code, code=code, name=code, shares=shares,
                  cost_price='10', buy_date=date(2026, 6, 10))
    return engine.CycleFacts(cycle=cycle, analysis=analysis or CycleAnalysisState(policy_baseline=policy),
                             events=list(events), position_distributions=distributions or {})


def step(key, kind, before, *, day='2026-08-06', cost='10', code=CODE, **event):
    return engine.CycleEvent(business_id=key, before_shares=before, before_cost=cost,
                             event=Event(occurred_at=day + 'T10:00:00+08:00', code=code, kind=kind, **event))


def quote(price='10', *, stamp=NOW, previous_close='10'):
    return domain.PriceQuote(price=price, quote_date=stamp.date().isoformat(), quote_time=stamp.strftime('%H:%M:%S'),
                             source='fixture', previous_close=previous_close, industry_change_pct=0)


def monitor(cycles, quotes, **args):
    return engine.evaluate_monitor(cycles, quotes, **(dict(now=NOW, account_scope='paper', risk_policy=POLICY,
                                                          ledger_cash=D('9000')) | args))


# --- Domain routing, quote prefixes, and trading hours ---


@pytest.mark.parametrize('industry', [None, '', '未知', '未知（新浪fallback）'])
def test_infer_framework_unknown_industry_not_confident(industry):
    framework, confident = domain.infer_framework(industry)
    assert framework == 'A通用' and confident is False


def test_bse_and_fund_exchange_quote_prefixes():
    assert [sina_quotes.sina_query_prefix(c) for c in ('920189', '430570', '872925', '600036', '000001', '300750')] == [
        'bj', 'bj', 'bj', 'sh', 'sz', 'sz']
    assert [sina_quotes.sina_query_prefix(c) for c in ('515800', '588000', '159915')] == ['sh', 'sh', 'sz']


def test_is_a_share_trading_hours_boundaries():
    def thu(h, m):
        return datetime(2026, 7, 2, h, m)

    assert domain.is_a_share_trading_hours(thu(9, 29)) is False
    assert domain.is_a_share_trading_hours(thu(9, 30)) is True
    assert domain.is_a_share_trading_hours(thu(11, 30)) is True
    assert domain.is_a_share_trading_hours(thu(12, 0)) is False
    assert domain.is_a_share_trading_hours(thu(13, 0)) is True
    assert domain.is_a_share_trading_hours(thu(15, 0)) is True
    assert domain.is_a_share_trading_hours(thu(15, 1)) is False
    assert domain.is_a_share_trading_hours(datetime(2026, 7, 4, 10, 0)) is False


@pytest.mark.parametrize('keywords,framework,confident', [
    (('保险', '券商'), 'A通用', False),
    (('银行',), 'B银行', True),
    (('煤炭', '煤炭开采', '石油', '天然气', '有色金属', '钢铁', '采矿', '铝', '铅锌', '黄金', '小金属', '普钢', '特种钢', '铜'), 'C资源', True),
    (('水电', '水力发电', '电网', '水务', '燃气', '高速', '公用事业'), 'D公用', True),
    (('白酒', '消费', '食品', '零售', '饮料'), 'E消费', True),
    (('互联网', '互联网平台', '软件', '科技', '游戏', '通信', '半导体'), 'F科技', True),
    (('化工原料', '农药化肥', '化纤', '染料涂料', '塑料', '橡胶', '水泥', '玻璃', '陶瓷', '其他建材', '矿物制品',
      '造纸', '焦炭加工', '钢加工', '农业综合', '饲料', '渔业', '化学制药'), 'C资源', True),
    (('供气供热', '路桥', '港口', '铁路', '机场'), 'D公用', True),
    (('乳制品', '啤酒', '红黄酒', '中成药', '家用电器'), 'E消费', True),
    (('元器件', 'IT设备', '电器仪表', '电气设备', '航空', '生物制药', '医疗保健', '专用机械', '机械基件', '机床制造',
      '汽车配件'), 'F科技', True),
    (('化工机械', '日用化工', '医药商业', '水运', '空运', '公路', '火力发电', '新型电力', '电器连锁',
      '种植业', '汽车整车', '工程机械', '船舶'), 'A通用', True),
])
def test_infer_framework_exhaustive_keyword_coverage(keywords, framework, confident):
    for keyword in keywords:
        assert domain.infer_framework(keyword) == (framework, confident), keyword


@pytest.mark.parametrize('framework,industry,expected', [
    ('C资源', '化工原料', 'A通用'), ('C', '水泥', 'A通用'), ('C资源', '化学制药', 'A通用'), ('F科技', '电气设备', 'A通用'),
    ('C资源', '铜', 'C资源'), ('F科技', '软件服务', 'F科技'), ('E消费', '乳制品', 'E消费'),
    ('D公用', '路桥', 'D公用'), ('F科技', None, 'F科技'), (None, '化工原料', None),
])
def test_valuation_framework_keeps_stop_only_industries_on_a(framework, industry, expected):
    assert framework_catalog.valuation_framework(framework, industry) == expected


# --- Monitor engine: cycle risk basis, P3 gate, L3, stop widths ---


@pytest.mark.parametrize(('price', 'first'), [('10.010', '8.508'), ('10.030', '8.526')])
def test_opening_price_half_even_ignores_trade_fees(price, first):
    event = step('open', 'buy', 0, shares=100, price=price, fees='5')
    basis = engine.cycle_risk_basis(facts(policy=baseline(), events=[event]))
    assert basis.reference_cost == D(price)
    assert basis.stop_loss_15 == D(first)
    assert basis.main_entry_basis == D(price) * 100 + 5


def test_seeded_stop_lines_survive_sale_and_cash_without_ex_dividend_binding():
    sale = step('sale', 'sell', 100, shares=20, price='11')
    cash = step('cash', 'dividend', 80, cash='10')
    basis = engine.cycle_risk_basis(facts(80, policy=seeded(), events=[sale, cash]))
    assert (basis.reference_cost, basis.stop_loss_15, basis.stop_loss_20) == (D(10), D('8.456'), D('7.901'))
    assert basis.initial_shares == 60


@pytest.mark.parametrize(('previous', 'expected_basis', 'expected_additions'),
                         [('60', '1000', '300'), ('60.01', '1340', '0')])
def test_seed_add_threshold_is_strict_and_cash_and_split_apply_once(previous, expected_basis, expected_additions):
    add = step('add', 'buy', 100, shares=20, price=12, cost=11)
    split = step('split', 'adjustment', 120, shares=60)
    policy = seeded(seed_additions_since_main=previous)
    basis = engine.cycle_risk_basis(facts(180, policy=policy, events=[add, split], distributions={'split': '.13'}))
    raw = ((D(1000) + 240) / 120 - D('.13')) / D('1.5')
    assert basis.reference_cost == raw
    assert basis.stop_loss_15 == (raw * D('.85')).quantize(D('.001'))
    assert basis.stop_loss_20 == (raw * D('.8')).quantize(D('.001'))
    assert (basis.initial_shares, basis.main_entry_basis, basis.additions_since_main) == (
        90, D(expected_basis), D(expected_additions))


def test_distributions_require_a_matching_record():
    with pytest.raises(ValidationError):
        facts(policy=seeded(), distributions={'unbound': '0.5'})


@pytest.mark.parametrize('seeded_opening', [False, True])
def test_benchmark_reference_uses_opening_price_or_verified_seed_and_tracks_distributions(seeded_opening):
    def event(kind, **fields):
        return Event(kind=kind, code=domain.BENCHMARK, occurred_at=NOW, **fields)

    seeds = [PositionSeed(cycle_id='etf', code=domain.BENCHMARK, shares=10000, cost_price='1.1065',
                          buy_date=NOW.date())] if seeded_opening else []
    trades = [] if seeds else [('open', event('buy', shares=10000, price='1.106', fees=5))]

    def project(distributions=None):
        economic = replay(seeds, trades, {})
        steps = [engine.CycleEvent(business_id=key, event=trade, before_shares=row['before_shares'],
                                   before_cost=row['before_cost'])
                 for (key, trade), row in zip(trades, economic['events'], strict=True)]
        cycle, = economic['cycles']
        policy = baseline(seed_reference_cost='1.106') if seeds else None
        sleeve = engine.CycleFacts(cycle=cycle, events=steps, position_distributions=distributions or {},
                                   analysis=CycleAnalysisState(policy_baseline=policy))
        return engine.cycle_risk_basis(sleeve)

    assert project().reference_cost == D('1.106')
    trades.append(('add', event('buy', shares=6000, price='1.207', fees=5)))
    weighted = (10000 * D('1.106') + 6000 * D('1.207')) / 16000
    assert project().reference_cost == weighted
    trades.extend([('cash', event('dividend', cash=32)), ('split', event('adjustment', shares=4000))])
    result = project({'cash': '.002', 'split': '.001'})
    assert result.reference_cost == (weighted - D('.003')) / D('1.25')
    assert (result.stop_loss_15, result.stop_loss_20) == (0, 0)


def test_benchmark_is_never_seeded_from_fee_inclusive_cost():
    add = step('add', 'buy', 10000, code=domain.BENCHMARK, shares=6000, price='1.207', fees=5, cost='1.1065')
    assert engine.cycle_risk_basis(facts(16000, code=domain.BENCHMARK, events=[add])).reference_cost is None
    policy = baseline(seed_reference_cost='1.106')
    assert engine.cycle_risk_basis(facts(10000, code=domain.BENCHMARK, policy=policy)).reference_cost == D('1.106')


def test_missing_baseline_and_benchmark_keep_ledger_value_in_denominator():
    sleeve = facts(300, code=domain.BENCHMARK)
    lines = engine.cycle_risk_basis(sleeve)
    assert (lines.reference_cost, lines.stop_loss_15, lines.stop_loss_20) == (None, 0, 0)
    snap = monitor([sleeve, facts()], {CODE: quote(), domain.BENCHMARK: quote('2')})
    assert snap.account.portfolio_value == 10600
    assert snap.account.stock_market_value == 1000
    assert [row.code for row in snap.holdings] == [CODE]
    assert (snap.data_status, snap.review_status, snap.action_status) == ('partial', 'review_required', 'review_candidate')
    assert (CODE, 'framework') in {(gap.code, gap.field) for gap in snap.data_gaps}
    assert all(g.code != domain.BENCHMARK for g in snap.data_gaps)
    assert snap.account.total_stop_risk is None


@pytest.mark.parametrize('policy', [baseline(), seeded(seed_stop_loss=None),
                                    seeded(seed_initial_shares=None, seed_main_entry_basis=None)])
def test_incomplete_carried_baseline_leaves_other_holdings_monitored(policy):
    add = step('add', 'buy', 100, shares=20, price=12, cost=11)
    holding = facts(120, policy=policy, events=[add])
    healthy = facts(code='600900', policy=seeded())
    snap = monitor([holding, healthy], {CODE: quote(), healthy.cycle.code: quote()})
    assert {g.field for g in snap.data_gaps if g.code == CODE} >= {'stop_loss_15', 'stop_loss_20', 'stop_risk'}
    rows = {row.code: row for row in snap.holdings}
    assert rows[CODE].stop_risk is None
    assert rows[healthy.cycle.code].stop_risk == D('209.9')
    assert snap.account.known_stop_risk_lower_bound == D('209.9')


def test_unrounded_reference_preserves_v0_risk_attribution():
    holding = facts(800, policy=seeded(seed_reference_cost='25.2014', seed_stop_loss=('21.421', '20.665')))
    snap = monitor([holding], {CODE: quote('29.41')})
    row, = snap.holdings
    assert row.reference_cost == D('25.2014')
    assert (row.stop_risk, row.stop_risk_unrealized_gain) == (D('6996'), D('3366.88'))
    breach = next(e for e in snap.escalations if e.code == CODE and e.reason_code == 'risk_budget_exceeded')
    assert breach.principal == D('3629.12')


def reviewed():
    thesis = Thesis(id=8, version=1, l1='产品竞争力', l2='订单兑现', rewrite_reason='首版',
                    created_at=NOW, status='active')
    l3 = L3Condition(id=11, condition_text='订单连续下滑', created_at=NOW, updated_at=NOW, thesis_version_id=8,
                     status='not_triggered', as_of=NOW.date(), next_review_date=date(2027, 3, 1),
                     evidence='已核对公告', condition_scope='core_driver', action_level='reduce',
                     materiality_basis='主营订单', temporary_exit_rule='复核持仓')
    return CycleAnalysisState(policy_baseline=seeded(seed_stop_loss=('8.5', '8')), theses=[thesis],
                              active_thesis_version=1, l3_conditions=[l3])


def test_complete_prior_close_and_unconfirmed_scope():
    holding = facts(analysis=reviewed())
    same_day = monitor([holding], {CODE: quote()})
    assert same_day.stop_reason == 'clean_fast_gate'
    assert same_day.account.total_stop_risk == D(200)
    assert models.MonitorSnapshot.model_validate_json(same_day.model_dump_json()) == same_day
    yesterday = NOW.replace(day=9, hour=15)
    prior = monitor([holding], {CODE: quote(stamp=yesterday)}, quote_day=yesterday.date())
    assert prior.holdings[0].quote.status == 'prior_close'
    assert prior.review_status == 'review_required'
    unknown = monitor([holding], {CODE: quote()}, account_scope=None)
    assert unknown.account.stock_market_value == 1000
    assert unknown.account.stock_weight_pct is None
    assert unknown.account.total_stop_risk_pct is None


def test_stop_alert_once_per_level_per_day_and_holdings_check():
    f = facts(policy=seeded())

    def evaluate(price, state, *, now=NOW):
        return engine.evaluate_stop_alert([f], {CODE: quote(price, stamp=now)}, now=now, previous_state=state)

    initial = evaluate('8.5', models.StopState())
    assert [(a.code, a.level) for a in initial.alerts] == [(CODE, 'near')]
    first = evaluate('8.4', initial.state)
    second = evaluate('7.9', first.state)
    assert [a.level for a in first.alerts + second.alerts] == ['stop1', 'stop2']
    assert evaluate('8.4', second.state).status == 'no_alerts'
    assert evaluate('8.4', second.state, now=NOW + timedelta(days=1)).alerts
    assert evaluate('8.4', second.state, now=NOW.replace(hour=16)).status == 'outside_session'
    result = engine.evaluate_stop_alert([f], {CODE: quote(stamp=NOW - timedelta(minutes=16))},
                                        now=NOW, previous_state=models.StopState())
    assert result.status == 'unavailable'
    holdings = engine.evaluate_holdings_check([f], {CODE: quote('7.9')}, now=NOW)
    duplicate = facts(policy=seeded(seed_stop_loss=('9.5', '9')))
    same_code = engine.evaluate_stop_alert([f, duplicate], {CODE: quote('8.5')}, now=NOW, previous_state=models.StopState())
    assert [(a.code, a.level) for a in same_code.alerts] == [(CODE, 'stop2')]
    assert holdings.checks[0]['is_alert'] and holdings.checks[0]['p3']['status'] == 'incomplete'
    assert '暂不可执行' in holdings.text


def test_due_review_uses_original_stop_for_advice():
    alert = CycleAlert(id=7, code=CODE, level='red', category='holding_deterioration',
                       reason_code='price_stop2_liquidity_defer', reason='待复核',
                       opened_at=NOW, updated_at=NOW,
                       evidence='{"original_stop_loss_20":7.50,"defer_started_at":"2026-12-09T09:30:00+08:00"}')
    holding = facts(analysis=CycleAnalysisState(policy_baseline=seeded(), alerts=[alert]))
    trade = quote('7.80').model_copy(update=dict(suspended=False, limit_down_locked=False, trading_status='trading'))
    result = engine.evaluate_holdings_check([holding], {CODE: trade}, now=NOW)
    gate = result.checks[0]['p3']
    assert gate['status'] == 'clear' and gate['action_eligible'] is False
    assert '建议立即止损' not in result.text and '暂不执行' in result.text
    snap = monitor([holding], {CODE: trade})
    assert snap.holdings[0].p3_gate == gate
    assert any(g.field == 'p3_liquidity_gate' and g.reason == 'stop_loss_20_recovered' for g in snap.data_gaps)

    alert.evidence = alert.evidence.replace('7.50', '9.00')
    trade.price = D('8.80')
    result = engine.evaluate_holdings_check([holding], {CODE: trade}, now=NOW)
    assert result.checks[0]['p3']['action_eligible'] and result.checks[0]['is_alert']
    assert '原止损线' in result.text and '建议立即止损' in result.text
    snap = monitor([holding], {CODE: trade})
    assert snap.holdings[0].p3_gate == {'status': 'not_applicable', 'reason_code': 'stop_loss_20_not_triggered'}
    assert not any(e.reason_code == 'price_stop_2' for e in snap.escalations)

    trade.quote_time = None
    result = engine.evaluate_holdings_check([holding], {CODE: trade}, now=NOW)
    assert not result.checks[0]['p3']['action_eligible'] and '建议立即止损' not in result.text


def test_fresh_second_stop_gate_matches_across_entries_except_market_breadth():
    holding = facts(policy=seeded())
    trade = quote('7.901').model_copy(update=dict(suspended=False, limit_down_locked=False, trading_status='trading'))
    gate = monitor([holding], {CODE: trade}).holdings[0].p3_gate
    assert gate == engine.evaluate_holdings_check([holding], {CODE: trade}, now=NOW).checks[0]['p3']
    assert gate == dict(status='incomplete', action_eligible=False, reason_code='market_snapshot_incomplete')
    cleared = engine.evaluate_holdings_check([holding], {CODE: trade}, now=NOW, market_snapshot=BREADTH).checks[0]['p3']
    assert cleared['action_eligible'] and cleared['reason_code'] == 'stop_loss_20_clear'


@pytest.mark.parametrize(('evidence', 'review_due'), [
    (None, '2026-12-11T09:30:00+08:00'), ('{}', None), ('{"original_stop_loss_20":7.50}', None),
    ('{"defer_started_at":"sensitive-value","original_stop_loss_20":7.50}', '2026-12-11T09:30:00+08:00'),
    ('{"defer_started_at":"sensitive-value","defer_started_at":0}', None),
    ('{"defer_started_at":"2026-12-09"}', None),
])
@pytest.mark.parametrize('price', ['10', '7.8'])
def test_outstanding_defer_without_a_verifiable_start_never_clears_or_restarts(evidence, review_due, price):
    alert = CycleAlert(id=7, code=CODE, level='red', category='holding_deterioration',
                       reason_code='price_stop2_liquidity_defer', reason='待复核', opened_at=NOW, updated_at=NOW,
                       evidence=evidence, review_due=review_due)
    holding = facts(analysis=CycleAnalysisState(policy_baseline=seeded(), alerts=[alert]))
    trade = quote(price).model_copy(update=dict(suspended=False, limit_down_locked=False, trading_status='trading'))
    unverified = dict(status='incomplete', action_eligible=False, reason_code='defer_start_invalid')
    for breadth in (None, BREADTH, BREADTH | dict(limit_down_count=501)):
        result = engine.evaluate_holdings_check([holding], {CODE: trade}, now=NOW, market_snapshot=breadth)
        check, = result.checks
        assert check['p3'] == unverified and check['is_alert']
        assert '建议立即止损' not in result.text and '请核实延迟预警的起始时间' in result.text
        assert 'sensitive-value' not in result.text
    snap = monitor([holding], {CODE: trade})
    gaps = [g for g in snap.data_gaps if g.field == 'p3_liquidity_gate']
    if price == '7.8':
        assert snap.holdings[0].p3_gate == unverified
        assert [g.reason for g in gaps] == ['defer_start_invalid'] and '需核实' in gaps[0].render_zh()
    else:
        assert snap.holdings[0].p3_gate == dict(status='not_applicable', reason_code='stop_loss_20_not_triggered')
        assert not gaps


def test_defer_evidence_preserves_exact_prices_and_logs_malformed_json(caplog):
    evidence = '{"original_price":7.8999999999999999999,"defer_started_at":"2026-12-10T09:30:00+08:00"}'
    alert = CycleAlert(id=7, code=CODE, level='red', category='holding_deterioration',
                       reason_code='price_stop2_liquidity_defer', reason='待复核',
                       opened_at=NOW, updated_at=NOW, evidence=evidence)
    holding = facts(analysis=CycleAnalysisState(policy_baseline=seeded(), alerts=[alert]))
    gate = monitor([holding], {CODE: quote('7.9')}).holdings[0].p3_gate
    assert gate['status'] == 'deferred' and gate['original_price'] == D('7.8999999999999999999')

    alert.evidence = '{"defer_started_at":"sensitive-value","defer_started_at":0}'
    snap = monitor([holding], {CODE: quote('7.9')})
    assert snap.holdings[0].p3_gate['status'] == 'incomplete'
    assert any(g.field == 'p3_liquidity_gate' for g in snap.data_gaps)
    assert f'持仓 {CODE} 预警 7' in caplog.text and 'sensitive-value' not in caplog.text


def test_huadong_dividend_entitlement_and_watermark():
    events = [step('june', 'buy', 0, shares=600, price='30.1367', day='2026-06-10'),
              step('aug', 'buy', 600, shares=200, price='27.81', fees='4.84')]
    watermark = date(2026, 6, 10)
    f = facts(800, policy=baseline(dividend_checked_through=watermark), events=events)
    row = dict(div_proc='实施', record_date='2026-09-17', ex_date='2026-09-18', pay_date='2026-09-18',
               cash_div_tax=D('.35'), stk_div=0)

    def check(rows, *, cycle=f, status='ok'):
        history = engine.DividendHistory(rows=rows, status=status, source='fixture', fetched_at=NOW)
        saved = engine.DividendHistory.model_validate_json(history.model_dump_json())
        return engine.check_unrecorded_dividends([cycle], {CODE: saved}, today=NOW.date())

    result = check([row, row | {'record_date': watermark.isoformat()}])
    assert [r.item.cash for r in result.findings] == [D('280')]
    assert not result.checked_through
    recorded = facts(800, policy=f.analysis.policy_baseline,
                     events=[*events, step('pay', 'dividend', 800, day='2026-09-18', cash=280)])
    clear = check([row], cycle=recorded)
    assert not clear.findings and clear.checked_through == {f.cycle.cycle_id: NOW.date()}
    partly = check([row | {'stk_div': D('.1')}], cycle=recorded)
    assert partly.findings[0].item.partially_recorded
    assert not partly.checked_through
    failure = check(None, status='failed')
    assert failure.failures and not failure.checked_through
    result = models.DividendCheckResult.model_validate_json(result.model_dump_json())
    brief = engine.evaluate_daily_brief(monitor([f], {CODE: quote('29.50')}), result, today=NOW.date())
    assert brief.status == 'ready' and '应收280.00元' in brief.text


def test_verified_l3_trade_and_watch_signals_drive_review_and_brief():
    state = reviewed()
    buy_case = state.l3_conditions[0].model_copy(update={'status': 'triggered'})
    watch = buy_case.model_copy(update={'id': 12, 'status': 'watch', 'next_review_date': None})
    holding = facts(analysis=state.model_copy(update={'l3_conditions': [buy_case, watch]}))
    snap = monitor([holding], {CODE: quote()})
    assert snap.data_status == 'complete'
    assert snap.action_status == 'trade_candidate' and snap.requires_user_confirmation
    assert [(e.reason_code, e.candidate) for e in snap.escalations] == [
        ('l3_candidate', 'trade'), ('l3_watch', 'review')]
    report = engine.evaluate_daily_brief(snap, models.DividendCheckResult(checked=1), today=NOW.date())
    assert '#11 减仓' in report.text and '未设复核日' in report.text
    unverified = buy_case.model_copy(update={'condition_scope': 'non_core'})
    blocked = monitor([facts(analysis=state.model_copy(update={'l3_conditions': [unverified]}))], {CODE: quote()})
    assert blocked.action_status == 'review_candidate'
    assert any(g.action_code == 'repair_l3_contract' for g in blocked.data_gaps)


def test_quotes_provenance_failure_and_budget_equality():
    holding = facts(analysis=reviewed())
    at_limit = monitor([holding], {CODE: quote()})
    assert at_limit.account.total_stop_risk_pct == 2 and at_limit.account.risk_budget_status == 'within_budget'
    above = monitor([holding], {CODE: quote('10.01')})
    assert above.account.risk_budget_status == 'over_budget'
    assert any(e.reason_code == 'risk_budget_exceeded' and e.code == CODE for e in above.escalations)
    conflict = quote().model_copy(update={'conflicted': True})
    snap = monitor([holding], {CODE: conflict})
    assert snap.review_status == 'blocked' and snap.data_status == 'conflicted'
    assert snap.account.portfolio_value is None and snap.holdings[0].quote.price is None


@pytest.mark.parametrize('changed', [dict(seed_stop_loss=(D('8.5'), D('7'))), dict(seed_reference_cost=D(11))])
def test_read_snapshot_rejects_internally_consistent_substituted_basis(changed):
    holding = facts(policy=seeded(seed_stop_loss=(D('8.5'), D('8'))))
    quotes = {CODE: quote('7.90')}
    capture = engine.Capture(risk_policy=POLICY, account_scope='paper', ledger_cash=9000, cycles=[holding],
                             now=NOW, quote_day=NOW.date(), quotes=quotes)
    good = monitor([holding], quotes)
    assert engine.read_snapshot(good.model_dump(mode='json'), capture) == good
    altered = facts(policy=seeded(**(dict(seed_stop_loss=(D('8.5'), D('8'))) | changed)))
    forged = monitor([altered], quotes)
    with pytest.raises(ValueError, match='冻结周期'):
        engine.read_snapshot(forged.model_dump(mode='json'), capture)


def test_frozen_capture_accepts_retired_fields_only():
    holding = facts(analysis=reviewed())
    industry = engine.MarketDataResult({CODE: '银行'}, 'ok', 'tushare.stock_basic', NOW.isoformat(), freshness_days=0)
    wire = engine.Capture(risk_policy=POLICY, account_scope='paper', ledger_cash=9000, cycles=[holding], now=NOW,
                          quote_day=NOW.date(), industry_result=industry).model_dump(mode='json')
    legacy = wire | {'industry_result': wire['industry_result'] | dict(
        fallback_source=None, fallback_reason=None, adjusted='none', volume_unit='unknown',
        request_fingerprint='f' * 64, row_count=1)}
    assert engine.Capture.model_validate(legacy).industry_result == industry
    with pytest.raises(ValidationError):
        engine.Capture.model_validate(wire | {'industry_result': wire['industry_result'] | {'unexpected': 1}})
    # Production receipts up to 2026-12-18 carry this key on every cycle, always null.
    seeded = [wire['cycles'][0] | {'seed_reference_cost': None}]
    assert engine.Capture.model_validate(wire | {'cycles': seeded}).cycles == [holding]
    with pytest.raises(ValidationError, match='seed_reference_cost'):
        engine.Capture.model_validate(wire | {'cycles': [seeded[0] | {'seed_reference_cost': '1.1'}]})


@pytest.mark.parametrize(('tier', 'price', 'stop', 'expected'), [
    ('第一档', '24.02', '24.824', '跌破第一档止损（低于止损线 3.2%）'),
    ('第二档', '7.5', '7.5', '触及第二档止损'),
    ('第二档', '7.4', '7.5', '跌破第二档止损（低于止损线 1.3%）'),
    ('第二档', '7.4999', '7.5', '跌破第二档止损（略低于止损线）'),
])
def test_stop_phrase_is_one_wording_for_every_channel(tier, price, stop, expected):
    assert domain.stop_phrase(tier, D(price), D(stop)) == expected


@pytest.mark.parametrize(('framework', 'stop1', 'stop2', 'below1', 'pct1', 'below2', 'pct2'), [
    ('A通用', '8.500', '8.000', '8.20', '3.5%', '7.80', '2.5%'),
    ('E消费', '8.500', '8.000', '8.20', '3.5%', '7.80', '2.5%'),
    ('B银行', '8.800', '8.200', '8.50', '3.4%', '8.00', '2.4%'),
    ('D公用', '8.800', '8.200', '8.50', '3.4%', '8.00', '2.4%'),
    ('C资源', '8.200', '7.500', '8.00', '2.4%', '7.40', '1.3%'),
    ('F科技', '8.000', '7.200', '7.80', '2.5%', '7.00', '2.8%'),
])
def test_framework_stop_width_touch_and_breach_boundaries(framework, stop1, stop2, below1, pct1, below2, pct2):
    policy = CyclePolicyBaseline(policy_identity='policy:fixture', framework=framework, framework_confident=True,
                                 stop_loss_pct=domain.get_stop_loss_pct(framework), main_entry_ratio=D('.3'))
    holding = facts(policy=policy, events=[step('open', 'buy', 0, shares=100, price='10')])
    basis = engine.cycle_risk_basis(holding)
    assert (basis.stop_loss_15, basis.stop_loss_20) == (D(stop1), D(stop2))

    above = str(D(stop1) + D('0.01'))
    above_snap = monitor([holding], {CODE: quote(above)})
    assert not any(e.reason_code in ('price_stop_1', 'price_stop_2') for e in above_snap.escalations)
    assert above_snap.holdings[0].p3_gate == dict(status='not_applicable', reason_code='stop_loss_20_not_triggered')
    above_holdings = engine.evaluate_holdings_check([holding], {CODE: quote(above)}, now=NOW)
    assert not above_holdings.checks[0]['is_alert']
    assert f'第一档止损 {stop1}，第二档 {stop2}' in above_holdings.text
    assert '15%' not in above_holdings.text and '20%' not in above_holdings.text

    for price, phrase in [
        (stop1, '触及第一档止损'),
        (str(D(stop1) - D('0.0001')), '跌破第一档止损（略低于止损线）'),
        (below1, f'跌破第一档止损（低于止损线 {pct1}）'),
    ]:
        snap = monitor([holding], {CODE: quote(price)})
        stops = [(e.reason_code, e.candidate, e.render_zh()) for e in snap.escalations if e.reason_code.startswith('price_stop_')]
        assert stops == [('price_stop_1', 'review', f'现价{phrase}')]
        assert snap.holdings[0].p3_gate == dict(status='not_applicable', reason_code='stop_loss_20_not_triggered')
        holdings = engine.evaluate_holdings_check([holding], {CODE: quote(price)}, now=NOW, market_snapshot=BREADTH)
        assert holdings.checks[0]['is_alert'] and holdings.checks[0]['p3']['status'] == 'not_applicable'
        assert f'{phrase}，止损线{stop1}' in holdings.text
        alert = engine.evaluate_stop_alert([holding], {CODE: quote(price)}, now=NOW, previous_state=models.StopState())
        assert [(a.code, a.level) for a in alert.alerts] == [(CODE, 'stop1')]
        assert f'{phrase}，止损线{stop1}' in alert.text

    for price, phrase in [
        (stop2, '触及第二档止损'),
        (str(D(stop2) - D('0.0001')), '跌破第二档止损（略低于止损线）'),
        (below2, f'跌破第二档止损（低于止损线 {pct2}）'),
    ]:
        trade = quote(price).model_copy(update=dict(suspended=False, limit_down_locked=False, trading_status='trading'))
        snap = monitor([holding], {CODE: trade})
        stops = [(e.reason_code, e.candidate, e.render_zh()) for e in snap.escalations if e.reason_code.startswith('price_stop_')]
        assert stops == [('price_stop_2', 'trade', f'现价{phrase}')]
        assert snap.holdings[0].p3_gate == dict(status='incomplete', action_eligible=False,
                                                reason_code='market_snapshot_incomplete')
        holdings = engine.evaluate_holdings_check([holding], {CODE: trade}, now=NOW, market_snapshot=BREADTH)
        assert holdings.checks[0]['is_alert'] and holdings.checks[0]['p3']['action_eligible'] is True
        assert holdings.checks[0]['p3']['reason_code'] == 'stop_loss_20_clear'
        assert f'{phrase}，止损线{stop2}' in holdings.text
        alert = engine.evaluate_stop_alert([holding], {CODE: trade}, now=NOW, previous_state=models.StopState())
        assert [(a.code, a.level) for a in alert.alerts] == [(CODE, 'stop2')]
        assert f'{phrase}，止损线{stop2}' in alert.text


# --- Monitor snapshot behavior (quotes, weekend prior close, tier, industry cache) ---


def _friday_quote(price, quote_time='15:00:03'):
    return domain.PriceQuote(price=price, quote_date=FRIDAY, quote_time=quote_time, source='sina', previous_close=100,
                             industry_change_pct=0, industry_source='sina.industry_mean', industry_as_of=f'{FRIDAY}T{quote_time}+08:00')


def _session_snapshot(price_quote, *, now=SUNDAY, quote_day=FRIDAY, l3_status='not_triggered', l3_action='review'):
    position = stock(shares=500)
    condition, = position.analysis.l3_conditions
    condition.status, condition.action_level = l3_status, l3_action
    return snapshot([position], now=now, quote_day=date.fromisoformat(quote_day), quotes={'600036': price_quote},
                    ledger_cash=950000).model_dump()


def test_five_holding_risk_and_due_reviews():
    data = json.loads((Path(__file__).parent / 'fixtures/monitor/five-holding-snapshot.json').read_text())
    positions = []
    for row in data['holdings']:
        alert = dict(level='yellow', category='unverified', reason_code='technical_review', reason='fixture',
                     opened_at='2026-10-27', updated_at='2026-10-28', review_due='2026-11-01')
        positions.append(stock(row['code'], row['shares'], price=35, alerts=[alert] if row.get('review_due') else []))
    cash = Decimal(str(data['portfolio_value'])) - sum(35 * p.cycle.shares for p in positions)
    result = snapshot(positions, ledger_cash=cash)
    assert result.data_status == 'complete' and result.review_status == 'review_required'
    assert result.action_status == 'review_candidate' and not result.requires_user_confirmation
    assert result.manifest['active_holdings'] == 5 and result.manifest['writes'] is False
    assert {(s.code, s.reason_code) for s in result.escalations} == {
        ('603606', 'alert_review_due'), ('002050', 'alert_review_due'), (None, 'risk_budget_exceeded'),
        *((p.cycle.code, 'risk_budget_exceeded') for p in positions),
    }


@pytest.mark.parametrize(('framework', 'price', 'reached'), [
    ('A通用', '124.99', False), ('A通用', 125, True), ('E消费', '124.99', False), ('E消费', 125, True),
    ('F科技', '124.99', False), ('F科技', 125, True), ('B银行', 125, False), ('D公用', 125, False),
])
def test_tier_review_price_entrance(framework, price, reached):
    position = stock(framework=framework)
    q = domain.PriceQuote(price=price, previous_close=price, quote_date='2026-11-02', quote_time='15:00:00',
                          source='fixture', industry_change_pct=0)
    result = snapshot([position], quotes={'600036': q}, ledger_cash=300000)
    assert [s.reason_code for s in result.escalations] == (['tier_review_due'] if reached else [])
    assert result.action_status == ('review_candidate' if reached else 'no_action')
    assert result.requires_user_confirmation is False


@pytest.mark.parametrize('case', ['failed_cache', 'cap', 'holdings_cap', 'missing_close', 'stale_member', 'invalid_time'])
def test_monitor_industry_unavailable_stays_within_bounded_requests(case, monkeypatch):
    failed_cache = case == 'failed_cache'

    class FakeProvider:
        def __init__(self, cache_path):
            self.cache_path = cache_path

        def read_cached_industry_map(self):
            return SimpleNamespace(status='failed' if failed_cache else 'ok',
                                   value=None if failed_cache else {'600036': 'bank', '600000': 'bank'})

    monkeypatch.setattr(tushare_fundamentals, 'TushareFundamentalsProvider', FakeProvider)
    if case in {'cap', 'holdings_cap'}:
        monkeypatch.setattr(market, '_MONITOR_SYMBOL_LIMIT', 1)
    calls = []

    def fetch(codes):
        calls.append(codes)
        return {
            code: market.PriceQuote(
                100.0,
                '2000-01-01' if case == 'stale_member' and code == '600000' else datetime.now(market.SHANGHAI).date().isoformat(),
                'invalid' if case == 'invalid_time' and code == '600000' else '10:00:00',
                source='sina', suspended=False,
                previous_close=None if case == 'missing_close' and code == '600000' else 100.0,
            )
            for code in codes
        }

    monkeypatch.setattr(market, 'fetch_current_price_quotes', fetch)
    codes = ['600036', '600000'] if case == 'holdings_cap' else ['600036']
    quotes, industry_result = market.fetch_monitor_price_quotes(codes, INDUSTRY_CACHE)
    if case == 'holdings_cap':
        assert calls == [] and quotes == dict.fromkeys(codes) and industry_result is None
    else:
        expanded = case in {'missing_close', 'stale_member', 'invalid_time'}
        assert calls == [['600000', '600036'] if expanded else ['600036']]
        q = quotes['600036']
        assert q is not None and q.industry_change_pct is None and q.industry_source is None and q.industry_as_of is None
        assert industry_result is not None


def test_failed_cached_industry_states_never_network_or_write(tmp_path, monkeypatch):
    before = set(tmp_path.iterdir())

    class FakeProvider:
        def __init__(self, cache_path):
            self.cache_path = cache_path

        def read_cached_industry_map(self):
            return SimpleNamespace(status='failed', value=None, error_code='CACHE_MISSING')

        def fetch_industry_map(self):
            pytest.fail('cache-only consumer must not use network API')

    monkeypatch.setattr(tushare_fundamentals, 'TushareFundamentalsProvider', FakeProvider)
    monkeypatch.setattr(market, 'fetch_current_price_quotes', dict.fromkeys)
    _, result = market.fetch_monitor_price_quotes(['600036'], INDUSTRY_CACHE)
    assert result.status == 'failed' and result.error_code == 'CACHE_MISSING'
    assert set(tmp_path.iterdir()) == before


def test_weekend_prior_close_restores_risk_view_without_clean_gate():
    payload = _session_snapshot(_friday_quote(100))
    assert payload['data_status'] == 'complete' and payload['valuation_status'] == 'exact'
    assert payload['holdings'][0]['quote']['status'] == 'prior_close'
    assert payload['quote_coverage']['complete'] is True
    assert payload['review_status'] == 'review_required' and payload['action_status'] == 'review_candidate'
    assert payload['stop_reason'] is None and payload['manifest']['stop_reason'] is None
    account = payload['account']
    assert account['denominator_status'] == 'explicit' and account['denominator_requires_review'] is False
    assert account['total_stop_risk'] == pytest.approx(500 * 20)
    snap = models.MonitorSnapshot.model_validate(payload)
    sizing = position_size.size(snap, '600900', 50.0, 'A')
    assert sizing['max_shares'] > 0 and sizing['portfolio_value'] == 1_000_000
    scenario = portfolio_scenario.compare(snap, {'600036': 100}, fees=5.0)
    assert scenario['after']['total_stop_risk'] == pytest.approx(400 * 20)


@pytest.mark.parametrize(('now', 'price', 'l3_status', 'expected_reason', 'action'), [
    (SUNDAY, 100, 'triggered', 'l3_candidate', 'review_candidate'),
    (SUNDAY, 79, 'not_triggered', 'price_stop_2', 'review_candidate'),
    (datetime.fromisoformat(f'{FRIDAY}T15:30:00+08:00'), 100, 'triggered', 'l3_candidate', 'trade_candidate'),
])
def test_closed_market_never_forms_a_trade_candidate(now, price, l3_status, expected_reason, action):
    payload = _session_snapshot(_friday_quote(price), now=now, l3_status=l3_status, l3_action='exit')
    assert payload['data_status'] == ('partial' if price == 79 else 'complete')
    assert any(item['reason_code'] == expected_reason and item['candidate'] == 'trade' for item in payload['escalations'])
    assert payload['action_status'] == action
    assert payload['requires_user_confirmation'] is (action == 'trade_candidate')
    assert payload['stop_reason'] is None
    assert models.MonitorSnapshot.model_validate(payload).action_status == action
    if now == SUNDAY and l3_status == 'triggered':
        with pytest.raises(ValueError, match='交易候选'):
            models.MonitorSnapshot.model_validate(payload | {'action_status': 'trade_candidate',
                                                             'requires_user_confirmation': True})


@pytest.mark.parametrize('now, quote_day, quote_time, status', [
    (SUNDAY, FRIDAY, '14:30:00', 'unavailable'),
    (datetime.fromisoformat('2026-12-07T10:00:00+08:00'), '2026-12-07', '15:00:03', 'stale'),
])
def test_prior_session_rejects_unfinished_or_superseded_quotes(now, quote_day, quote_time, status):
    payload = _session_snapshot(_friday_quote(100, quote_time), now=now, quote_day=quote_day)
    assert payload['holdings'][0]['quote']['status'] == status
    assert payload['holdings'][0]['quote']['price'] is None
    assert any(item['reason_code'] == 'quote_gap' for item in payload['escalations'])
    assert payload['review_status'] in {'review_required', 'blocked'} and payload['stop_reason'] is None


def test_prior_session_industry_mean_counts_only_closes(monkeypatch):
    class FakeProvider:
        def __init__(self, cache_path):
            pass

        def read_cached_industry_map(self):
            return SimpleNamespace(status='ok', value={'600036': 'fixture', '600000': 'fixture'})

    monkeypatch.setattr(tushare_fundamentals, 'TushareFundamentalsProvider', FakeProvider)
    monkeypatch.setattr(market, 'fetch_current_price_quotes', lambda codes: {
        '600036': market.PriceQuote(100.0, FRIDAY, '15:00:03', 'sina', suspended=False, previous_close=100.0),
        '600000': market.PriceQuote(110.0, FRIDAY, '14:30:00', 'sina', suspended=False, previous_close=100.0),
    })
    quotes, _ = market.fetch_monitor_price_quotes(['600036'], INDUSTRY_CACHE, quote_day=FRIDAY)
    assert quotes['600036'].industry_change_pct is None


# --- Industry concentration ---


def _industry_result(value=INDUSTRIES):
    return SimpleNamespace(status='ok', value=value, error_code=None, freshness_days=1,
                           source='tushare.stock_basic', fetched_at='2026-10-23T12:09:36+08:00')


def _conc_snapshot(positions, *, industry=None, unpriced=(), **options):
    cycles = [stock(code, shares) for code, shares in positions]
    quotes = {code: domain.PriceQuote(price=100, previous_close=100, quote_date='2026-11-02',
                                      quote_time='15:00:00', source='fixture', industry_change_pct=0)
              for code, _ in positions}
    return snapshot(cycles, quotes=quotes | dict.fromkeys(unpriced), valuation_quotes=quotes,
                    ledger_cash=100000 - sum(100 * s for _, s in positions),
                    industry_result=industry or _industry_result(), **options).model_dump()


@pytest.mark.parametrize(('positions', 'expected_warn', 'check_weight_pct', 'check_risk_pct'), [
    ([('601012', 100), ('600900', 100), ('000963', 100)], False, None, None),
    ([('601012', 45), ('300750', 45), ('600900', 110)], True, 45, Decimal('1.8')),
    ([('601012', 44), ('300750', 45), ('600900', 111)], False, None, None),
    ([('601012', 200), ('300750', 100), ('600900', 400)], True, None, 6),
    ([('601012', 100), ('300750', 100), ('600900', 400)], False, None, None),
    ([('601012', 900), ('600900', 100)], False, None, None),
])
def test_industry_concentration_thresholds(positions, expected_warn, check_weight_pct, check_risk_pct):
    payload = _conc_snapshot(positions)
    warnings = payload['account']['concentration']
    brief = engine.format_daily_brief(payload, [], '2026-11-02')
    if not expected_warn:
        assert warnings == [] and '集中' not in brief
        return
    [warning] = warnings
    assert warning['kind'] == 'industry' and warning['industry'] == '电气设备'
    assert sorted(warning['codes']) == ['300750', '601012']
    if check_weight_pct is not None:
        assert warning['stock_value_pct'] == check_weight_pct
    else:
        assert warning['stock_value_pct'] < 45 and warning['stop_risk_limit_pct'] == 4
    assert warning['stop_risk_pct'] == pytest.approx(check_risk_pct)
    assert '行业集中 电气设备' in brief


def test_industry_concentration_missing_or_unpriced_and_unapplied_policy():
    assert _conc_snapshot([('601012', 300), ('300750', 300)], industry=_industry_result({}))['account']['concentration'] == []
    assert _conc_snapshot([('601012', 200), ('300750', 200), ('600900', 100)], unpriced=['300750'])['account']['concentration'] == []

    unpriced_other = _conc_snapshot([('601012', 200), ('300750', 200), ('600900', 600)], unpriced=['600900'])
    [w1] = unpriced_other['account']['concentration']
    assert w1['stock_value_pct'] is None and w1['stop_risk_pct'] == pytest.approx(8)
    brief = engine.format_daily_brief(unpriced_other, [], '2026-11-02')
    assert '行业集中 电气设备' in brief and '占股票市值' not in brief

    marker = 'not_applied_account_scope_required'
    limits = {'policy_id': 'structural', 'source': marker, 'status': marker,
              'max_position_risk_pct': None, 'max_portfolio_risk_pct': None,
              'field_sources': {'max_position_risk_pct': marker, 'max_portfolio_risk_pct': marker}}
    unapplied = _conc_snapshot([('601012', 50), ('300750', 50), ('600900', 100)], risk_policy=limits, account_scope=None)
    [w2] = unapplied['account']['concentration']
    assert w2['stock_value_pct'] == 50 and w2['stop_risk_pct'] is None and w2['stop_risk_limit_pct'] is None


# --- Daily brief formatting ---


def _brief_holding(code, price, quote_date='2026-10-22', l3=None):
    return {
        'code': code, 'name': f'fixture-{code}',
        'quote': {'price': price, 'quote_date': quote_date, 'daily_change_pct': -1.43, 'relative_change_pct': None},
        'stop_loss_15': 24.824, 'stop_loss_20': 23.364, 'stop_risk_pct': None, 'portfolio_weight_pct': None,
        'p3_gate': {'status': 'not_applicable', 'reason_code': 'stop_loss_20_not_triggered'},
        'alerts': [], 'l3': {'contract': 'versioned', 'conditions': l3 or []},
    }


def _brief_snapshot(holdings, escalations=(), review_status='cleared', **account_overrides):
    account = {
        'portfolio_value': None, 'stock_weight_pct': None, 'total_stop_risk_pct': None,
        'known_stop_risk_lower_bound': None, 'risk_policy': {'max_position_risk_pct': 6, 'max_portfolio_risk_pct': 18},
        'portfolio_value_as_of': None, 'denominator_scope_status': 'provided', **account_overrides,
    }
    return {'as_of': '2026-10-22T15:30:05+08:00', 'review_status': review_status, 'valuation_status': 'exact',
            'account': account, 'holdings': holdings, 'escalations': list(escalations), 'data_gaps': []}


def test_daily_brief_non_trading_day_and_calm_day():
    assert engine.format_daily_brief(_brief_snapshot([_brief_holding('000963', 26.21, quote_date='2026-10-21')]), [], '2026-10-22') == ''
    assert engine.format_daily_brief(_brief_snapshot([_brief_holding('000963', None)]), [], '2026-10-22') == ''
    calm = engine.format_daily_brief(_brief_snapshot([_brief_holding('000963', 26.21)]), [], '2026-10-22')
    assert '今日无需处理：程序检查' in calm and '不覆盖未自动计算的基本面条件' in calm
    assert '留意' not in calm and '预警' not in calm.split('均未触发')[1]


def test_brief_lists_stop_distance_triggers_due_l3_and_extras():
    l3 = [
        {'id': 35, 'status': 'watch', 'next_review': '2026-10-29'},
        {'id': 34, 'status': 'not_triggered', 'next_review': '2026-10-28'},
        {'id': 36, 'status': 'not_triggered', 'next_review': '2027-04-30'},
        {'id': 37, 'status': 'watch', 'next_review': '2026-10-30'},
        {'id': 38, 'status': 'pending', 'next_review': '2027-03-31'},
    ]
    holding = _brief_holding('000963', 26.21, l3=l3)
    holding['quote']['daily_change_pct'] = -3.10
    snap = _brief_snapshot([holding], [{'code': '000963', 'reason_code': 'daily_drop', 'detail': 'daily change -3.1%'},
                                       {'code': None, 'reason_code': 'denominator_missing', 'detail': 'x'}])
    brief = engine.format_daily_brief(snap, ['000963 疑似漏记分红'], '2026-10-22')
    assert 'fixture-000963 26.21 -3.10% ｜距止损 5.3%' in brief
    assert ('今日需处理 2 项：\n- fixture-000963：异常跌幅 -3.10%，待查归因；'
            'L3 1 条观察中，冻结新增风险，2026-10-29 复核（#35）；'
            'L3 1 条未触发，2026-10-28 例行复核（#34）\n- 000963 疑似漏记分红\n') in brief
    assert all(f'#{i}' not in brief for i in (36, 37, 38))
    assert 'denominator' not in brief and 'daily change' not in brief


def test_stop_breach_merges_signals_into_one_action_line_and_sorts_holdings():
    breached = _brief_holding('000963', 24.35)
    breached['quote']['daily_change_pct'] = -3.41
    snap = _brief_snapshot(
        [_brief_holding('600900', 26.21), breached],
        [{'code': '000963', 'reason_code': 'price_stop_1', 'detail': 'current price reached'},
         {'code': '000963', 'reason_code': 'daily_drop', 'detail': 'daily change -3.41%'}],
    )
    brief = engine.format_daily_brief(snap, [], '2026-10-22')
    assert ('今日需处理 1 项：\n- fixture-000963：跌破第一档止损（低于止损线 1.9%），'
            '距第二档 4.0%；异常跌幅 -3.41%，待查归因\n') in brief
    assert '留意' not in brief
    assert brief.index('fixture-000963 24.35 -3.41% ｜跌破第一档止损（低于止损线 1.9%）') < brief.index(
        'fixture-600900 26.21 -1.43% ｜距止损 5.3%')


def test_unresolved_alerts_and_saved_denominator_in_brief():
    holding = _brief_holding('000963', 26.21, l3=[
        {'id': 9, 'status': 'not_triggered', 'next_review': None, 'as_of': '2026-08-30', 'evidence_cadence': 'semiannual'},
    ])
    holding['alerts'] = [
        {'level': 'yellow', 'reason_code': 'valuation_high', 'reason': '估值偏高', 'status': 'active',
         'opened_at': '2026-10-01T15:00:00+08:00', 'review_due': '2026-12-31', 'review_due_now': False},
        {'level': 'red', 'reason_code': 'fund_occupation', 'reason': '控股股东资金占用待核实', 'status': 'pending',
         'opened_at': '2026-10-20T15:00:00+08:00', 'review_due': '2026-11-30', 'review_due_now': False},
    ]
    brief = engine.format_daily_brief(_brief_snapshot([holding]), [], '2026-10-22')
    assert ('今日无即时触发项，但仍有待核实或未完成核查项；不覆盖未自动计算的基本面条件\n留意：\n'
            '- fixture-000963：红色预警（待核实，复核日 2026-11-30）：控股股东资金占用待核实；'
            'L3 1 条未触发，未设复核日（#9）\n') in brief
    assert brief.endswith('黄色预警 1 条持续中（fixture-000963 1），最近复核 2026-12-31')
    assert '估值偏高' not in brief and 'valuation_high' not in brief and 'fund_occupation' not in brief
    holding['alerts'][1].update(review_due_now=True, review_due='2026-10-22', status='active')
    due = engine.format_daily_brief(_brief_snapshot([holding]), [], '2026-10-22')
    assert ('今日需处理 1 项：\n- fixture-000963：红色预警到期复核（生效中，复核日 2026-10-22）：'
            '控股股东资金占用待核实；L3 1 条未触发，未设复核日（#9）\n') in due
    assert due.count('控股股东资金占用待核实') == 1

    snap = _brief_snapshot([_brief_holding('000963', 26.21)], portfolio_value=100000, stock_weight_pct=75,
                           total_stop_risk_pct=12.5, portfolio_value_source='account_snapshot',
                           portfolio_value_recorded_at='2026-10-22T15:40:00+08:00')
    snap['holdings'][0]['portfolio_weight_pct'] = 25
    valued = engine.format_daily_brief(snap, [], '2026-10-22')
    assert '仓位25.0%' in valued
    assert ('组合：股票仓位 75.0%（总资产 100,000 元，10-22 记录，估值时点待核）；'
            '第二档止损风险 12.5% / 预算 18%（余 5.5 点）') in valued
    assert '发资金截图' not in valued and '需当日账户总资产' not in valued
    snap['valuation_status'] = 'priced_positions_lower_bound'
    snap['account']['total_stop_risk_pct'] = None
    partial = engine.format_daily_brief(snap, [], '2026-10-22')
    assert '已取价股票仓位（下限）' in partial and '风险不完整' in partial


def test_routine_l3_groups_and_industry_gaps_in_brief():
    snap = _brief_snapshot([
        _brief_holding('000963', 26.21, l3=[
            {'id': 1, 'status': 'not_triggered', 'next_review': '2026-10-29'},
            {'id': 2, 'status': 'not_triggered', 'next_review': '2026-10-29'},
            {'id': 3, 'status': 'not_triggered', 'next_review': '2026-10-22'},
            {'id': 4, 'status': 'not_triggered', 'next_review': '2026-10-21'},
            {'id': 5, 'status': 'pending', 'next_review': None},
        ]),
        _brief_holding('600900', 29.83, l3=[
            {'id': 6, 'status': 'not_triggered', 'next_review': '2026-10-29'},
            {'id': 7, 'status': 'triggered', 'action': 'reduce', 'next_review': '2026-10-30', 'valid_for_action': True},
            {'id': 8, 'status': 'not_triggered', 'next_review': '2026-10-30'},
        ]),
    ])
    brief = engine.format_daily_brief(snap, [], '2026-10-22')
    assert '今日需处理 2 项：' in brief
    assert ('- fixture-000963：L3 2 条到期复核（#3、#4）；'
            'L3 2 条未触发，2026-10-29 例行复核（#1、#2）；L3 1 条待核实，未设复核日（#5）') in brief
    assert '- fixture-600900：L3 1 条已触发（#7 减仓）；L3 1 条未触发，2026-10-29 例行复核（#6）\n' in brief
    assert '#8' not in brief
    snap['holdings'][1]['l3']['contract'] = 'invalid'
    assert '- fixture-600900：L3 1 条已登记触发，证据或契约待核实（#7 减仓）；' in engine.format_daily_brief(snap, [], '2026-10-22')

    holding = _brief_holding('000963', 26.21)
    holding['quote'].update(daily_change_pct=0.08, relative_change_pct=-2.1)
    missing = _brief_holding('600900', 25.5)
    missing['quote']['daily_change_pct'] = None
    gap_snap = _brief_snapshot([holding, missing], [{'code': '000963', 'reason_code': 'relative_underperformance', 'detail': 'x'}],
                               review_status='review_required')
    gap_snap['data_gaps'] = [{'code': '600900', 'field': 'previous_close'}, {'code': '600900', 'field': 'industry_change_pct'}]
    assert ('今日需处理 1 项：\n- fixture-000963：跑输行业 2.1 个点，待查归因\n'
            '留意：\n- 核查缺口：1 只缺昨收；1 只缺同日行业涨跌幅\n') in engine.format_daily_brief(gap_snap, [], '2026-10-22')
    gap_snap['escalations'] = []
    assert ('今日无即时触发项，但仍有待核实或未完成核查项；缺失不视为未触发，'
            '不覆盖未自动计算的基本面条件\n') in engine.format_daily_brief(gap_snap, [], '2026-10-22')


@pytest.mark.parametrize(('tier', 'p3_gate', 'expected'), [
    (1, None, '触及第一档止损'),
    (2, {'status': 'incomplete', 'reason_code': 'market_snapshot_incomplete'}, '触及第二档止损；P3 市场快照不全，暂缓'),
    (2, {'status': 'deferred', 'reason_code': 'price_stop2_liquidity_defer', 'review_due': '2026-10-23T15:30:05+08:00'},
     '触及第二档止损；P3 暂缓（下次复核 2026-10-23 15:30）'),
    (2, {'status': 'untradeable', 'reason_code': 'quote_untradeable'}, '触及第二档止损；P3 不可交易，暂缓'),
    (2, {'status': 'clear', 'action_eligible': True}, '触及第二档止损；P3 已通过'),
    (2, {'status': 'clear', 'action_eligible': False}, '触及第二档止损；P3 复核已回升，暂不执行'),
])
def test_at_stop_line_and_p3_status_in_brief(tier, p3_gate, expected):
    holding = _brief_holding('000963', None)
    holding['quote']['price'] = holding['stop_loss_15' if tier == 1 else 'stop_loss_20']
    if p3_gate:
        holding['p3_gate'] = p3_gate
    snap = _brief_snapshot([holding], [{'code': '000963', 'reason_code': f'price_stop_{tier}'}])
    brief = engine.format_daily_brief(snap, [], '2026-10-22')
    assert f'- fixture-000963：{expected}' in brief.splitlines()[2]


def test_risk_breaches_keep_ratio_limit_and_partial_portfolio_lower_bound():
    holding = _brief_holding('000963', 26.21)
    holding['stop_risk_pct'] = 7.11
    snap = _brief_snapshot([holding], [{'code': '000963', 'reason_code': 'risk_budget_exceeded'}],
                           review_status='review_required', portfolio_value=100_000, total_stop_risk_pct=15.62)
    brief = engine.format_daily_brief(snap, [], '2026-10-22')
    assert '- fixture-000963：单股止损风险 7.11% / 6%（超限）\n' in brief
    assert '第二档止损风险 15.6% / 预算 18%（余 2.4 点）' in brief

    snap['account'].update(total_stop_risk_pct=None, known_stop_risk_lower_bound=23_800)
    snap['escalations'].append({'code': None, 'reason_code': 'risk_budget_exceeded'})
    partial = engine.format_daily_brief(snap, [], '2026-10-22')
    assert '- 组合：组合止损风险下限 23.80% / 18%（超限）' in partial
    assert '第二档止损风险不完整（下限 23.80% / 预算 18%）' in partial

    snap['escalations'] = [{'code': None, 'reason_code': 'denominator_missing'}]
    snap['data_gaps'] = [{'code': None, 'field': 'account_scope'}]
    snap['account']['denominator_scope_status'] = 'unknown'
    blocked = engine.format_daily_brief(snap, [], '2026-10-22')
    assert '总资产 100,000 元，估值时点待核，账户范围待核；账户范围待核，风险预算暂不可算' in blocked
    assert '23.80%' not in blocked and '均未触发' not in blocked


# --- Cycle analysis models, escalation vocabulary & owner-facing monitor lines ---


def test_cycle_state_preserves_decimal_seed_and_rejects_unknown_or_coerced_fields():
    base = dict(policy_identity='frozen', framework='A通用', framework_confident=True,
                stop_loss_pct=('0.85', '0.80'), main_entry_ratio='0.5',
                seed_reference_cost='9.875', seed_stop_loss=('8.394', '7.900'), seed_initial_shares=100,
                seed_main_entry_basis='989.33', seed_additions_since_main='0.0234',
                dividend_checked_through='2026-10-31')
    state = CycleAnalysisState(policy_baseline=base)
    assert state == CycleAnalysisState.model_validate_json(state.model_dump_json())
    assert state.policy_baseline.seed_additions_since_main == Decimal('0.0234')
    assert state.policy_baseline.dividend_checked_through == date(2026, 10, 31)
    assert state.tier.tier1_status == 'pending'
    for changed in ({'framework_confident': 1}, {'main_entry_ratio': 0}, {'stop_loss_pct': ('0.7', '0.8')},
                    {'seed_initial_shares': '100'}, {'unknown_field': True},
                    {'seed_reference_cost': None}, {'seed_reference_cost': 0},
                    {'seed_stop_loss': ('0', '0')}, {'seed_stop_loss': ('7.9', '8.394')},
                    {'seed_initial_shares': None}, {'seed_main_entry_basis': None}):
        with pytest.raises(ValidationError):
            CyclePolicyBaseline.model_validate(base | changed)
    for changed in ({'active_thesis_version': True}, {'active_thesis_version': '1'}, {'thesis': []},
                    {'tier': {'tier4_status': 'pending'}}):
        with pytest.raises(ValidationError):
            CycleAnalysisState.model_validate(changed)


@pytest.mark.parametrize(('reason', 'fields', 'expected'), [
    ('price_stop_1', {'price': '6', 'stop_price': '6.1'}, '现价跌破第一档止损（低于止损线 1.6%）'),
    ('price_stop_2', {'price': '5', 'stop_price': '5.1'}, '现价跌破第二档止损（低于止损线 2.0%）'),
    ('daily_drop', {'change_pct': '-3.569'}, '当日涨跌 -3.57%，已到 -3% 提醒线'),
    ('relative_underperformance', {'change_pct': '-2'}, '相对行业 -2.00 个百分点，已到 -2 个百分点提醒线'),
    ('tier_review_due', {}, '第一档目标价已到，复核第 4 步'),
    ('alert_review_due', {'alert_reason': 'price_stop2_liquidity_defer'}, '预警「第二档止损流动性延迟复核」已到复核日'),
    ('l3_review_due', {'condition_id': 7}, 'L3 条件 #7 已到复核日'),
    ('l3_candidate', {'condition_id': 7}, 'L3 条件 #7 已触发'),
    ('l3_candidate', {'contract': 'invalid'}, 'L3 持仓论点待核实：论点条件不完整'),
    ('l3_watch', {'condition_id': 7, 'as_of': '2026-10-30', 'next_review': '2026-11-30'},
     'L3 条件 #7 观察中（资料截至 2026-10-30，下次复核 2026-11-30），无新增风险'),
    ('research_thesis_review', {'report_id': 1, 'events': '半年报（定期报告）'},
     '报告 1：半年报（定期报告）；区间暂停解读，按日常监控与 L3 资料复核'),
    ('risk_budget_exceeded', {'amount': '3000.00', 'ratio_pct': '3.12531', 'limit_pct': '2.0',
                              'principal': '1000.0', 'unrealized_gain': '2000'},
     '单只止损参考风险 3000 元，占 3.13%，超过上限 2%（其中本金风险 1000 元、浮盈风险 2000 元）'),
    ('quote_gap', {'status': 'stale'}, '行情已过期'),
    ('denominator_missing', {'code': None, 'portfolio_value_missing': True, 'account_scope_missing': True},
     '缺少组合总资产，无法计算仓位占比和风险预算；账户范围未确认，未执行政策，仓位占比和风险预算不可用'),
    ('data_conflict', {'source': 'quote'}, '行情来源之间有冲突'),
])
def test_escalation_discriminator_and_chinese_rendering(reason, fields, expected):
    signal = SIGNAL.validate_python(dict(code=CODE, reason_code=reason) | fields)
    assert signal.render_zh() == expected
    assert signal.dedup_key[:2] == (signal.code, reason)
    assert SIGNAL.validate_json(signal.model_dump_json()) == signal


def test_active_signal_and_gap_vocabulary_and_tier_deduplication():
    schema = SIGNAL.json_schema()
    assert len(schema['oneOf']) == 11 and len(schema['discriminator']['mapping']) == 14
    assert len(get_args(models.GapField)) == 18
    for invalid in (dict(reason_code='governance_gate', code=CODE), dict(reason_code='tier_review_due', code=CODE, path='B'),
                    dict(reason_code='price_stop_1', price=1, stop_price=1, code=CODE, detail='old sentence')):
        with pytest.raises(ValidationError):
            SIGNAL.validate_python(invalid)
    gap = models.DataGap(field='tier', code=CODE, action_code='reconcile_tier')
    tier = models.TierReviewEscalation(code=CODE, gap_action='reconcile_tier')
    assert tier.render_zh() == gap.render_zh() == '分档退出条件 · 核对各档状态和建仓时设置的退出路径'
    assert tier.dedup_key == gap.dedup_key == (CODE, 'gap', 'tier', 'reconcile_tier')
    assert tier.dedup_key != gap.model_copy(update={'code': '600900'}).dedup_key
    assert models.DataGap(code=CODE, field='framework').render_zh() == '持仓分析框架 · 核对持仓分析框架'


def test_dividend_result_retains_decimal_amount_and_date_on_replay():
    row = dict(cycle_id='cycle-000963', code='000963', name='华东医药', current_shares=800,
               item=dict(record_date='2026-09-17', ex_date='2026-09-18', pay_date='2026-09-18',
                         cash_div='0.35', split_ratio=0, shares=800, cash='280.00', partially_recorded=False))
    result = models.DividendCheckResult(checked=1, findings=[row])
    replayed = models.DividendCheckResult.model_validate_json(result.model_dump_json())
    assert replayed.findings[0].item.record_date == date(2026, 9, 17)
    assert f'{replayed.findings[0].item.cash:.2f}' == '280.00'
    with pytest.raises(ValidationError, match='不能推进'):
        models.DividendCheckResult(checked=1, findings=[row], checked_through={row['cycle_id']: date(2026, 11, 4)})


def test_display_groups_holdings_by_rendered_line_and_suppresses_only_the_single_own_code():
    sanhua, zijin = '002050', '601899'
    drops = [models.DailyDropEscalation(code=code, change_pct='-3.50') for code in (sanhua, zijin)]
    tiers = [models.TierReviewEscalation(code=code, gap_action='reconcile_tier') for code in (sanhua, zijin)]
    tier_gaps = [models.DataGap(code=code, field='tier', action_code='reconcile_tier') for code in (sanhua, zijin)]
    industry = models.DataGap(code=sanhua, field='industry_change_pct', action_code='supply_industry_comparison')
    snap = models.MonitorSnapshot.model_construct(
        holdings=[models.MonitorHoldingRow.model_construct(code=sanhua, name='三花智控'),
                  models.MonitorHoldingRow.model_construct(code=zijin, name='紫金矿业')],
        account=models.MonitorAccountSummary.model_construct(),
        escalations=[*drops, models.DailyDropEscalation(code=sanhua, change_pct='-3.51'), *tiers],
        data_gaps=[*tier_gaps, industry],
    )
    assert [t.dedup_key for t in tiers] == [g.dedup_key for g in tier_gaps]
    assert tiers[0].dedup_key != tiers[1].dedup_key
    urgent = ('三花智控、紫金矿业', '当日涨跌 -3.50%，已到 -3% 提醒线')
    tier_line = ('三花智控、紫金矿业', '分档退出条件 · 核对各档状态和建仓时设置的退出路径')
    industry_text = '行业涨跌幅 · 补充同一交易日的行业涨跌幅'
    single = ('三花智控', industry_text)
    assert models.monitor_attention(snap) == dict(urgent=[urgent], review=[tier_line, single], watch=[], unverified=[])
    wire = snap.model_dump(mode='json')
    assert template_filters.monitor_lines(wire) == [urgent, tier_line, single]
    assert template_filters.monitor_lines(wire, own_code=sanhua) == [urgent, tier_line, ('', industry_text)]
    assert template_filters.monitor_lines(wire, own_code=zijin) == [urgent, tier_line, single]


def _l3_holding(code, name, *conditions):
    rows = [dict(id=i, status=status, next_review=due, valid_for_action=True) for i, status, due in conditions]
    return models.MonitorHoldingRow.model_construct(code=code, name=name, l3=dict(contract='versioned', conditions=rows))


def test_watched_and_unverified_l3_wait_until_seven_days_before_review():
    def build(watch_due, pending_due):
        return models.MonitorSnapshot.model_construct(
            as_of='2026-12-17T20:39:26+08:00', account=models.MonitorAccountSummary.model_construct(), data_gaps=[],
            holdings=[_l3_holding('603606', '东方电缆', (35, 'watch', watch_due)),
                      _l3_holding('601899', '紫金矿业', (46, 'pending', pending_due), (47, 'not_triggered', None))],
            escalations=[models.L3Escalation(code='603606', condition_id=35, reason_code='l3_watch',
                                             as_of='2026-10-30', next_review=watch_due),
                         models.L3Escalation(code='601899', reason_code='l3_candidate', contract='versioned')])

    quiet = models.monitor_attention(build('2027-04-30', '2027-03-31'))
    assert (quiet['review'], quiet['watch'], quiet['unverified']) == ([], [], [])
    near = models.monitor_attention(build('2026-12-24', '2026-12-24'))
    assert near['watch'] == [('东方电缆', 'L3 条件 #35 观察中（资料截至 2026-10-30，下次复核 2026-12-24），无新增风险')]
    assert near['review'] == [('紫金矿业', 'L3 持仓论点待核实：有条件尚待核实')] and near['unverified'] == ['紫金矿业']
    assert models.monitor_attention(build('2027-04-30', None))['unverified'] == ['紫金矿业']


def test_stop_lines_merge_only_when_the_gap_wording_matches():
    def stop(code, price):
        return models.PriceStopEscalation(code=code, reason_code='price_stop_1', price=Decimal(price), stop_price=Decimal('10'))

    names = {'000963': '华东医药', '601899': '紫金矿业', '603606': '东方电缆'}
    lines = models.group_monitor_lines([stop('000963', '9.88'), stop('601899', '9.66'), stop('603606', '9.88')], names)
    assert lines == [('华东医药、东方电缆', '现价跌破第一档止损（低于止损线 1.2%）'),
                     ('紫金矿业', '现价跌破第一档止损（低于止损线 3.4%）')]
