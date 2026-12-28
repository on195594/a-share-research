"""The evening run end to end: a real scan, evaluation and decision path over a structural book."""
from copy import deepcopy
from datetime import timedelta
import json

import pytest

from a_share_research import capital_decide, db, market, scans, service, worker
from a_share_research.core.market_data import MarketDataError
from a_share_research.policy import account_view, registry, service as policy_service
from a_share_research.tools import ToolError, advisor_text, closing
from a_share_research.tools.registry import invoke
from support.scans import CapturedSources
from support.account_analysis import rewrite
from support.continuation import insert_captured_report
from test_capital_decide import (  # noqa: F401
    CLOSE, KEEP, SAMPLES, account, buy, funded_account, offline_evaluation, owner_correction, post_transfer, priced_buy, ready_account, scripted,
)

DAY = CLOSE.date().isoformat()


def nightly(ctx, monkeypatch):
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


@pytest.fixture
def evening(account, monkeypatch):  # noqa: F811
    return nightly(account[0], monkeypatch)


def decide(ctx, step, scan, monkeypatch, proposal):
    step()
    scan()
    assert step(minutes=1)['result']['decision_requested']
    scripted(monkeypatch, [proposal])
    assert worker.run_once(ctx.connection, 'fast')


def applicability(ctx, web_module, owner_request):
    """One answer from the home page and the external MCP."""
    home = json.loads(web_module.home(owner_request('/', accept='application/json')).body)['recommendation']
    assert invoke(ctx, 'capital_recommendation', {})['data']['recommendation'] == home
    return home['applicability']


def work(conn):
    return [conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
            for table in ('policy_evaluations', 'capital_decision_tasks', 'scans')]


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

    def unavailable(*args):
        raise MarketDataError('交易日历暂不可用')

    scan_id = step()['scan_id']
    assert step(minutes=29)['result'] is None
    assert step(minutes=2)['result']['decision_requested']
    scripted(monkeypatch, [KEEP])
    assert worker.run_once(conn, 'fast')
    done = step(minutes=1)
    assert done['status'] == 'ready' and '公告扫描未完成' in done['text'] and done['scan_id'] is None
    scan()
    # Read again after the scan ended and without a market calendar, it still covers exactly what it covered.
    with monkeypatch.context() as offline:
        offline.setattr(market.CloseHistory, 'trading_days', unavailable)
        assert step(minutes=1) == done
    acked = invoke(ctx, 'schedule_ack', dict(run_id=done['run_id']))['data']
    assert step(minutes=1) == acked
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


@pytest.mark.parametrize('ready_first', [False, True])
@pytest.mark.parametrize('change', ['posting', 'reactivation'])
def test_an_undelivered_message_stops_repeating_what_no_longer_applies(ready_account, monkeypatch, web_module, owner_request,  # noqa: F811
                                                                       change, ready_first):
    ctx, step, scan = nightly(ready_account[0], monkeypatch)
    conn = ctx.connection
    decide(ctx, step, scan, monkeypatch, priced_buy(100))
    if ready_first:
        ready = step(minutes=1)
        assert '挂 29.25 元' in ready['text'] and '持仓没有需处理的提醒。' in ready['text']
        assert step(minutes=1) == ready
    done, frozen = work(conn), tuple(conn.execute('SELECT snapshot, proposal, ruling FROM capital_recommendations').fetchone())
    if change == 'posting':
        post_transfer(ctx, 0, [dict(kind='deposit', cash=123, occurred_at=CLOSE.replace(hour=14))], [], 15123)
    else:
        active = account_view.active_activation(conn)
        registry.activate(conn, active['identity'], expected_id=active['id'], request_id='again', reason='fixture')
    reason = applicability(ctx, web_module, owner_request)['reason']
    told = step(minutes=1)
    assert told['status'] == 'ready' and f'决定：#1 已不适用：{reason}' in told['text'] and '挂 ' not in told['text']
    assert '持仓评估已失效' in told['text'] and '持仓没有需处理的提醒' not in told['text']
    # Reading it again before the next open changes nothing, and neither reading started any work.
    assert step(hours=11) == told and work(conn) == done
    assert tuple(conn.execute('SELECT snapshot, proposal, ruling FROM capital_recommendations').fetchone()) == frozen
    acked = invoke(ctx, 'schedule_ack', dict(run_id=told['run_id']))['data']
    assert step(minutes=1) == acked


