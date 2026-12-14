"""Cycle risk replay and independent monitoring over fixed, owner-free economic facts."""
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from a_share_research.account.cycle_models import CycleAlert, CycleAnalysisState, CyclePolicyBaseline, L3Condition, Thesis
from a_share_research.account.positions import Cycle, PositionSeed, replay
from a_share_research.account.reconciliation import Event
from a_share_research.policy import monitor_engine as engine
from a_share_research.policy.domain import BENCHMARK, PriceQuote
from a_share_research.policy.models import DividendCheckResult, MonitorSnapshot, StopState

D = Decimal
NOW = datetime.fromisoformat('2026-12-10T10:00:00+08:00')
CODE = '000963'
POLICY = dict(policy_id='sample', source='policy_file', account_scope='paper', currency='CNY',
              confirmed_at='2026-01-01T00:00:00+08:00', effective_from='2026-01-01T00:00:00+08:00',
              confirmation_ref='test', max_position_risk_pct=2, max_portfolio_risk_pct=8,
              field_sources=dict(max_position_risk_pct='policy_file', max_portfolio_risk_pct='policy_file'))


def baseline(**seed):
    return CyclePolicyBaseline(policy_identity='policy:fixture', framework='A通用', framework_confident=True,
                               stop_loss_pct=(D('.85'), D('.8')), main_entry_ratio=D('.3'), **seed)


def seeded(**overrides):
    fields = dict(seed_reference_cost=D(10), seed_stop_loss=(D('8.456'), D('7.901')),
                  seed_initial_shares=60, seed_main_entry_basis=D(1000), seed_additions_since_main=D(0))
    return baseline(**(fields | overrides))


def facts(shares=100, *, code=CODE, policy=None, events=(), distributions=None, analysis=None, seed_reference_cost=None):
    cycle = Cycle(cycle_id='cycle-' + code, code=code, name=code, shares=shares,
                  cost_price='10', buy_date=date(2026, 6, 10))
    return engine.CycleFacts(cycle=cycle, analysis=analysis or CycleAnalysisState(policy_baseline=policy),
                             events=list(events), position_distributions=distributions or {},
                             seed_reference_cost=seed_reference_cost)


def step(key, kind, before, *, day='2026-08-06', cost='10', code=CODE, **event):
    return engine.CycleEvent(business_id=key, before_shares=before, before_cost=cost,
                             event=Event(occurred_at=day+'T10:00:00+08:00', code=code, kind=kind, **event))


def quote(price='10', *, stamp=NOW, previous_close='10'):
    return PriceQuote(price=price, quote_date=stamp.date().isoformat(), quote_time=stamp.strftime('%H:%M:%S'),
                      source='fixture', previous_close=previous_close, industry_change_pct=0)


def monitor(cycles, quotes, **args):
    return engine.evaluate_monitor(cycles, quotes, **(dict(now=NOW, account_scope='paper', risk_policy=POLICY,
                                                          ledger_cash=D('9000')) | args))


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
    # 20 shares at 12 added to 100 shares at reference 10. Economic cost before purchase was 11.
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
    # 515800 的 10000 股、成交价 1.106 与 5 元费用取自 test_capital_snapshot；
    # 以相同成交构造切账期初，再加仓、现金除权、送转，账面单位成本含佣金。
    def event(kind, **fields):
        return Event(kind=kind, code=BENCHMARK, occurred_at=NOW, **fields)

    seeds = [PositionSeed(cycle_id='etf', code=BENCHMARK, shares=10000, cost_price='1.1065',
                          buy_date=NOW.date())] if seeded_opening else []
    trades = [] if seeds else [('open', event('buy', shares=10000, price='1.106', fees=5))]

    def project(distributions=None):
        economic = replay(seeds, trades, {})
        steps = [engine.CycleEvent(business_id=key, event=trade, before_shares=row['before_shares'],
                                   before_cost=row['before_cost'])
                 for (key, trade), row in zip(trades, economic['events'], strict=True)]
        cycle, = economic['cycles']
        sleeve = engine.CycleFacts(cycle=cycle, events=steps, position_distributions=distributions or {},
                                   seed_reference_cost=D('1.106') if seeds else None)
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
    add = step('add', 'buy', 10000, code=BENCHMARK, shares=6000, price='1.207', fees=5, cost='1.1065')
    assert engine.cycle_risk_basis(facts(16000, code=BENCHMARK, events=[add])).reference_cost is None
    policy = baseline(seed_reference_cost='1.106')
    assert engine.cycle_risk_basis(facts(10000, code=BENCHMARK, policy=policy)).reference_cost == D('1.106')
    with pytest.raises(ValidationError, match='期初参考成本与周期政策基线冲突'):
        facts(10000, code=BENCHMARK, policy=policy, seed_reference_cost='1.1065')


