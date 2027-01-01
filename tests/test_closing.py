"""The evening run end to end: a real scan, evaluation and decision path over a structural book."""
from copy import deepcopy
from datetime import date, timedelta
import json

import pytest

from a_share_research import capital_decide, capital_order_checks, db, market, ready_set, research_queries, scans, service, worker
from a_share_research.core.market_data import MarketDataError
from a_share_research.policy import account_view, registry, service as policy_service
from a_share_research.tools import ToolError, advisor_text, closing
from a_share_research.tools.registry import invoke
from support.scans import CapturedSources
from support.account_analysis import rewrite
from support.continuation import insert_captured_report
from test_capital_decide import (  # noqa: F401
    CLOSE, KEEP, SAMPLES, account, buy, funded_account, offline_evaluation, owner_correction, post_transfer, priced_buy,
    ready_account, scripted, trade,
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
    assert invoke(ctx, 'capital_recommendation', {'compact': False})['data']['recommendation'] == home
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
    assert done['text'].startswith(f'📊 收盘复盘 {DAY[5:]}\n\n决定：维持，不调仓（#1）\n账本：没有今天的成交；如有遗漏，补录后需重新发起决定\n\n持仓没有需处理的提醒。')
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


def test_new_distribution_withdraws_the_same_order_everywhere(ready_account, monkeypatch, web_module, owner_request):  # noqa: F811
    import pandas as pd

    from a_share_research.core.market_data import MarketDataResult
    from a_share_research.core.providers.tushare_financials import TushareDividendProvider

    ctx, step, scan = nightly(ready_account[0], monkeypatch)
    conn = ctx.connection
    decide(ctx, step, scan, monkeypatch, priced_buy(100))
    assert '挂 29.25 元' in step(minutes=1)['text']

    def originals():
        return [tuple(row) for row in conn.execute(
            'SELECT snapshot, proposal, ruling, state FROM capital_recommendations r '
            'LEFT JOIN capital_simulations s ON s.recommendation_id=r.id')]

    frozen = originals()
    requests = []

    def announced(self, code):
        assert not conn.in_transaction
        requests.append(code)
        # Published after the close-day snapshot, effective on the very last day of the order.
        frame = pd.DataFrame([dict(imp_ann_date='2026-11-28', ex_date='2026-12-07')])
        return MarketDataResult(frame, 'ok', 'tushare.dividend', db.now())

    monkeypatch.setattr(TushareDividendProvider, 'fetch_ex_dates', announced)
    assert applicability(ctx, web_module, owner_request)['status'] == 'current'
    assert not worker.run_once(conn, 'fast') and not requests
    assert '挂 29.25 元' in step(hours=11)['text']  # 08:03, before the day's check.
    assert '挂 29.25 元' not in step(minutes=90)['text']  # The worker was offline.
    assert not requests
    assert not worker.run_once(conn, 'fast')
    status = applicability(ctx, web_module, owner_request)
    assert status['status'] != 'current' and '2026-12-07' in status['reason'] and '除权除息' in status['reason']
    assert status['reason'] in web_module.capital_detail(owner_request('/capital/1'), 1).body.decode()
    pending = step(minutes=1)['text']
    assert status['reason'] in pending and '挂 29.25 元' not in pending
    step(hours=2)
    assert not worker.run_once(conn, 'fast')
    assert applicability(ctx, web_module, owner_request) == status
    assert requests == ['601899'] and originals() == frozen


@pytest.mark.parametrize('finish', [True, False], ids=['complete', 'outside-entry'])
def test_pending_message_reports_progress_in_ruling_order(funded_account, monkeypatch, finish):  # noqa: F811
    ctx, step, scan = nightly(funded_account(), monkeypatch)
    proposal = priced_buy(100)
    proposal['holdings'] = {'600990': dict(reason='换仓')}
    # Proposed buy first, ruled sale first. The two fills must not be zipped to the wrong legs.
    proposal['changes'][0]['legs'].append(dict(side='sell', code='600990', shares=500))
    decide(ctx, step, scan, monkeypatch, proposal)
    initial = step(minutes=1)
    assert initial['text'].index('500 股，挂 30.0 元') < initial['text'].index('100 股，挂 29.25 元')
    step(hours=62)  # Monday morning: refresh the calendar before looking for fills.
    assert not worker.run_once(ctx.connection, 'fast')
    sale = dict(kind='sell', code='600990', shares=500, price=30, occurred_at='2026-11-30T09:50:00+08:00')
    trade(ctx, 1, 50, 29, cash=120545, extra=[sale])
    before = work(ctx.connection)
    partial = step(minutes=1)
    assert partial == step(minutes=1) and work(ctx.connection) == before
    rec = invoke(ctx, 'capital_recommendation', {'compact': False})['data']['recommendation']
    assert rec['applicability']['status'] == 'current'
    assert '剩余 50 股' in rec['trade_notice']
    assert '30.0 元' not in partial['text']
    buy_line = next(line for line in partial['text'].splitlines() if '买入' in line)
    assert '已成交 50 股' in buy_line and '剩余 50 股' in buy_line and '29.25 元' in buy_line

    if finish:
        trade(ctx, 2, 50, 29, held=100, cash=119095, at='2026-11-30T10:30:00+08:00')
    else:
        deposit = dict(kind='deposit', cash=1, occurred_at='2026-11-30T10:30:00+08:00')
        trade(ctx, 2, 0, 0, held=50, cash=120546, extra=[deposit])
    final = step(minutes=1)
    assert ('无需再下单' if finish else '已不适用') in final['text']
    assert '29.25 元' not in final['text'] and '剩余 50 股' not in final['text']
    acked = invoke(ctx, 'schedule_ack', dict(run_id=initial['run_id']))['data']
    assert step(minutes=1) == acked and acked['text'] == final['text']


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

    condition = update(rewrite(retire_l3_ids=[]))['snapshot']['l3_conditions'][0]
    proposal = buy(100)
    proposal['holdings'] = {'600990': dict(reason='核验')}
    proposal['changes'][0]['legs'] = [dict(side=side, code=code, shares=100)]
    decide(ctx, step, scan, monkeypatch, proposal)
    assert applicability(ctx, web_module, owner_request)['status'] == 'current'
    assert '决定：调仓（#1）' in step(minutes=1)['text']

    for status in ('watch', 'triggered'):
        update(dict(kind='l3', id=condition['id'], status=status, as_of=DAY, evidence='structural', evidence_cadence='quarterly'))
        now, text = applicability(ctx, web_module, owner_request), step(minutes=1)['text']
        assert '持仓评估已失效' not in text  # The update refreshed the evaluation; the plan still may not be placed.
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
    past = '2026-10-01T09:00:00+08:00'
    ctx.connection.execute('UPDATE runs SET created_at=?, finished_at=?', (past, past))
    ctx.connection.execute('UPDATE reports SET created_at=?', (past,))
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
    asked = step(minutes=1)['result']
    # Evaluation and decision both read the report that arrived in between.
    assert asked['decision_requested'] and asked['refreshed']
    newest, = conn.execute('SELECT id FROM reports WHERE run_id=?', (run['id'],)).fetchone()
    assert account_view.closing_evaluation(conn, DAY).snapshot.research['holdings'][0]['report_id'] == newest
    scripted(monkeypatch, [KEEP | dict(holdings={code: dict(reason='核验')})])
    assert worker.run_once(conn, 'fast')
    refs = json.loads(conn.execute("SELECT snapshot -> '$.evidence_refs' FROM capital_recommendations").fetchone()[0])
    assert newest in refs['report_ids'] and refs['monitor_evaluation_ids'] == [asked['evaluation_id']]
    done = step(minutes=1)
    assert done['status'] == 'ready' and '持仓）' in done['text'] and '等证据' in done['text']
    assert done['state']['reviews'] == [run['id']] and '本次决定未纳入' not in done['text']
    invoke(ctx, 'schedule_ack', dict(run_id=done['run_id']))
    assert scans.untold_reviews(conn) == []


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


@pytest.mark.parametrize('new', [None, 'research', 'reminder', 'cash', 'trade'])
def test_only_a_new_fact_reopens_the_last_decision(in_question, monkeypatch, new):
    ctx, step, scan, code = in_question
    conn = ctx.connection
    db.create_run(conn, code, status='failed', created_at=f'{DAY}T09:00:00+08:00')  # The stop is not researched again.
    batch, = conn.execute('SELECT max(id) FROM account_batches').fetchone()
    report, = conn.execute('SELECT max(id) FROM reports').fetchone()
    if new == 'research':
        report = conn.execute('SELECT max(id) FROM reports WHERE company_key=?', (code,)).fetchone()[0] - 1
    scope, = conn.execute('SELECT account_scope FROM account_books').fetchone()
    active = registry.read_activation(conn)
    snapshot = dict(
        account_scope=scope, identity=active['identity'], activation_id=active['id'], as_of='2026-11-26T21:00:00+08:00', holdings={}, posted_batch_id=0 if new == 'trade' else batch,
        evidence_refs=dict(report_ids=[report]),
        review_items=[] if new == 'reminder' else [dict(id='R1', code=code, dedup_key=[code, 'price_stop_1'])])
    conn.execute("INSERT INTO capital_recommendations(request_id,created_at,created_by,snapshot,proposal,ruling,close_day) "
                 "VALUES ('r',?,?,?,?,?,'2026-11-26')",
                 (snapshot['as_of'], ctx.principal.key_id, json.dumps(snapshot), json.dumps(KEEP),
                  json.dumps(dict(legs=[], cash_after=0, total_stop_risk_pct=0))))
    if new == 'cash':
        sha, = conn.execute('SELECT opening_evidence FROM account_books').fetchone()
        posted = invoke(ctx, 'account_submit', dict(account_id='fictional-asset-book', batch=dict(
            expected_version=1, evidence_hashes=[sha],
            events=[dict(kind='deposit', cash=1, occurred_at=CLOSE.replace(hour=14).isoformat())],
            snapshot=dict(positions={code: 500}, market_values={code: 11000}, cash=106996, total_assets=117996))))
        assert posted['data']['status'] == 'posted'
    step()
    scan()
    told = step(minutes=1)
    asked = conn.execute('SELECT count(*) FROM capital_decision_tasks').fetchone()[0]
    if new in ('research', 'reminder', 'cash'):
        assert told['result']['decision_requested'] and asked == 1
    else:
        assert told['status'] == 'ready' and not asked
        expected = '原建议 #1 已不适用' if new == 'trade' else '决定：没有新事实，不重新决定（上次是 #1）\n账本：没有今天的成交'
        assert expected in told['text']
        assert '第一档止损' in told['text'] and '重新发起决定' not in told['text']


@pytest.mark.parametrize('scenario', ['policy', 'expired', 'unplanned_trade', 'partial_fill'])
def test_unchanged_evening_reuses_original_applicability_and_rereads(ready_account, monkeypatch, web_module, owner_request,  # noqa: F811
                                                                   scenario):
    ctx, step, scan = nightly(ready_account[0], monkeypatch)
    conn = ctx.connection
    decide(ctx, step, scan, monkeypatch, priced_buy(100))
    invoke(ctx, 'schedule_ack', dict(run_id=step(minutes=1)['run_id']))

    monkeypatch.setattr(capital_decide.runner_process, 'run_fast', lambda session: pytest.fail('no paid call'))
    frozen = tuple(conn.execute('SELECT snapshot, proposal, ruling FROM capital_recommendations').fetchone())

    next_day = '2026-12-08' if scenario == 'expired' else '2026-11-30'
    days = 11 if scenario == 'expired' else 3
    monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: {CLOSE.date(), date.fromisoformat(next_day)})
    step(days=days, day=next_day)
    capital_order_checks.tick(conn)
    scan()
    ready = step(minutes=1, day=next_day)
    done = work(conn)
    assert ready['status'] == 'ready' and not ready['result']['decision_requested'] and ready['result']['unchanged_since'] == 1
    assert done[1] == 1

    if scenario == 'expired':
        status = applicability(ctx, web_module, owner_request)
        assert status['status'] == 'expired' and status['reason']
        assert f"原建议 #1 已不适用，{status['reason']}" in ready['text']
        assert '没有新事实' not in ready['text']
        assert step(minutes=1, day=next_day) == ready and work(conn) == done
    else:
        assert '决定：没有新事实，不重新决定（上次是 #1）' in ready['text']
        if scenario == 'policy':
            active = account_view.active_activation(conn)
            params = registry.read_version(conn, active['identity'])['parameters']
            identity = registry.register(conn, params | dict(drawdown_halt_amount=100))['identity']
            registry.activate(conn, identity, expected_id=active['id'], request_id='switch', reason='fixture')
        elif scenario == 'unplanned_trade':
            trade(ctx, 0, 50, 30.0, cash=13500)
        else:
            trade(ctx, 0, 50, 29.0, cash=13550)

        reread = step(minutes=1, day=next_day)
        status = applicability(ctx, web_module, owner_request)
        if scenario == 'partial_fill':
            assert status == dict(status='current', reason=None)
            assert '决定：没有新事实，不重新决定（上次是 #1）' in reread['text'] and '已不适用' not in reread['text']
        else:
            assert status['status'] == ('policy_changed' if scenario == 'policy' else 'ledger_changed') and status['reason']
            assert f"原建议 #1 已不适用，{status['reason']}" in reread['text']
            assert '没有新事实' not in reread['text']
        assert step(minutes=1, day=next_day) == reread and work(conn) == done
    assert tuple(conn.execute('SELECT snapshot, proposal, ruling FROM capital_recommendations').fetchone()) == frozen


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
    # Unmoved itself, yet a later report did move: that is not silence.
    newer = judgment | dict(stance='回避', report_id=9)
    assert advisor_text.scan_text([], set(), [kept | dict(newer=newer)]).endswith('等证据；此后的报告 #9 为：需要谨慎，回避')
    assert advisor_text.scan_text([], set(), [kept | dict(newer=judgment | dict(report_id=9))]) == ''
    assert '自动复核未完成' in advisor_text.scan_text([], set(), [kept | dict(status='failed', error='材料不足')])


