"""Monitor engine, domain routing, concentration, daily brief, and presentation contracts."""
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from a_share_research.account.cycle_models import CycleAlert, CycleAnalysisState, CyclePolicyBaseline, L3Condition, Thesis
from a_share_research.account.positions import Cycle, PositionSeed, replay
from a_share_research.account.reconciliation import Event
from a_share_research.core.providers import sina_quotes
from a_share_research.policy import domain, framework_catalog, models, monitor_engine as engine, portfolio_scenario, position_size
from policy.helpers import snapshot, stock

D = Decimal
NOW = datetime.fromisoformat('2026-12-10T10:00:00+08:00')
CODE = '000963'
POLICY = dict(policy_id='sample', source='policy_file', account_scope='paper', currency='CNY',
              confirmed_at='2026-01-01T00:00:00+08:00', effective_from='2026-01-01T00:00:00+08:00',
              confirmation_ref='test', max_position_risk_pct=2, max_portfolio_risk_pct=8,
              field_sources=dict(max_position_risk_pct='policy_file', max_portfolio_risk_pct='policy_file'))
SUNDAY = datetime.fromisoformat('2026-12-06T10:00:00+08:00')
FRIDAY = '2026-12-04'
INDUSTRIES = {'601012': '电气设备', '300750': '电气设备', '600900': '水力发电',
              '002050': '家用电器', '601899': '铜', '000963': '医药商业', '600519': '白酒'}
BREADTH = dict(limit_down_count=10, universe=5000, eligible_count=4800, unresolved_count=0, coverage='full',
               status='final', source='official exchange', as_of=NOW.isoformat(), is_final=True)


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
    sizing = position_size.size(snap, '600900', Decimal(50), 'A')
    assert sizing['max_shares'] > 0 and sizing['portfolio_value'] == 1_000_000
    # A held stock is sized by the framework its cycle froze, whatever the caller believes.
    held = position_size.size(snap, '600036', Decimal(100), None)
    assert held == position_size.size(snap, '600036', Decimal(100), 'A') and held['framework'] == 'A通用'
    with pytest.raises(ValueError, match='建仓时冻结的框架是 A通用'):
        position_size.size(snap, '600036', Decimal(100), 'F')
    with pytest.raises(ValueError, match='须提供 framework'):
        position_size.size(snap, '600900', Decimal(50), None)
    for status in ('watch', 'triggered'):
        paused = models.MonitorSnapshot.model_validate(_session_snapshot(_friday_quote(100), l3_status=status))
        with pytest.raises(ValueError, match='暂停加仓'):
            position_size.size(paused, '600036', Decimal(100), None)
    scenario = portfolio_scenario.compare(snap, {'600036': 100}, fees=Decimal(5))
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