def test_missing_baseline_and_benchmark_keep_ledger_value_in_denominator():
    sleeve = facts(300, code=BENCHMARK)
    lines = engine.cycle_risk_basis(sleeve)
    assert (lines.reference_cost, lines.stop_loss_15, lines.stop_loss_20) == (None, 0, 0)
    snap = monitor([sleeve, facts()], {CODE: quote(), BENCHMARK: quote('2')})
    assert snap.account.portfolio_value == 10600
    assert snap.account.stock_market_value == 1000
    assert [row.code for row in snap.holdings] == [CODE]
    assert (snap.data_status, snap.review_status, snap.action_status) == ('partial', 'review_required', 'review_candidate')
    assert (CODE, 'framework') in {(gap.code, gap.field) for gap in snap.data_gaps}
    assert all(g.code != BENCHMARK for g in snap.data_gaps)
    assert snap.account.total_stop_risk is None


@pytest.mark.parametrize('policy', [baseline(), seeded(seed_stop_loss=None),
                                    seeded(seed_initial_shares=None, seed_main_entry_basis=None)])
def test_incomplete_carried_baseline_leaves_other_holdings_monitored(policy):
    add = step('add', 'buy', 100, shares=20, price=12, cost=11)
    stock = facts(120, policy=policy, events=[add])
    healthy = facts(code='600900', policy=seeded())
    snapshot = monitor([stock, healthy], {CODE: quote(), healthy.cycle.code: quote()})
    assert {g.field for g in snapshot.data_gaps if g.code == CODE} >= {'stop_loss_15', 'stop_loss_20', 'stop_risk'}
    rows = {row.code: row for row in snapshot.holdings}
    assert rows[CODE].stop_risk is None
    assert rows[healthy.cycle.code].stop_risk == D('209.9')
    assert snapshot.account.known_stop_risk_lower_bound == D('209.9')


def test_unrounded_reference_preserves_v0_risk_attribution():
    # tests/policy/test_risk_policy.py 的拆分样本，提前舍入成本会把浮盈多计 0.32 元。
    stock = facts(800, policy=seeded(seed_reference_cost='25.2014', seed_stop_loss=('21.421', '20.665')))
    snapshot = monitor([stock], {CODE: quote('29.41')})
    row, = snapshot.holdings
    assert row.reference_cost == D('25.2014')
    assert (row.stop_risk, row.stop_risk_unrealized_gain) == (D('6996'), D('3366.88'))
    breach = next(e for e in snapshot.escalations if e.code == CODE and e.reason_code == 'risk_budget_exceeded')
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
    stock = facts(analysis=reviewed())
    same_day = monitor([stock], {CODE: quote()})
    assert same_day.stop_reason == 'clean_fast_gate'
    assert same_day.account.total_stop_risk == D(200)
    assert MonitorSnapshot.model_validate_json(same_day.model_dump_json()) == same_day
    yesterday = NOW.replace(day=9, hour=15)
    prior = monitor([stock], {CODE: quote(stamp=yesterday)}, quote_day=yesterday.date())
    assert prior.holdings[0].quote.status == 'prior_close'
    assert prior.review_status == 'review_required'
    unknown = monitor([stock], {CODE: quote()}, account_scope=None)
    assert unknown.account.stock_market_value == 1000
    assert unknown.account.stock_weight_pct is None
    assert unknown.account.total_stop_risk_pct is None


