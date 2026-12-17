"""Owner-facing monitor rows and the research evidence shown for an opportunity."""
from datetime import date
import json
from pathlib import Path

import pytest

from a_share_research.policy import models, research_cards


def test_display_groups_holdings_by_rendered_line_and_suppresses_only_the_single_own_code():
    # 2026-11-20 评估 519 的持仓、日跌和行业缺口。重复信号和相同分档缺口为最小变体。
    sanhua, zijin = '002050', '601899'
    drops = [models.DailyDropEscalation(code=code, change_pct='-3.50') for code in (sanhua, zijin)]
    tiers = [models.TierReviewEscalation(code=code, gap_action='reconcile_tier') for code in (sanhua, zijin)]
    tier_gaps = [models.DataGap(code=code, field='tier', action_code='reconcile_tier') for code in (sanhua, zijin)]
    industry = models.DataGap(code=sanhua, field='industry_change_pct', action_code='supply_industry_comparison')
    snapshot = models.MonitorSnapshot.model_construct(
        holdings=[models.MonitorHoldingRow.model_construct(code=sanhua, name='三花智控'),
                  models.MonitorHoldingRow.model_construct(code=zijin, name='紫金矿业')],
        account=models.MonitorAccountSummary.model_construct(),
        escalations=[*drops, models.DailyDropEscalation(code=sanhua, change_pct='-3.51'), *tiers],
        data_gaps=[*tier_gaps, industry],
    )
    assert [tier.dedup_key for tier in tiers] == [gap.dedup_key for gap in tier_gaps]
    assert tiers[0].dedup_key != tiers[1].dedup_key
    urgent = ('三花智控、紫金矿业', '当日涨跌 -3.50%，已到 -3% 提醒线')
    tier = ('三花智控、紫金矿业', '分档退出条件 · 核对各档状态和建仓时设置的退出路径')
    industry_text = '行业涨跌幅 · 补充同一交易日的行业涨跌幅'
    single = ('三花智控', industry_text)
    assert models.monitor_attention(snapshot) == dict(urgent=[urgent], review=[tier, single], watch=[], unverified=[])
    assert models.monitor_lines(snapshot) == [urgent, tier, single]
    assert models.monitor_lines(snapshot, own_code=sanhua) == [urgent, tier, ('', industry_text)]
    assert models.monitor_lines(snapshot, own_code=zijin) == [urgent, tier, single]


def _l3_holding(code, name, *conditions):
    rows = [dict(id=i, status=status, next_review=due, valid_for_action=True) for i, status, due in conditions]
    return models.MonitorHoldingRow.model_construct(code=code, name=name, l3=dict(contract='versioned', conditions=rows))


def test_watched_and_unverified_l3_wait_until_seven_days_before_review():
    # 2026-12-17 简报：东方电缆 #35 观察至 2027-04-30，紫金矿业 #46–#49 待核实至 2027-01/03，天天重复提醒。
    def snapshot(watch_due, pending_due):
        return models.MonitorSnapshot.model_construct(
            as_of='2026-12-17T20:39:26+08:00', account=models.MonitorAccountSummary.model_construct(), data_gaps=[],
            holdings=[_l3_holding('603606', '东方电缆', (35, 'watch', watch_due)),
                      _l3_holding('601899', '紫金矿业', (46, 'pending', pending_due), (47, 'not_triggered', None))],
            escalations=[models.L3Escalation(code='603606', condition_id=35, reason_code='l3_watch',
                                             as_of='2026-10-30', next_review=watch_due),
                         models.L3Escalation(code='601899', reason_code='l3_candidate', contract='versioned')])

    quiet = models.monitor_attention(snapshot('2027-04-30', '2027-03-31'))
    assert (quiet['review'], quiet['watch'], quiet['unverified']) == ([], [], [])
    near = models.monitor_attention(snapshot('2026-12-24', '2026-12-24'))
    assert near['watch'] == [('东方电缆', 'L3 条件 #35 观察中（资料截至 2026-10-30，下次复核 2026-12-24），无新增风险')]
    assert near['review'] == [('紫金矿业', 'L3 持仓论点待核实：有条件尚待核实')] and near['unverified'] == ['紫金矿业']
    # A pending condition without a review date would never come due, so it is never quiet.
    assert models.monitor_attention(snapshot('2027-04-30', None))['unverified'] == ['紫金矿业']


@pytest.mark.parametrize(('zone', 'expected'), [('测算支持区', True), ('中性区', False)])
def test_missing_stance_uses_the_research_support_zone(zone, expected):
    # 真实艾力斯研究卡；移除冻结立场，并用中性区构造对照。
    fixture = Path(__file__).parents[1] / 'policy/fixtures/monitor/research-card-stance.json'
    card = json.loads(fixture.read_text())['card']
    del card['stance_calc']
    card['current']['valuation']['v2']['zone'] = zone
    result = dict(status='ok', cards=[card], missing=[])
    research, prompts, _ = research_cards.summarize(result, [], date(2026, 11, 4))
    assert research['candidates'][0]['stance_action'] is None
    if expected:
        prompt, = prompts
        assert prompt['kind'] == 'research_opportunity'
        assert prompt['evidence']['stance_action'] is None
        assert '18.40%，处于测算支持区' in prompt['detail']
    else:
        assert not prompts


def test_stop_lines_merge_only_when_the_gap_wording_matches():
    # 6d392ab words each breach with its own gap to the line, so holdings at different gaps stay on their own
    # lines (each is a separate decision); holdings with the same wording still share one line.
    from decimal import Decimal
    from a_share_research.policy.models import PriceStopEscalation, group_monitor_lines

    def stop(code, price):
        return PriceStopEscalation(code=code, reason_code='price_stop_1', price=Decimal(price), stop_price=Decimal('10'))

    names = {'000963': '华东医药', '601899': '紫金矿业', '603606': '东方电缆'}
    lines = group_monitor_lines([stop('000963', '9.88'), stop('601899', '9.66'), stop('603606', '9.88')], names)
    assert lines == [('华东医药、东方电缆', '现价跌破第一档止损（低于止损线 1.2%）'),
                     ('紫金矿业', '现价跌破第一档止损（低于止损线 3.4%）')]