def test_a_buy_signal_says_whether_an_independent_report_agrees(ready_account):  # noqa: F811
    conn = ready_account[0].connection
    report_id, = conn.execute("SELECT max(id) FROM reports WHERE code LIKE '601899%'").fetchone()

    def confidence(close):
        return closing._confidence(conn, dict(code='601899', evidence=dict(report_id=report_id, close=close)), DAY)

    assert confidence(1.0) == '现价满足两份独立报告的买入门槛' and confidence(999.0) == '两份独立报告未同时支持现价'
    conn.execute("UPDATE runs SET intent='continuation' WHERE id=(SELECT run_id FROM reports WHERE id=?)", (report_id,))
    assert confidence(1.0) == '尚无独立报告互证'


def late_review(in_question, monkeypatch, action='等证据'):
    """The review outlasts its hour, the decision is frozen without it, and it finishes before the message goes out."""
    ctx, step, scan, code = in_question
    conn = ctx.connection
    step()
    scan()
    step(minutes=1)
    run, = holding_run(conn)
    assert step(minutes=60)['result']['decision_requested']
    scripted(monkeypatch, [KEEP | dict(holdings={code: dict(reason='核验')})])
    assert worker.run_once(conn, 'fast')
    with monkeypatch.context() as later:
        now = db.now()
        later.setattr(db, 'now', lambda: now[:17] + '30' + now[19:])
        finish(conn, run['id'], action)
    return ctx, step, run['id']