def test_stop_alert_once_per_level_per_day_and_holdings_check():
    f = facts(policy=seeded())
    def evaluate(price, state, *, now=NOW):
        return engine.evaluate_stop_alert([f], {CODE: quote(price, stamp=now)}, now=now, previous_state=state)

    initial = evaluate('8.5', StopState())
    assert [(a.code, a.level) for a in initial.alerts] == [(CODE, 'near')]
    first = evaluate('8.4', initial.state)
    second = evaluate('7.9', first.state)
    assert [a.level for a in first.alerts + second.alerts] == ['stop1', 'stop2']
    assert evaluate('8.4', second.state).status == 'no_alerts'
    assert evaluate('8.4', second.state, now=NOW + timedelta(days=1)).alerts
    assert evaluate('8.4', second.state, now=NOW.replace(hour=16)).status == 'outside_session'
    result = engine.evaluate_stop_alert([f], {CODE: quote(stamp=NOW - timedelta(minutes=16))},
                                        now=NOW, previous_state=StopState())
    assert result.status == 'unavailable'
    holdings = engine.evaluate_holdings_check([f], {CODE: quote('7.9')}, now=NOW)
    duplicate = facts(policy=seeded(seed_stop_loss=('9.5', '9')))
    same_code = engine.evaluate_stop_alert([f, duplicate], {CODE: quote('8.5')}, now=NOW, previous_state=StopState())
    assert [(a.code, a.level) for a in same_code.alerts] == [(CODE, 'stop2')]
    assert holdings.checks[0]['is_alert'] and holdings.checks[0]['p3']['status'] == 'incomplete'
    assert '暂不可执行' in holdings.text


def test_due_review_uses_original_stop_for_advice():
    alert = CycleAlert(id=7, code=CODE, level='red', category='holding_deterioration',
                       reason_code='price_stop2_liquidity_defer', reason='待复核',
                       opened_at=NOW, updated_at=NOW,
                       evidence='{"original_stop_loss_20":7.50,"defer_started_at":"2026-12-09T09:30:00+08:00"}')
    stock = facts(analysis=CycleAnalysisState(policy_baseline=seeded(), alerts=[alert]))
    trade = quote('7.80').model_copy(update=dict(suspended=False, limit_down_locked=False, trading_status='trading'))
    result = engine.evaluate_holdings_check([stock], {CODE: trade}, now=NOW)
    gate = result.checks[0]['p3']
    assert gate['status'] == 'clear' and gate['action_eligible'] is False
    assert '建议立即止损' not in result.text and '暂不执行' in result.text
    # 7.80 breaches the current line 7.901 in both entries, and both review it against the original 7.50.
    snapshot = monitor([stock], {CODE: trade})
    assert snapshot.holdings[0].p3_gate == gate
    assert any(g.field == 'p3_liquidity_gate' and g.reason == 'stop_loss_20_recovered' for g in snapshot.data_gaps)

    # Conversely the original line can be higher than both current stops.
    alert.evidence = alert.evidence.replace('7.50', '9.00')
    trade.price = D('8.80')
    result = engine.evaluate_holdings_check([stock], {CODE: trade}, now=NOW)
    assert result.checks[0]['p3']['action_eligible'] and result.checks[0]['is_alert']
    assert '原止损线' in result.text and '建议立即止损' in result.text
    # The monitor triggers only on the current line, so the defer stays a review item there.
    snapshot = monitor([stock], {CODE: trade})
    assert snapshot.holdings[0].p3_gate == {'status': 'not_applicable', 'reason_code': 'stop_loss_20_not_triggered'}
    assert not any(e.reason_code == 'price_stop_2' for e in snapshot.escalations)

    trade.quote_time = None
    result = engine.evaluate_holdings_check([stock], {CODE: trade}, now=NOW)
    assert not result.checks[0]['p3']['action_eligible'] and '建议立即止损' not in result.text