def test_an_undelivered_message_follows_the_owner_correction(ready_account, monkeypatch):  # noqa: F811
    ctx, step, scan = nightly(ready_account[0], monkeypatch)
    decide(ctx, step, scan, monkeypatch, priced_buy(100))
    assert '挂 29.25 元' in step(minutes=1)['text']
    invoke(ctx, 'capital_decision_correct', owner_correction())
    corrected = step(minutes=1)['text']
    assert '决定：调仓（#2）' in corrected and '200 股，挂 10.0 元' in corrected and '29.25' not in corrected


@pytest.mark.parametrize('side,code,holds', [('buy', '600990', False), ('sell', '600990', True), ('buy', '601899', True)])
def test_a_thesis_condition_under_watch_withdraws_only_plans_that_add_to_it(funded_account, monkeypatch, web_module, owner_request,  # noqa: F811
                                                                            side, code, holds):
    ctx, step, scan = nightly(funded_account(), monkeypatch)
    conn = ctx.connection
    cycle, sha = conn.execute('SELECT cycle_id, opening_evidence FROM account_analysis_history JOIN account_books USING(account_id)').fetchone()

    def update(change):
        version = invoke(ctx, 'account_cycle_analysis_current', dict(cycle_id=cycle))['data']['version']
        return invoke(ctx, 'account_cycle_analysis_update', dict(cycle_id=cycle, update=dict(
            expected_version=version, evidence_hashes=[sha], reason='structural', changes=[change])))['data']

    def refresh_monitor(request_id):
        invoke(ctx, 'policy_monitor', dict(request_id=request_id, expected_activation_id=account_view.active_activation(conn)['id']))

    condition = update(rewrite(retire_l3_ids=[]))['snapshot']['l3_conditions'][0]
    proposal = buy(100)
    proposal['holdings'] = {'600990': dict(reason='核验')}
    proposal['changes'][0]['legs'] = [dict(side=side, code=code, shares=100)]
    decide(ctx, step, scan, monkeypatch, proposal)
    assert applicability(ctx, web_module, owner_request)['status'] == 'current'
    assert '决定：调仓（#1）' in step(minutes=1)['text']

    for status in ('watch', 'triggered'):
        update(dict(kind='l3', id=condition['id'], status=status, as_of=DAY, evidence='structural', evidence_cadence='quarterly'))
        assert '持仓评估已失效' in step(minutes=1)['text']
        refresh_monitor(status)
        now, text = applicability(ctx, web_module, owner_request), step(minutes=1)['text']
        assert '持仓评估已失效' not in text  # The day's newer evaluation speaks again; the plan still may not.
        if holds:
            assert now == dict(status='current', reason=None) and '决定：调仓（#1）' in text
        else:
            assert now['status'] == 'ledger_changed' and '暂停加仓' in now['reason']
            assert f"决定：#1 已不适用：{now['reason']}" in text and '挂 ' not in text


def finish(conn, run_id, action):
    code, = conn.execute('SELECT code FROM runs WHERE id=?', (run_id,)).fetchone()
    body = deepcopy(SAMPLES[0]['body'])
    body['stance_calc'] = body['stance_calc'] | dict(action=action)
    body['summary'] = '付款安排还没定。其余见正文。'
    insert_captured_report(conn, run_id, code, '持仓样本', SAMPLES[0]['period'], True, SAMPLES[0]['verdict'], body)
    db.update_run(conn, run_id, status='done', finished_at=db.now())


@pytest.fixture
def in_question(funded_account, monkeypatch):  # noqa: F811
    """A holding under its first stop, last researched longer ago than the cooldown."""
    ctx, step, scan = nightly(funded_account(price_600990=22), monkeypatch)
    ctx.connection.execute("UPDATE runs SET created_at='2026-10-01T09:00:00+08:00'")
    return ctx, step, scan, '600990'


def holding_run(conn):
    return conn.execute("SELECT * FROM runs WHERE request_id GLOB 'holding-*'").fetchall()


