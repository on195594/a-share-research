"""Slot, policy receipt and delivery contracts against isolated SQLite databases."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
from threading import Event

from fastapi.testclient import TestClient
import pandas as pd
import pytest

from a_share_research import api_keys, db, scans
from a_share_research.core.market_data import MarketDataResult
from a_share_research.policy import domain, registry, service as policy_service
from policy.helpers import holding_facts
from a_share_research.tools.registry import Context, ToolError, invoke
from support.mcp import ORIGIN, rpc
from support.policy import policy_input_book as ledger_book, scoped_parameters
from support.scans import CapturedSources

CARDS = Path(__file__).parent / 'policy/fixtures/monitor'
DAY = '2026-10-22'


@pytest.fixture
def context(policy_setup, monkeypatch):
    path, conn, principals, *_ = policy_setup
    clock = [DAY + 'T10:40:00+08:00']
    monkeypatch.setattr(db, 'now', lambda: clock[0])
    return Context(conn, path, principals['assistant']), clock


def with_stop_quote(capture, price='24.0'):
    # The two archived levels of the 000963 stop alert are evaluated against one fresh quote.
    now = datetime.fromisoformat(DAY + 'T10:31:00+08:00')
    holding = holding_facts(dict(code='000963', name='华东医药', stop_loss_15='24.824', stop_loss_20='23.364'),
                            now.date())
    quote = domain.PriceQuote(price=price, quote_date=DAY, quote_time='10:30:00', source='boundary-fixture')
    return capture.model_copy(update=dict(now=now, quote_day=now.date(), cycles=[holding], quotes={'000963': quote}))


@pytest.fixture
def stop_capture(monkeypatch):
    calls = []

    def capture(inputs, action, database, deadline):
        assert action == 'stop_alert'
        calls.append(inputs.previous_state.model_dump(mode='json'))
        return with_stop_quote(inputs)

    monkeypatch.setattr(policy_service, '_bounded_collect', capture)
    return calls


def run(ctx, job, slot):
    return invoke(ctx, 'schedule_run', dict(job=job, slot=slot))['data']


def ack(ctx, row):
    return invoke(ctx, 'schedule_ack', dict(run_id=row['run_id']))['data']


def receipt(ctx, row):
    return registry.evaluation(ctx.connection, ctx.principal, row['evaluation_id'])


def test_stop_delivered_state_and_replay(context, stop_capture):
    ctx, clock = context
    a, b, c = [DAY + 'T' + t for t in ('10:25', '10:30', '10:35')]
    first = run(ctx, 'stop_alert', a)  # Exactly 15 minutes remains eligible.
    assert first['status'] == 'ready' and '止损预警' in first['text']
    assert run(ctx, 'stop_alert', a) == first and len(stop_capture) == 1
    repeated = run(ctx, 'stop_alert', b)
    assert repeated['text'] == first['text'] and stop_capture == [{'levels': {}}, {'levels': {}}]
    evaluation = receipt(ctx, first)['result']
    assert first['text'] == evaluation['text']
    assert '按 a-share 的生效政策复核止损与 L3' in first['text']
    assert evaluation['alerts'] == [{'code': '000963', 'level': 'stop1'}]
    assert first['state'] == evaluation['state']
    saved = ack(ctx, repeated)
    clock[0] = DAY + 'T10:40:01+08:00'
    assert ack(ctx, repeated) == saved == run(ctx, 'stop_alert', b)
    after = run(ctx, 'stop_alert', c)
    assert after['text'] == '' and stop_capture[-1] == repeated['state']
    assert after['evaluation_id'] is None and after['state'] == repeated['state']
    assert run(ctx, 'stop_alert', a)['status'] == 'expired'  # A ready, undelivered stale alert.
    clock[0] = '2026-10-23T09:31:00+08:00'
    run(ctx, 'stop_alert', '2026-10-23T09:30')
    assert stop_capture[-1] == {'levels': {}}


def test_stop_state_is_private_even_with_same_job_and_slot(context, stop_capture):
    ctx, _ = context
    slot = DAY + 'T10:35'
    ack(ctx, run(ctx, 'stop_alert', slot))
    principal = api_keys.authenticate(ctx.connection, api_keys.create(ctx.connection, 'other'))
    other = Context(ctx.connection, ctx.database, principal)
    assert run(other, 'stop_alert', slot)['text'] and stop_capture == [{'levels': {}}, {'levels': {}}]


def test_concurrent_duplicate_collects_once(context, stop_capture, monkeypatch):
    ctx, _ = context
    inside, second, release = Event(), Event(), Event()
    capture = policy_service._bounded_collect

    def collect(*args, **kwargs):
        inside.set()
        assert release.wait(5)
        return capture(*args, **kwargs)

    monkeypatch.setattr(policy_service, '_bounded_collect', collect)

    def on_connection(mark=None):
        with closing(sqlite3.connect(ctx.database, isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            if mark:
                mark.set()
            return run(Context(conn, ctx.database, ctx.principal), 'stop_alert', DAY + 'T10:35')

    with ThreadPoolExecutor(2) as pool:
        one = pool.submit(on_connection)
        assert inside.wait(5)
        two = pool.submit(on_connection, second)
        assert second.wait(5)
        try:
            with pytest.raises(TimeoutError):
                two.result(timeout=.15)
        finally:
            release.set()
        assert one.result() == two.result()
    assert len(stop_capture) == 1


@pytest.mark.parametrize(('job', 'slot'), [
    ('stop_alert', DAY + 'T10:31'), ('stop_alert', DAY + 'T10:3'), ('stop_alert', DAY + 'T10:45'),
    ('daily_brief', '2026-02-30'), ('daily_brief', '20261022'), ('daily_brief', '2026-10-23'),
    ('advisor_scan', '2026-10-23'), ('advisor_weekly', '2025-W53'), ('advisor_weekly', '2026-W44'),
    ('advisor_weekly', '2026-W1'), ('benchmark', '2026-9'), ('benchmark', '2026-11'),
    ('annual_submit', '2026-11'), ('judgment_scoring', '2026-W44'), ('judgment_scoring', '2026-10-19'),
])
def test_invalid_or_future_slots_write_nothing(context, job, slot):
    ctx, _ = context
    with pytest.raises(ToolError) as exc:
        run(ctx, job, slot)
    assert exc.value.code == 'invalid_arguments'
    assert not ctx.connection.execute('SELECT 1 FROM scheduled_runs').fetchone()


@pytest.mark.parametrize(('job', 'slot'), [('stop_alert', DAY + 'T10:20'),
                                          ('daily_brief', '2026-10-21'), ('advisor_scan', '2026-10-21'),
                                          ('capital_decide', '2026-10-21')])
def test_expired_before_collection(context, job, slot):
    ctx, _ = context
    stale = run(ctx, job, slot)
    assert stale['status'] == 'expired' and bool(stale['text']) == (job != 'stop_alert')
    assert run(ctx, job, slot) == stale and not stale['activation_id'] and not stale['scan_id']
    assert not ctx.connection.execute('SELECT 1 FROM policy_evaluations UNION ALL SELECT 1 FROM scans').fetchone()
    with pytest.raises(ToolError, match='ready'):
        ack(ctx, stale)


@pytest.mark.parametrize('switch', [False, True])
def test_failed_evaluation_retries_on_new_activation(context, policy_setup, monkeypatch, switch):
    ctx, _ = context
    _, conn, _, manifest, active, *_ = policy_setup
    calls = []

    def capture(inputs, action, database, deadline):
        calls.append(inputs)
        inputs = with_stop_quote(inputs)
        if len(calls) == 1:
            inputs.quotes = {}
        return inputs

    monkeypatch.setattr(policy_service, '_bounded_collect', capture)
    failed = run(ctx, 'stop_alert', DAY + 'T10:35')
    assert failed['status'] == 'failed' and failed['error_code'] == 'unavailable'
    assert failed['evaluation_id'] is None  # Only alerts freeze a stop receipt.
    if switch:
        active = registry.activate(conn, manifest['identity'], expected_id=active['id'],
                                   request_id='switch', reason='new activation before retry')
    ready = run(ctx, 'stop_alert', failed['slot'])
    saved = receipt(ctx, ready)
    assert ready['status'] == 'ready' and ready['attempts'] == 2 and ready['activation_id'] == active['id']
    assert saved['request_id'].endswith(f":{active['id']}:2") and len(calls) == 2
    assert ready['text'] == saved['result']['text']


@pytest.mark.parametrize('switch', [True, False])
def test_interrupted_after_evaluation_recovers_on_current_activation(context, policy_setup, stop_capture, monkeypatch, switch):
    ctx, _ = context
    _, conn, _, manifest, active, *_ = policy_setup
    original = policy_service.evaluate_stop_alert

    def interrupt(*args):
        original(*args)
        raise KeyboardInterrupt

    monkeypatch.setattr(policy_service, 'evaluate_stop_alert', interrupt)
    with pytest.raises(KeyboardInterrupt):
        run(ctx, 'stop_alert', DAY + 'T10:35')
    assert conn.execute('SELECT status FROM scheduled_runs').fetchone()[0] == 'running'
    if switch:
        active = registry.activate(conn, manifest['identity'], expected_id=active['id'],
                                   request_id='interrupt-switch', reason='change before recovery')
    else:
        monkeypatch.setattr(policy_service, 'evaluate_stop_alert', original)
        ack(ctx, run(ctx, 'stop_alert', DAY + 'T10:30'))
    monkeypatch.setattr(policy_service, 'evaluate_stop_alert', original)
    ready = run(ctx, 'stop_alert', DAY + 'T10:35')
    assert ready['status'] == 'ready' and ready['activation_id'] == active['id'] and ready['attempts'] == 1
    assert len(stop_capture) == 2 and receipt(ctx, ready)['input']['previous_state'] == {'levels': {}}


def test_ack_ownership_and_running_conflict(context):
    ctx, _ = context
    scan = run(ctx, 'advisor_scan', DAY)
    assert scan['status'] == 'running' and scan['scan_id']
    with pytest.raises(ToolError) as exc:
        ack(ctx, scan)
    assert exc.value.code == 'conflict'
    token = api_keys.create(ctx.connection, 'different assistant')
    other = Context(ctx.connection, ctx.database, api_keys.authenticate(ctx.connection, token))
    with pytest.raises(ToolError) as exc:
        ack(other, scan)
    assert exc.value.code == 'not_found'
    ctx.connection.execute("UPDATE scans SET status='running' WHERE id=?", (scan['scan_id'],))
    scans.recover(ctx.connection)
    ready = run(ctx, 'advisor_scan', DAY)
    assert ready['status'] == 'ready' and 'scan' not in ready['result']
    assert scans.view(ctx.connection, ready['scan_id'])['status'] == 'failed'
    with pytest.raises(ToolError) as exc:
        ack(other, ready)
    assert exc.value.code == 'not_found'
    assert ack(ctx, ready)['status'] == 'acked'


def test_today_replays_ready_backlog_until_ack(context, policy_setup):
    ctx, clock = context
    bundle = policy_setup[-2]
    bundle.now = datetime.fromisoformat('2026-10-23T16:37:00+08:00')
    bundle.research_result = dict(status='ok', cards=[], missing=[])
    old = run(ctx, 'advisor_scan', DAY)
    clock[0] = '2026-10-23T16:37:00+08:00'
    waiting = run(ctx, 'advisor_scan', '2026-10-23')
    assert (waiting['slot'], waiting['status'], waiting['scan_id']) == (DAY, 'running', old['scan_id'])
    assert ctx.connection.execute('SELECT count(*) FROM scans').fetchone()[0] == 1
    scans.execute(ctx.connection, old['scan_id'], source=CapturedSources(), at=clock[0])
    late = run(ctx, 'advisor_scan', '2026-10-23')
    assert (late['slot'], late['status'], late['scan_id']) == (DAY, 'ready', old['scan_id'])
    assert run(ctx, 'advisor_scan', '2026-10-23') == late
    assert ctx.connection.execute('SELECT count(*) FROM scheduled_runs').fetchone()[0] == 1
    ack(ctx, late)
    today = run(ctx, 'advisor_scan', '2026-10-23')
    assert today['slot'] == '2026-10-23' and today['status'] == 'running' and today['scan_id'] != old['scan_id']


def test_weekly_filters_current_comparisons_separately(context, policy_setup):
    ctx, clock = context
    payload = json.loads((CARDS / 'research-cards.json').read_text())['response']
    for item in payload['cards']:
        if valuation := item['current']['valuation']:
            valuation['neutral_return_without_dividends'] = valuation['annual_returns']['中性']
    # Replay the captured holding membership and company cards through the shipping monitor.
    position = next(p for p in json.loads((CARDS / 'five-holding-snapshot.json').read_text())['holdings']
                    if p['code'] == '600900')
    name = next(c['name'] for c in payload['cards'] if c['code'] == position['code'])
    bundle = policy_setup[-2]
    bundle.now = datetime.fromisoformat('2026-11-02T15:00:00+08:00')
    bundle.quote_day = bundle.now.date()
    bundle.cycles = [holding_facts(position | dict(name=name, stop_loss_15='8.5', stop_loss_20='8'),
                                   bundle.quote_day)]
    bundle.research_result = payload | {'status': 'ok'}
    clock[0] = '2026-11-08T18:07:00+08:00'
    first = run(ctx, 'advisor_weekly', '2026-W45')
    assert first['status'] == 'ready', first['error']
    costs = [p for p in receipt(ctx, first)['result']['review_prompts'] if p['kind'] == 'opportunity_cost']
    assert len(costs) == 1 and first['result']['opportunity_costs'] == costs
    # The holding has no quote. The same typed signal reaches the delivered weekly text.
    assert first['result']['monitor_text'] in first['text']
    assert '待复核' in first['result']['monitor_text'] and name in first['result']['monitor_text']
    assert first['result']['weekly']['as_of'] == clock[0]
    ack(ctx, first)
    clock[0] = '2026-11-15T18:07:00+08:00'
    second = run(ctx, 'advisor_weekly', '2026-W46')
    assert second['result']['opportunity_costs'] == [] and second['state'] == first['state']


def test_daily_real_capture_over_mcp_then_next_day_lookup(context, monkeypatch, mcp_app):
    ctx, clock = context
    monkeypatch.setenv('PUBLIC_BASE_URL', ORIGIN)
    token = api_keys.create(ctx.connection, 'scheduled-mcp')
    app = mcp_app(ctx.database)
    with TestClient(app, base_url=ORIGIN) as client:
        def call(name, **args):
            body = rpc(client, token, 'tools/call', {'name': name, 'arguments': args}).json()
            result = body['result']
            assert not result.get('isError'), result
            return result['structuredContent']['data']

        # The shipping child reads the isolated empty bound ledger and needs no market connection.
        clock[0] = datetime.now(db.SHANGHAI).isoformat(timespec='seconds')
        slot = clock[0][:10]
        ready = call('schedule_run', job='daily_brief', slot=slot)
        assert ready['status'] == 'ready' and ready['evaluation_id']
        clock[0] = (datetime.fromisoformat(clock[0]) + timedelta(days=1)).isoformat()
        assert call('schedule_run', job='daily_brief', slot=slot) == ready
        assert call('schedule_ack', run_id=ready['run_id'])['status'] == 'acked'


def test_weekly_retry_reuses_digest_after_week_ends(context, monkeypatch):
    ctx, clock = context
    clock[0] = '2026-10-25T18:07:00+08:00'
    with monkeypatch.context() as patch:
        def unavailable(*args, **kwargs):
            raise registry.PolicyError('采集超时', 504)
        patch.setattr(policy_service, '_bounded_collect', unavailable)
        failed = run(ctx, 'advisor_weekly', '2026-W43')
    assert failed['status'] == 'failed' and failed['error_code'] == 'timeout'
    assert failed['result']['weekly']['as_of'] == clock[0] and failed['result']['opportunity_costs'] == []
    assert failed['text'].startswith('【研究周报】截至 2026-10-25T18:07\n')
    clock[0] = '2026-10-26T09:00:00+08:00'
    ready = run(ctx, 'advisor_weekly', '2026-W43')
    assert ready['status'] == 'ready' and ready['result']['weekly'] == failed['result']['weekly']
    assert ready['text'] == failed['text']


def test_actual_ledger_collector_reads_canonical_lines_without_writing_state(tmp_path, monkeypatch):
    from a_share_research import market
    for path, conn, principal, directory, sha in ledger_book(tmp_path):
        calls = []
        def quotes(codes):
            calls.append(codes)
            return {code: domain.PriceQuote(price='8.4', quote_date='2026-11-02', quote_time='10:30:00',
                                            source='structural') for code in codes}
        monkeypatch.setattr(market, 'fetch_current_price_quotes', quotes)
        before = list(conn.iterdump())
        capture = policy_service._read_capture(conn, policy_service.watermarks(conn), scoped_parameters(),
                                               'stop_alert', {'previous_state': {}})
        capture.now = datetime.fromisoformat('2026-11-02T10:31:00+08:00')
        value = policy_service._collect(capture, 'stop_alert', path)
        assert calls == [['600001']]
        assert policy_service._calculate('stop_alert', value).status == 'alerts'
        assert list(conn.iterdump()) == before
        capture.now = capture.now.replace(hour=12, minute=0)
        policy_service._collect(capture, 'stop_alert', path)
        assert len(calls) == 1


def test_provider_evidence_preserves_null_cells_without_rounding_and_sanitizes_errors(monkeypatch):
    from a_share_research.core.providers import tushare_financials
    amount = 0.1234567890123456  # Explicit precision boundary variant, not a financial assertion.
    frame = pd.DataFrame([dict(div_proc='实施', record_date='2026-09-17', ex_date=None,
                              pay_date=None, cash_div_tax=amount, stk_div=float('nan'))])
    response = MarketDataResult(frame, 'ok', 'tushare.dividend', '2026-11-11T15:35:00+08:00')
    class Provider:
        def __init__(self, **kwargs): pass
        def fetch_dividend_history(self, code): return response
    monkeypatch.setattr(tushare_financials, 'TushareDividendProvider', Provider)
    captured = policy_service._history('000963').model_dump(mode='json')
    assert captured['rows'][0]['cash_div_tax'] == amount and captured['rows'][0]['stk_div'] is None
    assert captured['fetched_at'] == response.fetched_at
    def fail(*args): raise RuntimeError('secret-provider-response')
    monkeypatch.setattr(Provider, 'fetch_dividend_history', fail)
    failed = policy_service._history('000963').model_dump(mode='json')
    assert failed['rows'] is None and failed['error_type'] == 'RuntimeError'
    assert 'secret' not in json.dumps(failed)


def test_ledger_daily_capture_keeps_events_and_provider_failure(tmp_path, monkeypatch):
    from a_share_research import market
    from a_share_research.policy.monitor_engine import DividendHistory
    from support.positions import batch, event, submit

    for path, conn, principal, directory, sha in ledger_book(tmp_path):
        book = conn, principal, directory, sha
        assert submit(book, batch(book, [event()]))['status'] == 'posted'
        now = datetime.fromisoformat('2026-11-02T15:35:00+08:00')
        monkeypatch.setattr(market, 'quote_session', lambda *_: '2026-11-02')
        monkeypatch.setattr(market, 'fetch_monitor_price_quotes', lambda codes, *a, **kw: ({c: None for c in codes}, None))
        monkeypatch.setattr(market, 'last_close', lambda *args: None)
        def unavailable(code):
            return DividendHistory(rows=None, source='tushare.dividend', status='failed', fetched_at=now,
                                   error_code='AUTH_MISSING')
        monkeypatch.setattr(policy_service, '_history', unavailable)
        before = list(conn.iterdump())
        capture = policy_service._read_capture(conn, policy_service.watermarks(conn), scoped_parameters(),
                                               'daily_brief', {})
        capture.now = now
        value = policy_service._collect(capture, 'daily_brief', path)
        assert value.research_result is None
        assert any(f.events for f in value.cycles)
        result = policy_service._calculate('daily_brief', value)
        assert result.dividends.failures[0].error_code == 'AUTH_MISSING'
        assert list(conn.iterdump()) == before