BREADTH = dict(limit_down_count=10, universe=5000, eligible_count=4800, unresolved_count=0, coverage='full',
               status='final', source='official exchange', as_of=NOW.isoformat(), is_final=True)


def test_fresh_second_stop_gate_matches_across_entries_except_market_breadth():
    stock = facts(policy=seeded())
    trade = quote('7.901').model_copy(update=dict(suspended=False, limit_down_locked=False, trading_status='trading'))
    gate = monitor([stock], {CODE: trade}).holdings[0].p3_gate
    assert gate == engine.evaluate_holdings_check([stock], {CODE: trade}, now=NOW).checks[0]['p3']
    assert gate == dict(status='incomplete', action_eligible=False, reason_code='market_snapshot_incomplete')
    # Only the holdings check captures market breadth; the portfolio monitor never clears P3 on its own.
    cleared = engine.evaluate_holdings_check([stock], {CODE: trade}, now=NOW, market_snapshot=BREADTH).checks[0]['p3']
    assert cleared['action_eligible'] and cleared['reason_code'] == 'stop_loss_20_clear'


# Minimal variants of the defer alert above: no evidence with only review_due, an empty object, an original
# line without a start, an unparseable start, duplicate keys, and a date-only start that midnight would pass.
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
    stock = facts(analysis=CycleAnalysisState(policy_baseline=seeded(), alerts=[alert]))
    trade = quote(price).model_copy(update=dict(suspended=False, limit_down_locked=False, trading_status='trading'))
    unverified = dict(status='incomplete', action_eligible=False, reason_code='defer_start_invalid')
    # Missing, clear and shock breadth alike: the gate neither passes a new breach nor restarts 24 hours.
    for breadth in (None, BREADTH, BREADTH | dict(limit_down_count=501)):
        result = engine.evaluate_holdings_check([stock], {CODE: trade}, now=NOW, market_snapshot=breadth)
        check, = result.checks
        assert check['p3'] == unverified and check['is_alert']
        assert '建议立即止损' not in result.text and '请核实延迟预警的起始时间' in result.text
        assert 'sensitive-value' not in result.text
    snapshot = monitor([stock], {CODE: trade})
    gaps = [g for g in snapshot.data_gaps if g.field == 'p3_liquidity_gate']
    if price == '7.8':
        assert snapshot.holdings[0].p3_gate == unverified
        assert [g.reason for g in gaps] == ['defer_start_invalid'] and '需核实' in gaps[0].render_zh()
    else:
        # The monitor triggers only on the current line; the open alert itself stays a review item.
        assert snapshot.holdings[0].p3_gate == dict(status='not_applicable', reason_code='stop_loss_20_not_triggered')
        assert not gaps


def test_defer_evidence_preserves_exact_prices_and_logs_malformed_json(caplog):
    evidence = '{"original_price":7.8999999999999999999,"defer_started_at":"2026-12-10T09:30:00+08:00"}'
    alert = CycleAlert(id=7, code=CODE, level='red', category='holding_deterioration',
                       reason_code='price_stop2_liquidity_defer', reason='待复核',
                       opened_at=NOW, updated_at=NOW, evidence=evidence)
    stock = facts(analysis=CycleAnalysisState(policy_baseline=seeded(), alerts=[alert]))
    gate = monitor([stock], {CODE: quote('7.9')}).holdings[0].p3_gate
    assert gate['status'] == 'deferred' and gate['original_price'] == D('7.8999999999999999999')

    # 同一预警的损坏变体。监控保留 P3 资料缺口，日志只记录持仓与预警编号。
    alert.evidence = '{"defer_started_at":"sensitive-value","defer_started_at":0}'
    snapshot = monitor([stock], {CODE: quote('7.9')})
    assert snapshot.holdings[0].p3_gate['status'] == 'incomplete'
    assert any(g.field == 'p3_liquidity_gate' for g in snapshot.data_gaps)
    assert f'持仓 {CODE} 预警 7' in caplog.text and 'sensitive-value' not in caplog.text