def test_a_holding_in_question_is_researched_before_the_decision_and_reported_once(in_question, monkeypatch):
    ctx, step, scan, code = in_question
    conn = ctx.connection
    step()
    scan()
    assert 'decision_requested' not in step(minutes=1)['result']
    run, = holding_run(conn)
    # The report is asked for blind: neither the position nor the reminder reaches it.
    assert (run['code'], run['intent'], json.loads(run['request'])) == (code, 'blind_second_check', {})
    assert 'decision_requested' not in step(minutes=5)['result'] and len(holding_run(conn)) == 1
    finish(conn, run['id'], '等证据')
    assert step(minutes=1)['result']['decision_requested']
    scripted(monkeypatch, [KEEP | dict(holdings={code: dict(reason='核验')})])
    assert worker.run_once(conn, 'fast')
    done = step(minutes=1)
    assert done['status'] == 'ready' and '持仓）' in done['text'] and '等证据' in done['text']
    assert done['state']['reviews'] == [run['id']]
    invoke(ctx, 'schedule_ack', dict(run_id=done['run_id']))
    # The next scan finds the same result; a delivered message already told it.
    outcome = scans.review_outcome(conn, run['id'])
    assert [r['id'] for r in scans.completed_reviews(conn, None, db.now())] == [run['id']]
    assert outcome['code'] == code
    notice = dict(code=code, reason='judgment_changed', run_id=run['id'], change=outcome.get('change'))
    later = dict(status='done', summary={}, notify=[notice])
    assert advisor_text.scan_text([later], {code}, told={run['id']}) == ''


def test_a_review_that_does_not_finish_only_delays_the_decision(in_question):
    ctx, step, scan, _ = in_question
    step()
    scan()
    step(minutes=1)
    assert 'decision_requested' not in step(minutes=58)['result']
    assert step(minutes=2)['result']['decision_requested']
    text = step(minutes=30)['text']
    assert '自动复核尚未完成' in text and holding_run(ctx.connection)[0]['status'] == 'queued'


def test_a_recent_report_of_any_origin_keeps_a_standing_reminder_from_buying_another(in_question):
    ctx, step, scan, code = in_question
    conn = ctx.connection
    db.create_run(conn, code, status='failed', created_at=f'{DAY}T09:00:00+08:00')
    step()
    scan()
    assert step(minutes=1)['result']['reviews'] == [] and not holding_run(conn)


def test_a_review_message_names_the_stance_change_and_stays_quiet_about_unheld_companies_that_kept_theirs():
    judgment = dict(verdict='需要谨慎', zone='中性区', stance='等证据')
    moved = dict(id=1, code='603501', name='豪威集团', status='done', error=None, changed=True, judgment=judgment,
                 summary='付款安排还没定。其余见正文。', change=dict(before=judgment | dict(stance='等价格'), after=judgment))
    kept = moved | dict(id=2, changed=False, change=dict(before=judgment, after=judgment))
    pending = dict(status='done', summary={}, notify=[dict(code='603501', name='豪威集团', reason='pending_review')])
    assert advisor_text.scan_text([pending], set(), [moved]) == (
        '- 豪威集团（603501，未持仓）研究更新：研究结论未变：仍为“需要谨慎”。研究立场：等价格 → 等证据。依据：付款安排还没定。')
    assert advisor_text.scan_text([], set(), [kept]) == ''
    assert advisor_text.scan_text([], {'603501'}, [kept]) == '- 豪威集团（603501，持仓）自动复核完成，结论未变：需要谨慎，等证据'
    assert '自动复核未完成' in advisor_text.scan_text([], set(), [kept | dict(status='failed', error='材料不足')])


def test_a_buy_signal_says_whether_an_independent_report_agrees(ready_account):  # noqa: F811
    conn = ready_account[0].connection
    report_id, = conn.execute("SELECT max(id) FROM reports WHERE code LIKE '601899%'").fetchone()

    def confidence(close):
        return closing._confidence(conn, dict(code='601899', evidence=dict(report_id=report_id, close=close)), DAY)

    assert confidence(1.0) == '两次独立研究一致' and confidence(999.0) == '两次独立研究未同时支持现价'
    conn.execute("UPDATE runs SET intent='continuation' WHERE id=(SELECT run_id FROM reports WHERE id=?)", (report_id,))
    assert confidence(1.0) == '单次结论，待独立二检'