def test_a_report_the_decision_did_not_read_is_named_beside_it(in_question, monkeypatch):
    _, step, _ = late_review(in_question, monkeypatch)
    text = step(minutes=1)['text']
    head = text.split('公告与研究')[0]
    assert '本次决定未纳入' in head and '以上提醒未纳入' in head and '等证据' in text


def test_reports_are_ordered_against_the_decision_by_number_not_by_clock(in_question, monkeypatch):
    ctx, _, run = late_review(in_question, monkeypatch)
    conn = ctx.connection
    report, = conn.execute('SELECT id FROM reports WHERE run_id=?', (run,)).fetchone()
    # Published while the decision's read was already open: finished before its recorded time, yet never read.
    conn.execute("UPDATE runs SET finished_at='2026-11-27T21:00:00+08:00' WHERE id=?", (run,))
    assert closing._unread(conn, 1) == {'600990': report}


def test_a_decision_that_cited_nothing_still_names_the_day_s_reports(in_question, monkeypatch):
    ctx, _, run = late_review(in_question, monkeypatch)
    conn = ctx.connection
    report, = conn.execute('SELECT id FROM reports WHERE run_id=?', (run,)).fetchone()
    for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='capital_recommendations'").fetchall():
        conn.execute(f'DROP TRIGGER {name}')
    conn.execute("UPDATE capital_recommendations SET snapshot=json_set(snapshot,'$.evidence_refs',json('{}'))")
    assert closing._unread(conn, 1) == {'600990': report}