def test_huadong_dividend_entitlement_and_watermark():
    # 华东医药两笔成交与登记日每股 0.35 元取自 tests/support/policy_replay.py 的样本。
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
    result = DividendCheckResult.model_validate_json(result.model_dump_json())
    brief = engine.evaluate_daily_brief(monitor([f], {CODE: quote('29.50')}), result, today=NOW.date())
    assert brief.status == 'ready'
    assert '应收280.00元' in brief.text


def test_verified_l3_trade_and_watch_signals_drive_review_and_brief():
    state = reviewed()
    buy_case = state.l3_conditions[0].model_copy(update={'status': 'triggered'})
    watch = buy_case.model_copy(update={'id': 12, 'status': 'watch', 'next_review_date': None})
    stock = facts(analysis=state.model_copy(update={'l3_conditions': [buy_case, watch]}))
    snap = monitor([stock], {CODE: quote()})
    assert snap.data_status == 'complete'
    assert snap.action_status == 'trade_candidate' and snap.requires_user_confirmation
    assert [(e.reason_code, e.candidate) for e in snap.escalations] == [
        ('l3_candidate', 'trade'), ('l3_watch', 'review')]
    report = engine.evaluate_daily_brief(snap, DividendCheckResult(checked=1), today=NOW.date())
    assert '#11 减仓' in report.text and '未设复核日' in report.text
    # Minimal invalid variant: a non-core condition cannot justify a reduction.
    unverified = buy_case.model_copy(update={'condition_scope': 'non_core'})
    blocked = monitor([facts(analysis=state.model_copy(update={'l3_conditions': [unverified]}))], {CODE: quote()})
    assert blocked.action_status == 'review_candidate'
    assert any(g.action_code == 'repair_l3_contract' for g in blocked.data_gaps)


def test_quotes_provenance_failure_and_budget_equality():
    stock = facts(analysis=reviewed())
    at_limit = monitor([stock], {CODE: quote()})
    assert at_limit.account.total_stop_risk_pct == 2 and at_limit.account.risk_budget_status == 'within_budget'
    above = monitor([stock], {CODE: quote('10.01')})
    assert above.account.risk_budget_status == 'over_budget'
    assert any(e.reason_code == 'risk_budget_exceeded' and e.code == CODE for e in above.escalations)
    conflict = quote().model_copy(update={'conflicted': True})
    snap = monitor([stock], {CODE: conflict})
    assert snap.review_status == 'blocked' and snap.data_status == 'conflicted'
    assert snap.account.portfolio_value is None and snap.holdings[0].quote.price is None


@pytest.mark.parametrize('changed', [dict(seed_stop_loss=(D('8.5'), D('7'))), dict(seed_reference_cost=D(11))])
def test_read_snapshot_rejects_internally_consistent_substituted_basis(changed):
    stock = facts(policy=seeded(seed_stop_loss=(D('8.5'), D('8'))))
    quotes = {CODE: quote('7.90')}
    capture = engine.Capture(risk_policy=POLICY, account_scope='paper', ledger_cash=9000, cycles=[stock],
                             now=NOW, quote_day=NOW.date(), quotes=quotes)
    good = monitor([stock], quotes)
    assert engine.read_snapshot(good.model_dump(mode='json'), capture) == good
    altered = facts(policy=seeded(**(dict(seed_stop_loss=(D('8.5'), D('8'))) | changed)))
    forged = monitor([altered], quotes)
    with pytest.raises(ValueError, match='冻结周期'):
        engine.read_snapshot(forged.model_dump(mode='json'), capture)


