"""Service-rendered advisor notifications from captured disclosures, cards and evaluations."""
from datetime import date
import json
from pathlib import Path

import pytest

from a_share_research.policy import research_cards
from a_share_research import disclosure_checks
from a_share_research.tools import advisor_text

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def prompts():
    card = json.loads((ROOT / 'tests/policy/fixtures/monitor/research-card-stance.json').read_text())['card']
    _, prompts, _ = research_cards.summarize({'status': 'ok', 'cards': [card], 'missing': []}, [], date(2026, 11, 4))
    return [p for p in prompts if p['kind'] == 'research_opportunity']


@pytest.mark.parametrize(('reason', 'label'), [
    ('checkpoint_deviated', '披露偏离预测区间'), ('add_trigger_missed', '加仓条件未达到'),
])
@pytest.mark.parametrize('held', [True, False])
def test_disclosure_notice_shows_detail_and_whether_it_is_held(reason, label, held):
    capture = json.loads((ROOT / 'tests/data/disclosure-checks.json').read_text())
    observation, = disclosure_checks.normalize_forecast(capture['tushare']['forecast']['603960.SH'], '603960')
    bounds = observation['values']['T.net_profit']
    # Rendering-only envelope around the captured disclosure, not a company judgment.
    detail = (f"归母净利润 {observation['period']}：披露区间 {bounds['low']}–{bounds['high']} 亿元；"
              f"业绩预告 {observation['announced']}")
    item = dict(code='603960', reason=reason, detail=detail, kind='disclosure_check')
    assert advisor_text.notice_line(item, {'603960'} if held else set()) == (
        f"- 603960（603960，{'持仓' if held else '未持仓'}）{label}：{detail}")
    assert '持仓未核实' in advisor_text.notice_line(item, None)


def test_scan_and_weekly_show_check_failures_gaps_and_open_events(conn, disclosure_replay):
    from support.scans import AT, CapturedSources, run_scan
    from support.valuation import BODY, assumptions

    from a_share_research import db, research_queries, scans, service, valuation
    code, _, source = disclosure_replay
    report_id = research_queries.company_card(conn, code)['report_id']
    body = json.loads(conn.execute('SELECT body FROM reports WHERE id=?', (report_id,)).fetchone()[0])
    body['valuation_calc'] = valuation.compute(assumptions(), BODY['table'], BODY['market_date'])
    conn.execute('UPDATE reports SET body=? WHERE id=?', (json.dumps(body, ensure_ascii=False), report_id))

    class Failure(CapturedSources):
        def valuation(self, requested):
            return super().valuation('603606') | {'ts_code': requested}  # Identity variant, as in test_scans.

        def disclosures(self, code, periods):
            raise RuntimeError('披露取数暂不可用')
    first = run_scan(conn, Failure(source.items))
    run_id, = first['summary']['queued_runs']
    conn.execute("UPDATE scans SET started_at='2026-09-20T18:00:00+08:00' WHERE id=?", (first['id'],))  # Outage variant.
    db.update_run(conn, run_id, status='failed', error='变体：研究失败', finished_at='2026-10-30T19:00:00+08:00')
    late = run_scan(conn, Failure(source.items))
    text = advisor_text.scan_text([late], set())
    assert '披露核对未完成' in text and f'{code} 披露取数暂不可用' in text
    assert f'{code} 2026-09-20 至 2026-09-30' in text and '公告未覆盖' in text
    weekly = advisor_text.render_weekly(json.loads(json.dumps(scans.weekly(conn, at=AT), default=str)))
    assert f'最后成功扫描：{late["started_at"][:16]}' in weekly
    assert '未覆盖区间' in weekly and f'其中披露核对失败 2 次（{code}）' in weekly
    assert '已纳入研究不等于风险排除' in weekly
    assert f'研究失败，可重试；重试任务 #{run_id}' in weekly
    service.retry_run(conn, run_id)
    assert '研究进行中' in advisor_text.render_weekly(json.loads(json.dumps(scans.weekly(conn, at=AT), default=str)))
    # Explicit association-missing variant: a projection failure has no report ID.
    unlinked_week = scans.weekly(conn, at=AT)
    for failure in unlinked_week['failures']:
        if failure.get('stage') == 'disclosure_checks':
            failure['report_id'] = None
    assert '报告 #pending' in advisor_text.render_weekly(unlinked_week)


def test_weekly_includes_opportunity_cost(conn):
    from support.scans import AT

    from a_share_research import scans

    cards_payload = json.loads((ROOT / 'tests/policy/fixtures/monitor/research-cards.json').read_text())['response']
    for item in cards_payload['cards']:
        if value := item['current']['valuation']:
            value['neutral_return_without_dividends'] = value['annual_returns']['中性']
    _, prompts, _ = research_cards.summarize(
        {'status': 'ok', 'cards': cards_payload['cards'], 'missing': []}, ['600900'], date(2026, 11, 2))
    opportunity_prompts = [p for p in prompts if p['kind'] == 'opportunity_cost']
    assert len(opportunity_prompts) == 1

    weekly_payload = json.loads(json.dumps(scans.weekly(conn, at=AT), default=str))
    output = advisor_text.render_weekly(weekly_payload, opportunity_prompts)
    assert '换仓机会成本复核 1 项：' in output
    assert opportunity_prompts[0]['detail'] in output
    assert '测算透支区' not in output.split('换仓机会成本复核')[1]