def test_a_holding_still_being_researched_is_named_beside_the_decision(in_question, monkeypatch):
    ctx, step, scan, code = in_question
    conn = ctx.connection
    step()
    scan()
    step(minutes=1)
    step(minutes=60)
    scripted(monkeypatch, [KEEP | dict(holdings={code: dict(reason='核验')})])
    assert worker.run_once(conn, 'fast')
    sent = step(minutes=1)
    assert sent['status'] == 'ready' and '（研究中）的研究，本次决定未纳入' in sent['text']
    finish(conn, holding_run(conn)[0]['id'], '等证据')
    db.create_run(conn, code, 'manual')
    assert '，研究中）的研究，本次决定未纳入' in step(minutes=1)['text']


@pytest.mark.parametrize('recovered', [True, False])
def test_a_failed_refresh_cannot_pair_old_reminders_with_new_research(in_question, monkeypatch, recovered):
    ctx, step, scan, code = in_question
    conn = ctx.connection
    step()
    scan()
    step(minutes=1)
    finish(conn, holding_run(conn)[0]['id'], '等证据')

    def unavailable(*args):
        raise registry.PolicyError('行情输入采集失败', 503)

    with monkeypatch.context() as patch:
        patch.setattr(policy_service, '_bounded_collect', unavailable)
        asked = step(minutes=1)['result']
    assert asked['decision_requested'] and asked['refreshed'] is False
    if recovered:
        scripted(monkeypatch, [KEEP | dict(holdings={code: dict(reason='核验')})])
    else:
        monkeypatch.setattr(policy_service, '_bounded_collect', unavailable)
        monkeypatch.setattr(capital_decide.runner_process, 'run_fast', lambda _: pytest.fail('no paid call'))
    assert worker.run_once(conn, 'fast')
    done = step(minutes=1)
    assert len(holding_run(conn)) == 1
    if not recovered:
        assert '以上提醒未纳入' in done['text'] and '资金决定失败' in done['text']
        assert not conn.execute('SELECT 1 FROM capital_recommendations').fetchone()
        return
    assert '以上提醒未纳入' not in done['text'] and '本次决定未纳入' not in done['text']
    assert done['evaluation_id'] != asked['review_evaluation_id']
    assert done['evaluation_id'] == conn.execute(
        "SELECT snapshot ->> '$.evidence_refs.monitor_evaluation_ids[0]' FROM capital_recommendations").fetchone()[0]