def test_frozen_capture_accepts_retired_market_result_fields_only():
    stock = facts(analysis=reviewed())
    industry = engine.MarketDataResult({CODE: '银行'}, 'ok', 'tushare.stock_basic', NOW.isoformat(), freshness_days=0)
    wire = engine.Capture(risk_policy=POLICY, account_scope='paper', ledger_cash=9000, cycles=[stock], now=NOW,
                          quote_day=NOW.date(), industry_result=industry).model_dump(mode='json')
    # Key set of the two production receipts frozen before the fields were retired (2026-12-13).
    legacy = wire | {'industry_result': wire['industry_result'] | dict(
        fallback_source=None, fallback_reason=None, adjusted='none', volume_unit='unknown',
        request_fingerprint='f' * 64, row_count=1)}
    assert engine.Capture.model_validate(legacy).industry_result == industry
    with pytest.raises(ValidationError):
        engine.Capture.model_validate(wire | {'industry_result': wire['industry_result'] | {'unexpected': 1}})


def test_derived_calculators_consume_the_persisted_monitor_snapshot():
    from a_share_research.policy import portfolio_scenario, position_size

    stock = facts(analysis=reviewed())
    snapshot = monitor([stock], {CODE: quote()}, ledger_cash=D('59000'))
    wire = MonitorSnapshot.model_validate_json(snapshot.model_dump_json())
    size = position_size.size(wire, '600036', D('30'), 'A', cash=D(59000))
    assert size['stop_loss_20'] == 24 and size['max_shares'] == 200
    sale = portfolio_scenario.compare(wire, {CODE: 50}, fees=D('5.02'), cash=D(59000))
    assert sale['before']['total_stop_risk'] == 200
    assert sale['after']['total_stop_risk'] == 100
    assert sale['cash_after'] == D('59494.98')


@pytest.mark.parametrize(('tier', 'price', 'stop', 'expected'), [
    ('第一档', '24.02', '24.824', '跌破第一档止损（低于止损线 3.2%）'),
    ('第二档', '7.5', '7.5', '触及第二档止损'),
    ('第二档', '7.4', '7.5', '跌破第二档止损（低于止损线 1.3%）'),
    ('第二档', '7.4999', '7.5', '跌破第二档止损（略低于止损线）'),
])
def test_stop_phrase_is_one_wording_for_every_channel(tier, price, stop, expected):
    from a_share_research.policy.domain import stop_phrase

    assert stop_phrase(tier, D(price), D(stop)) == expected


def test_holdings_check_and_stop_alert_name_tiers_not_fixed_percentages():
    # A framework with 18% / 25% stops (reference 10 -> 8.2 / 7.5) must not be labelled 15% / 20%.
    f = facts(policy=seeded(seed_stop_loss=(D('8.2'), D('7.5'))))
    holdings = engine.evaluate_holdings_check([f], {CODE: quote('7.4')}, now=NOW)
    assert '跌破第二档止损（低于止损线 1.3%），止损线7.500' in holdings.text
    assert '15%' not in holdings.text and '20%' not in holdings.text
    normal = engine.evaluate_holdings_check([f], {CODE: quote('9')}, now=NOW)
    assert '第一档止损 8.200，第二档 7.500' in normal.text
    alert = engine.evaluate_stop_alert([f], {CODE: quote('7.5')}, now=NOW, previous_state=StopState())
    assert '现价7.50，触及第二档止损，止损线7.500' in alert.text


