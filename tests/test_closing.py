"""The evening run end to end: a real scan, evaluation and decision path over a structural book."""
from datetime import timedelta
import json

import pytest

from a_share_research import capital_decide, db, scans, service, worker
from a_share_research.policy import account_view, registry, service as policy_service
from a_share_research.tools import ToolError, advisor_text
from a_share_research.tools.registry import invoke
from support.scans import CapturedSources
from test_capital_decide import CLOSE, KEEP, account, offline_evaluation, scripted  # noqa: F401

DAY = CLOSE.date().isoformat()


@pytest.fixture
def evening(account, monkeypatch):  # noqa: F811
    ctx, _ = account
    clock = [CLOSE.replace(hour=21, minute=0)]
    monkeypatch.setattr(db, 'now', lambda: clock[0].isoformat())
    monkeypatch.setenv('PUBLIC_BASE_URL', 'https://stock.test')

    def step(day=DAY, **later):
        clock[0] += timedelta(**later)
        return invoke(ctx, 'schedule_run', dict(job='closing', slot=day))['data']

    def scan():
        row = ctx.connection.execute("SELECT id FROM scans WHERE status='queued'").fetchone()
        scans.execute(ctx.connection, row[0], source=CapturedSources(), at=clock[0].isoformat())

    return ctx, step, scan


def test_each_step_waits_for_the_one_before_and_one_message_ends_the_evening(evening, monkeypatch):
    ctx, step, scan = evening
    conn = ctx.connection
    first = step()
    assert first['status'] == 'running' and first['scan_id']
    assert not conn.execute('SELECT 1 FROM policy_evaluations UNION ALL SELECT 1 FROM capital_decision_tasks').fetchone()
    scan()
    deciding = step(minutes=1)
    assert deciding['status'] == 'running' and deciding['result']['evaluation_id'] == account_view.closing_evaluation(conn, DAY)['id']
    assert step(minutes=1) == deciding  # Polling repeats neither the evaluation nor the paid request.
    scripted(monkeypatch, [KEEP])
    assert worker.run_once(conn, 'fast')
    # The decision used the evening's evaluation instead of taking another.
    saved, = conn.execute("SELECT snapshot -> '$.evidence_refs.monitor_evaluation_ids' FROM capital_recommendations").fetchone()
    assert json.loads(saved) == [deciding['result']['evaluation_id']]
    assert conn.execute('SELECT count(*) FROM policy_evaluations').fetchone()[0] == 1
    done = step(minutes=1)
    assert done['status'] == 'ready' and done['evaluation_id'] == deciding['result']['evaluation_id']
    assert done['text'].startswith(f'📊 收盘复盘 {DAY[5:]}\n\n决定：维持，不调仓（#1）\n\n持仓没有需处理的提醒。')
    assert done['text'].endswith(f'复盘：https://stock.test/account/nav?day={DAY}#daily\n')
    assert '15000' not in done['text']
    acked = invoke(ctx, 'schedule_ack', dict(run_id=done['run_id']))['data']
    assert step(minutes=10) == acked


def test_failed_steps_are_named_and_a_failed_decision_is_not_paid_for_again(evening, monkeypatch):
    ctx, step, scan = evening
    conn = ctx.connection

    def unavailable(*args):
        raise registry.PolicyError('行情输入采集失败', 503)

    monkeypatch.setattr(policy_service, '_bounded_collect', unavailable)
    monkeypatch.setattr(capital_decide.runner_process, 'run_fast', lambda session: pytest.fail('no paid call'))
    step()
    scan()
    assert [step(minutes=1)['result']['attempts'] for _ in range(3)] == [1, 2, 3]
    assert worker.run_once(conn, 'fast')
    done = step(minutes=1)
    assert done['status'] == 'ready' and '决定：资金决定失败：行情输入采集失败' in done['text']
    assert '持仓评估未完成，今晚没有风险提醒，不代表没有风险：行情输入采集失败' in done['text']
    assert conn.execute('SELECT status FROM capital_decision_tasks').fetchall()[0][0] == 'failed'


def test_a_stuck_scan_neither_blocks_the_decision_nor_loses_its_notices(evening, monkeypatch):
    ctx, step, scan = evening
    conn = ctx.connection
    scan_id = step()['scan_id']
    assert step(minutes=29)['result'] is None
    assert step(minutes=2)['result']['decision_requested']
    scripted(monkeypatch, [KEEP])
    assert worker.run_once(conn, 'fast')
    done = step(minutes=1)
    assert done['status'] == 'ready' and '公告扫描未完成' in done['text'] and done['scan_id'] is None
    invoke(ctx, 'schedule_ack', dict(run_id=done['run_id']))
    scan()
    # The next evening still covers it, because nothing recorded it as delivered.
    row = dict(scan_id=scan_id)
    assert service.undelivered_scans(conn, ctx.principal, row) == [scan_id]


def test_an_undecided_evening_is_sent_before_the_last_trigger(evening):
    _, step, scan = evening
    step()
    scan()
    assert step(minutes=1)['status'] == 'running'
    assert step(minutes=88)['status'] == 'running'
    assert '资金决定仍在生成' in step(minutes=2)['text']


def test_a_weekday_without_trading_sends_only_disclosures(evening):
    ctx, step, scan = evening
    step(days=3, day='2026-11-30')
    scan()
    done = step(minutes=1, day='2026-11-30')
    assert done['status'] == 'ready' and '决定' not in done['text'] and '持仓' not in done['text'].replace('未持仓', '')
    assert not ctx.connection.execute('SELECT 1 FROM capital_decision_tasks').fetchone()


def test_message_shows_orders_refusals_and_how_long_a_reminder_stood():
    leg = dict(side='sell', code='601899', requested_shares=400, executed_shares=400, order=dict(limit_price=24.9))
    refused = dict(side='buy', code='600991', requested_shares=100, executed_shares=0, order=dict(limit_price=10))
    text = advisor_text.decision_text(dict(status='change', id=25, legs=[leg, refused], task=None), {'601899': '紫金矿业'}, None)
    assert text == '决定：调仓（#25）\n- 卖出 紫金矿业 400 股，挂 24.9 元\n- 买入 600991 100 股（已拒绝）'
    reminder = dict(code='000963', name='华东医药', text='现价跌破第一档止损（低于止损线 3.9%）', urgent=True, days=9, at_least=False)
    assert advisor_text.reminder_text(dict(status='ready', reminders=[reminder]), {}, None) == (
        '需处理 1 项：\n- 🚨 华东医药：现价跌破第一档止损（低于止损线 3.9%）（连续 9 个交易日）')


def test_a_call_before_the_evening_cannot_use_up_its_scan_or_its_waits(evening):
    ctx, step, _ = evening
    with pytest.raises(ToolError, match='未来'):
        step(hours=-9)
    assert not ctx.connection.execute('SELECT 1 FROM scheduled_runs UNION ALL SELECT 1 FROM scans').fetchone()
    assert step(hours=9)['status'] == 'running'
