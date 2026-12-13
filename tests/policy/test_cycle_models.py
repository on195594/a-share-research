"""Cycle state, structured monitor receipts and research-card eligibility."""
from datetime import date
from decimal import Decimal
import json
from typing import get_args

import pytest
from pydantic import TypeAdapter, ValidationError

from a_share_research.account.cycle_models import CycleAnalysisState, CyclePolicyBaseline
from a_share_research.policy import models, research_cards


CODE = '688578'
DAY = date(2026, 11, 4)
SIGNAL = TypeAdapter(models.Escalation)


def test_cycle_state_preserves_decimal_seed_and_rejects_unknown_or_coerced_fields():
    baseline = dict(policy_identity='frozen', framework='A通用', framework_confident=True,
                    stop_loss_pct=('0.85', '0.80'), main_entry_ratio='0.5',
                    seed_reference_cost='9.875', seed_stop_loss=('8.394', '7.900'), seed_initial_shares=100,
                    seed_main_entry_basis='989.33', seed_additions_since_main='0.0234',
                    dividend_checked_through='2026-10-31')
    state = CycleAnalysisState(policy_baseline=baseline)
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
            CyclePolicyBaseline.model_validate(baseline | changed)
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


def _captured_card():
    # 艾力斯 2026-11-04 真实报告的摘要所需字段，摘自 policy/fixtures/monitor/research-card-stance.json。
    return dict(code=CODE, name='艾力斯', status='有效', verdict='值得继续研究', report_id=1,
                completed_at='2026-11-04T12:17:05+08:00', stance_calc={'action': '现在分批'},
                current=dict(last_close=83.08, last_close_date='2026-11-03', current_zone='中性区',
                             valuation={'v2': {'annual_return': 0.1840264176679583, 'zone': '测算支持区'}}))


def test_real_opportunity_and_retired_stance_variants():
    card = _captured_card()
    def summary(source):
        return research_cards.summarize({'status': 'ok', 'cards': [source], 'missing': []}, [], DAY)
    _, valid, _ = summary(card)
    assert valid[0]['kind'] == 'research_opportunity'
    # Minimal retired-stance variant of the captured 艾力斯 card, even at its original support-zone price.
    trigger = dict(metric='T.op_cash', period='2026-12-31', op='>=', value=3)
    for frozen in ({'action': '等证据', 'trigger': trigger}, {'action': '等证据', 'add_trigger': trigger},
                   {'action': '回避'}):
        research, prompts, _ = summary(card | {'stance_calc': frozen})
        assert research['candidates'][0]['stance_add_trigger'] is None
        assert not prompts


def _captured_opportunity_snapshot():
    card = _captured_card()
    raw = dict(status='ok', cards=[card], missing=[])
    research, prompts, _ = research_cards.summarize(raw, [], DAY)
    parameters = dict(policy_id='paper-sample', source='policy_file', account_scope='real', currency='CNY',
                      confirmed_at='2026-01-01T00:00:00+08:00', effective_from='2026-01-01T00:00:00+08:00',
                      confirmation_ref='typed-contract-test', max_position_risk_pct=2, max_portfolio_risk_pct=8,
                      field_sources=dict(max_position_risk_pct='policy_file', max_portfolio_risk_pct='policy_file'))
    return models.MonitorSnapshot(
        as_of=f'{DAY}T15:02:00+08:00', data_status='complete', valuation_status='exact', review_status='cleared',
        action_status='no_action', requires_user_confirmation=False, stop_reason='clean_fast_gate',
        holdings=[], quote_coverage=dict(priced=0, active=0, complete=True), research=research, review_prompts=prompts,
        account=dict(portfolio_value=1000, denominator_status='explicit', account_scope='real',
                     portfolio_value_as_of=f'{DAY}T15:00:00+08:00',
                     denominator_components={'account_value': '1000', 'off_account_strategy_cash': '0'},
                     total_stop_risk=0, total_stop_risk_pct=0, known_stop_risk_lower_bound=0,
                     risk_budget_status='within_budget', risk_policy=parameters))


def test_pending_card_cannot_explain_an_opportunity_receipt():
    snapshot = _captured_opportunity_snapshot()
    wire = json.loads(snapshot.model_dump_json())
    assert models.MonitorSnapshot.model_validate(wire) == snapshot
    wire['research']['candidates'][0]['card']['status'] = '待复核'  # original actionable prompt and projection still attached
    with pytest.raises(ValidationError, match='来源卡'):
        models.MonitorSnapshot.model_validate(wire)


@pytest.mark.parametrize(('section', 'changes'), [
    ('account', {'total_stop_risk': '50'}),
    ('account', {'stock_market_value': '100', 'stock_weight_pct': '10'}),
    ('account', {'risk_budget_status': 'over_budget'}),
    ('quote_coverage', {'priced': 1, 'active': 1}),
])
def test_forged_budget_valuation_and_coverage_cannot_clear_review(section, changes):
    wire = _captured_opportunity_snapshot().model_dump(mode='json')
    wire[section].update(changes)
    with pytest.raises(ValidationError):
        models.MonitorSnapshot.model_validate(wire)


def test_dividend_result_retains_decimal_amount_and_date_on_replay():
    # 华东医药 2026-09-17 登记日 800 股、每股 0.35 元，见 tests/support/policy_replay.py。
    row = dict(cycle_id='cycle-000963', code='000963', name='华东医药', current_shares=800,
               item=dict(record_date='2026-09-17', ex_date='2026-09-18', pay_date='2026-09-18',
                         cash_div='0.35', split_ratio=0, shares=800, cash='280.00', partially_recorded=False))
    result = models.DividendCheckResult(checked=1, findings=[row])
    replayed = models.DividendCheckResult.model_validate_json(result.model_dump_json())
    assert replayed.findings[0].item.record_date == date(2026, 9, 17)
    assert f'{replayed.findings[0].item.cash:.2f}' == '280.00'
    with pytest.raises(ValidationError, match='不能推进'):
        models.DividendCheckResult(checked=1, findings=[row], checked_through={row['cycle_id']: DAY})