@pytest.mark.parametrize(('framework', 'stop1', 'stop2', 'below1', 'pct1', 'below2', 'pct2'), [
    ('A通用', '8.500', '8.000', '8.20', '3.5%', '7.80', '2.5%'),
    ('E消费', '8.500', '8.000', '8.20', '3.5%', '7.80', '2.5%'),
    ('B银行', '8.800', '8.200', '8.50', '3.4%', '8.00', '2.4%'),
    ('D公用', '8.800', '8.200', '8.50', '3.4%', '8.00', '2.4%'),
    ('C资源', '8.200', '7.500', '8.00', '2.4%', '7.40', '1.3%'),
    ('F科技', '8.000', '7.200', '7.80', '2.5%', '7.00', '2.8%'),
])
def test_framework_stop_width_touch_and_breach_boundaries(framework, stop1, stop2, below1, pct1, below2, pct2):
    from a_share_research.policy.domain import get_stop_loss_pct

    policy = CyclePolicyBaseline(policy_identity='policy:fixture', framework=framework, framework_confident=True,
                                 stop_loss_pct=get_stop_loss_pct(framework), main_entry_ratio=D('.3'))
    stock = facts(policy=policy, events=[step('open', 'buy', 0, shares=100, price='10')])
    basis = engine.cycle_risk_basis(stock)
    assert (basis.stop_loss_15, basis.stop_loss_20) == (D(stop1), D(stop2))

    above = str(D(stop1) + D('0.01'))
    above_snap = monitor([stock], {CODE: quote(above)})
    assert not any(e.reason_code in ('price_stop_1', 'price_stop_2') for e in above_snap.escalations)
    assert above_snap.holdings[0].p3_gate == dict(status='not_applicable', reason_code='stop_loss_20_not_triggered')
    above_holdings = engine.evaluate_holdings_check([stock], {CODE: quote(above)}, now=NOW)
    assert not above_holdings.checks[0]['is_alert']
    assert f'第一档止损 {stop1}，第二档 {stop2}' in above_holdings.text
    assert '15%' not in above_holdings.text and '20%' not in above_holdings.text

    for price, phrase in [
        (stop1, '触及第一档止损'),
        (str(D(stop1) - D('0.0001')), '跌破第一档止损（略低于止损线）'),
        (below1, f'跌破第一档止损（低于止损线 {pct1}）'),
    ]:
        snap = monitor([stock], {CODE: quote(price)})
        stops = [(e.reason_code, e.candidate, e.render_zh()) for e in snap.escalations if e.reason_code.startswith('price_stop_')]
        assert stops == [('price_stop_1', 'review', f'现价{phrase}')]
        assert snap.holdings[0].p3_gate == dict(status='not_applicable', reason_code='stop_loss_20_not_triggered')
        holdings = engine.evaluate_holdings_check([stock], {CODE: quote(price)}, now=NOW, market_snapshot=BREADTH)
        assert holdings.checks[0]['is_alert'] and holdings.checks[0]['p3']['status'] == 'not_applicable'
        assert f'{phrase}，止损线{stop1}' in holdings.text
        alert = engine.evaluate_stop_alert([stock], {CODE: quote(price)}, now=NOW, previous_state=StopState())
        assert [(a.code, a.level) for a in alert.alerts] == [(CODE, 'stop1')]
        assert f'{phrase}，止损线{stop1}' in alert.text

    for price, phrase in [
        (stop2, '触及第二档止损'),
        (str(D(stop2) - D('0.0001')), '跌破第二档止损（略低于止损线）'),
        (below2, f'跌破第二档止损（低于止损线 {pct2}）'),
    ]:
        trade = quote(price).model_copy(update=dict(suspended=False, limit_down_locked=False, trading_status='trading'))
        snap = monitor([stock], {CODE: trade})
        stops = [(e.reason_code, e.candidate, e.render_zh()) for e in snap.escalations if e.reason_code.startswith('price_stop_')]
        assert stops == [('price_stop_2', 'trade', f'现价{phrase}')]
        assert snap.holdings[0].p3_gate == dict(status='incomplete', action_eligible=False,
                                                reason_code='market_snapshot_incomplete')
        holdings = engine.evaluate_holdings_check([stock], {CODE: trade}, now=NOW, market_snapshot=BREADTH)
        assert holdings.checks[0]['is_alert']
        assert holdings.checks[0]['p3']['action_eligible'] is True
        assert holdings.checks[0]['p3']['reason_code'] == 'stop_loss_20_clear'
        assert f'{phrase}，止损线{stop2}' in holdings.text
        alert = engine.evaluate_stop_alert([stock], {CODE: trade}, now=NOW, previous_state=StopState())
        assert [(a.code, a.level) for a in alert.alerts] == [(CODE, 'stop2')]
        assert f'{phrase}，止损线{stop2}' in alert.text