def test_queued_decision_picks_up_a_timed_out_review_without_dispatching_again(in_question, monkeypatch):
    ctx, step, scan, code = in_question
    conn = ctx.connection
    step()
    scan()
    step(minutes=1)
    initial = step(minutes=60)['result']
    assert initial['decision_requested'] and not initial['refreshed']
    finish(conn, holding_run(conn)[0]['id'], '等证据')
    newest = research_queries.company_card(conn, code)['report_id']
    scripted(monkeypatch, [KEEP | dict(holdings={code: dict(reason='核验')})])
    assert worker.run_once(conn, 'fast')
    done = step(minutes=1)
    refs = json.loads(conn.execute("SELECT snapshot -> '$.evidence_refs' FROM capital_recommendations").fetchone()[0])
    assert refs['monitor_evaluation_ids'] == [done['evaluation_id']] and newest in refs['report_ids']
    assert account_view.current_monitor(conn).blind_report_ids[code] == newest
    assert done['result']['review_evaluation_id'] == initial['evaluation_id'] != done['evaluation_id']
    assert '未纳入' not in done['text'] and len(holding_run(conn)) == 1
    step(minutes=1)
    assert work(conn) == [2, 1, 1]


def test_first_candidate_report_arriving_during_pricing_stops_before_a_paid_call(evening, monkeypatch):
    ctx, step, scan = evening
    conn = ctx.connection
    step()
    scan()
    assert step(minutes=1)['result']['decision_requested']
    fetch = market.fetch_monitor_price_quotes

    def publish_while_pricing(*args, **kwargs):
        assert not conn.in_transaction
        finish(conn, db.create_run(conn, '601899', 'manual'), '等证据')
        return fetch(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(market, 'fetch_monitor_price_quotes', publish_while_pricing)
        patch.setattr(capital_decide.runner_process, 'run_fast', lambda _: pytest.fail('no paid call'))
        assert worker.run_once(conn, 'fast')
    failed = conn.execute('SELECT status, error FROM capital_decision_tasks').fetchone()
    assert failed['status'] == 'failed' and '研究报告又有更新' in failed['error']
    assert not conn.execute('SELECT 1 FROM capital_recommendations').fetchone()
    # An explicit retry uses the new candidate, without repeating the schedule or creating another decision task.
    invoke(ctx, 'capital_decision_request', {})
    scripted(monkeypatch, [KEEP])
    assert worker.run_once(conn, 'fast')
    refs = json.loads(conn.execute("SELECT snapshot -> '$.evidence_refs' FROM capital_recommendations").fetchone()[0])
    assert account_view.current_monitor(conn).blind_report_ids['601899'] in refs['candidate_report_ids']
    assert work(conn) == [2, 1, 1]


def test_a_message_read_again_shows_a_later_result_without_settling_it(in_question):
    ctx, step, scan, _ = in_question
    conn = ctx.connection
    step()
    scan()
    step(minutes=1)
    run, = holding_run(conn)
    step(minutes=60)
    first = step(minutes=31)
    assert '自动复核尚未完成' in first['text'] and first['state']['reviews'] == []
    finish(conn, run['id'], '等证据')
    again = step(minutes=1)
    # It shows the result beside the decision, and still owes it in case the first wording is what went out.
    assert '等证据' in again['text'] and '尚未完成' not in again['text'] and again['state']['reviews'] == []
    invoke(ctx, 'schedule_ack', dict(run_id=first['run_id']))
    assert [r['id'] for r in scans.untold_reviews(conn)] == [run['id']]


def test_a_review_and_the_report_that_followed_it_each_keep_their_own_words(in_question):
    ctx, step, scan, code = in_question
    conn = ctx.connection
    step()
    scan()
    step(minutes=1)
    finish(conn, holding_run(conn)[0]['id'], '回避')
    before = advisor_text.scan_text([], {code}, scans.untold_reviews(conn))
    finish(conn, db.create_run(conn, code, 'manual'), '现在分批')
    text = advisor_text.scan_text([], {code}, scans.untold_reviews(conn))
    newest = research_queries.company_card(conn, code)['report_id']
    assert '→ 回避' in before and text.startswith(before) and text[len(before):].startswith(f'；此后的报告 #{newest} 为：')
    assert text.endswith('，现在分批')


def test_old_scans_and_several_risks_of_one_company_are_worded_once_each():
    risks = [dict(code='600991', reason='major_risk', event_id=i, detail=f'公告{i}') for i in (1, 2)]
    told = dict(code='600991', reason='review_failed', run_id=7, detail='材料不足')
    text = advisor_text.scan_text([dict(status='done', summary={}, notify=[*risks, told])], set())
    assert '公告1' in text and '公告2' in text and '材料不足' not in text


@pytest.mark.parametrize('evening_after', ['expired', 'cooldown'])
def test_a_result_is_owed_until_a_message_that_carries_it_is_acknowledged(in_question, monkeypatch, evening_after):
    ctx, step, run = late_review(in_question, monkeypatch)
    conn = ctx.connection
    ready = step(minutes=1)
    assert ready['state']['reviews'] == [run]
    if evening_after == 'expired':
        conn.execute("UPDATE scheduled_runs SET status='expired',result=NULL,state=NULL")
    else:
        # The same kind of notice went out days ago; that never silences another result.
        conn.execute("UPDATE scans SET summary=json_set(summary,'$.notify',json(?))", (json.dumps(
            [dict(code='600990', reason='judgment_changed', notified_at=db.now())]),))
    assert [r['id'] for r in scans.untold_reviews(conn)] == [run]
    if evening_after == 'cooldown':
        invoke(ctx, 'schedule_ack', dict(run_id=ready['run_id']))
        assert scans.untold_reviews(conn) == []


def test_a_retry_replaces_the_failure_it_retried(in_question):
    ctx, step, scan, _ = in_question
    conn = ctx.connection
    step()
    scan()
    step(minutes=1)
    first, = holding_run(conn)
    db.update_run(conn, first['id'], status='failed', error='材料不足', finished_at=db.now())
    assert '材料不足' in advisor_text.scan_text([], set(), scans.untold_reviews(conn))
    retried = service.retry_run(conn, first['id'])
    finish(conn, retried, '等证据')
    outcome, = scans.untold_reviews(conn)
    assert (outcome['id'], outcome['status']) == (retried, 'done')


def risk(conn, scan_id, code, title, run_id=None):
    conn.execute("INSERT INTO scan_events(scan_id,code,doc_key,title,announced,url,kind,severity,detected_at,action,run_id) "
                 "VALUES (?,?,?,?,?,?,'major_risk',2,?,?,?)",
                 (scan_id, code, title, title, DAY, f'https://example.invalid/{title}', db.now(),
                  'queued_review' if run_id else 'deferred', run_id))


def test_a_review_that_could_not_judge_an_announcement_keeps_it_in_sight(account):  # noqa: F811
    conn = account[0].connection
    scan_id = conn.execute("INSERT INTO scans(status,requested_at,started_at) VALUES ('done',?,?) RETURNING id", (db.now(),) * 2).fetchone()[0]
    run = db.create_run(conn, '600991', 'scan-1-600991', intent='event_review')
    risk(conn, scan_id, '600991', '问询函', run)
    finish(conn, run, '等价格')
    outcome, = scans.untold_reviews(conn)
    pending = dict(status='done', summary={}, notify=[dict(code='600991', reason='pending_review')])
    text = advisor_text.scan_text([pending], set(), [outcome])
    assert '复核后仍无法判断公告影响，继续待核实：问询函' in text and '有新信息待核实' not in text
    # One that arrived after the review is still new information, not something it failed to judge.
    risk(conn, scan_id, '600991', '新公告')
    outcome, = scans.untold_reviews(conn)
    assert outcome['unresolved'] == ['问询函'] and '有新信息待核实' in advisor_text.scan_text([pending], set(), [outcome])


def test_a_buy_signal_is_withdrawn_once_a_newer_report_replaces_its_own(ready_account):  # noqa: F811
    conn = ready_account[0].connection
    prompt = dict(code='601899', evidence=dict(report_id=research_queries.company_card(conn, '601899')['report_id']))
    assert closing._still_current(conn, prompt)
    finish(conn, db.create_run(conn, '601899', 'manual', intent='blind_second_check'), '等证据')
    assert not closing._still_current(conn, prompt)


def test_only_an_ordinary_report_opens_an_automatic_check(ready_account, monkeypatch):  # noqa: F811
    conn = ready_account[0].connection
    code, later = '601899', '2099-01-01T00:00:00+08:00'
    scan_id = conn.execute("INSERT INTO scans(status,requested_at,started_at) VALUES ('done',?,?) RETURNING id", (db.now(),) * 2).fetchone()[0]
    finish(conn, db.create_run(conn, code, 'ordinary', intent='continuation'), '现在分批')

    def slot():
        card = research_queries.company_card(conn, code)
        evidence = ready_set.period_evidence(conn, card, date.fromisoformat(DAY))
        return evidence.status, evidence.auto_check_key(conn, code, later)

    status, key = slot()
    assert status == '缺独立二检' and key
    # The older report never read this announcement, and neither will the check: no further one is bought for it.
    risk(conn, scan_id, code, '问询函')
    conn.execute("UPDATE scan_events SET action='covered'")
    monkeypatch.setattr(db, 'now', lambda: '2098-01-01T00:00:00+08:00')
    check = db.create_run(conn, code, key, intent='blind_second_check')
    finish(conn, check, '现在分批')
    assert slot()[1] is None
    db.update_run(conn, check, identity='{"contract":35}')
    assert slot() == ('首卡未覆盖重大披露', None)


def test_ledger_reminder_asks_only_when_advice_was_open_and_no_trade_is_posted(evening, monkeypatch):
    ctx, step, scan = evening
    conn = ctx.connection

    def remind(day):
        return invoke(ctx, 'schedule_run', dict(job='ledger_check', slot=day))['data']['text']

    monkeypatch.setattr(closing, '_closes', lambda conn: [DAY, '2026-11-30'])
    leg = dict(side='buy', code='601899', shares=100)
    advice = dict(decision='change', changes=[dict(valid_until='2026-11-30', legs=[leg])])
    ruling = dict(legs=[dict(index=0, side='buy', code='601899', executed_shares=100)])
    assert closing.ledger_reminder(conn, '2026-11-30') == ''  # Nothing was advised.
    scope, = conn.execute('SELECT account_scope FROM account_books').fetchone()
    active = registry.read_activation(conn)
    snapshot = dict(account_scope=scope, identity=active['identity'], activation_id=active['id'],
                    as_of=f'{DAY}T15:00:00+08:00', holdings={})
    conn.execute("INSERT INTO capital_recommendations(request_id,created_at,created_by,snapshot,proposal,ruling,close_day) "
                 "VALUES ('r',?,?,?,?,?,?)",
                 (db.now(), ctx.principal.key_id, json.dumps(snapshot), json.dumps(advice), json.dumps(ruling), DAY))
    monkeypatch.setattr(db, 'now', lambda: '2026-11-30T19:40:00+08:00')
    assert '没有今天的成交' in remind('2026-11-30')
    assert closing.ledger_reminder(conn, '2026-12-01') == ''  # Not a close.
    monkeypatch.setattr(closing, '_trade_days', lambda *args: ['2026-11-30'])
    assert closing.ledger_reminder(conn, '2026-11-30') == ''
