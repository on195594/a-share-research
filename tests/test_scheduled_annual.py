"""Annual admission and acknowledged event delivery through the schedule tools."""
from contextlib import closing
import json
from pathlib import Path

import pytest

from a_share_research import api_keys, db, screening, service
from a_share_research.tools.registry import Context, ToolError, invoke
from support.batches import groups


@pytest.fixture
def annual(tmp_path, annual_clock):
    database = tmp_path / 'annual.db'
    with closing(db.migrate_database(database)) as conn:
        token = api_keys.create(conn, 'annual-schedule')
        ctx = Context(conn, database, api_keys.authenticate(conn, token))
        yield ctx, annual_clock


def run(ctx, job, slot):
    return invoke(ctx, 'schedule_run', {'job': job, 'slot': slot})['data']


def ack(ctx, row):
    return invoke(ctx, 'schedule_ack', {'run_id': row['run_id']})['data']


def test_daily_ticks_wait_for_third_sse_session_then_admit_once(annual):
    ctx, clock = annual
    conn = ctx.connection
    for day in ('2025-12-01', '2026-01-01', '2026-02-01', '2026-03-01', '2026-04-30',
                '2026-05-01', '2026-05-06', '2026-05-07', '2026-05-08', '2026-05-09', '2026-10-23'):
        clock[0] = day + 'T20:00:00+08:00'
        row = run(ctx, 'annual_submit', day)
        assert row['status'] == 'ready' and row['text'] == ''
        assert row['result']['created'] == (day == '2026-05-08')
        if day < '2026-05-08':
            assert row['result']['batch'] is None
        assert run(ctx, 'annual_submit', day) == row
        assert ack(ctx, row) == run(ctx, 'annual_submit', day)
    assert conn.execute('SELECT request_id FROM batches ORDER BY id DESC').fetchone()[0] == 'annual:2026'
    assert conn.execute('SELECT COUNT(*) FROM batches').fetchone()[0] == 1


def test_calendar_outage_retries_the_same_slot(annual, monkeypatch):
    from a_share_research.core.market_data import MarketDataError
    from a_share_research.market import CloseHistory

    ctx, _ = annual
    with monkeypatch.context() as patch:
        def unavailable(*args):
            raise MarketDataError('交易日历暂不可用')
        patch.setattr(CloseHistory, 'trading_days', unavailable)
        row = run(ctx, 'annual_submit', '2026-05-08')
        assert row['status'] == 'failed' and row['error_code'] == 'unavailable'
        assert ctx.connection.execute('SELECT count(*) FROM batches').fetchone()[0] == 0
    retry = run(ctx, 'annual_submit', '2026-05-08')
    assert retry['run_id'] == row['run_id'] and retry['result']['created']


def test_first_tick_after_missed_may_only_admits_current_year(annual):
    ctx, clock = annual
    clock[0] = '2026-11-30T20:00:00+08:00'
    row = run(ctx, 'annual_submit', '2026-11-30')
    assert row['result']['created'] and row['result']['year'] == '2026'
    assert ctx.connection.execute('SELECT COUNT(*) FROM batches').fetchone()[0] == 1


def test_hourly_status_repeats_until_ack_and_delivers_new_events(annual):
    ctx, clock = annual
    conn = ctx.connection
    def hourly(stamp):
        clock[0] = stamp + ':30:00+08:00'
        return run(ctx, 'annual_status', stamp)

    assert ack(ctx, hourly('2026-11-01T09'))['text'] == ''
    batch_id = service.create_batch(conn, 'manual')
    sample = json.loads((Path(__file__).parent / 'data/batch-candidate-matrix.json').read_text())
    screening._save(conn, batch_id, status='frozen', step='research', as_of='20261030', frozen_at=clock[0],
                    universe={'rows': sample['rows']}, groups=groups(sample['rows'], small=[]))
    assert hourly('2026-11-01T11')['text'] == ''
    assert screening.tick(conn)
    assert conn.execute('SELECT count(*) FROM runs').fetchone()[0] == 0
    stored = service.annual_batch(conn, '2026')['batch']
    assert stored['status'] == 'frozen' and stored['error'] is None
    status = invoke(ctx, 'research_batch_annual_status', {'year': '2026'})['data']
    gap, = status['gaps']
    assert stored['research_gaps'] == [gap] and '生效政策尚未启用' in gap
    first, second = (hourly(f'2026-11-01T{hour}') for hour in (12, 13))
    assert first['text'] == second['text'] and gap in first['text']
    completed = second
    # Two different results are ready at once. A later acknowledgement of the older row
    # must retain both delivered events, including the one absent when that row was built.
    conn.execute("UPDATE batches SET status='failed' WHERE id=?", (batch_id,))
    failed = hourly('2026-11-01T15')
    assert '失败' in failed['text'] and gap in failed['text']
    ack(ctx, failed)
    clock[0] = '2026-11-01T15:31:00+08:00'
    ack(ctx, completed)
    assert ack(ctx, hourly('2026-11-01T16'))['text'] == ''
    conn.execute("UPDATE batches SET status='tracking' WHERE id=?", (batch_id,))
    assert ack(ctx, hourly('2026-11-01T17'))['text'] == ''

    # A different assistant still gets its first notification, and the next year starts fresh.
    token = api_keys.create(conn, 'other-assistant')
    other = Context(conn, ctx.database, api_keys.authenticate(conn, token))
    assert gap in run(other, 'annual_status', '2026-11-01T17')['text']
    next_year = hourly('2027-01-01T00')
    assert next_year['text'] == '' and not next_year['state'].get('seen')


def test_hourly_status_stuck_boundary_and_terminal_messages(annual):
    ctx, clock = annual
    conn = ctx.connection
    clock[0] = '2026-11-01T10:00:00+08:00'
    batch_id = service.create_batch(conn, 'manual')
    tail = '详情见批次页。\n'
    head = f'【年度初筛】2026 批次 #{batch_id}'
    for hour, status, body in [
        (10, 'queued', ''),
        (11, 'queued', '（排队中）创建超过 48 小时仍未完成，请查看 Research 服务。'),
        (12, 'failed', '（失败）失败：未记录原因。可通过研究工具手动重开年度批次。'),
        (13, 'frozen', ''),
    ]:
        clock[0] = f'2026-11-03T{hour}:00:00+08:00'
        conn.execute('UPDATE batches SET status=?,as_of=?,frozen_at=? WHERE id=?',
                     (status, '2026-11-02', clock[0] if status == 'frozen' else None, batch_id))
        row = run(ctx, 'annual_status', clock[0][:13])
        assert row['status'] == 'ready' and row['text'] == (head + body + '\n' + tail if body else '')
        ack(ctx, row)


def test_closed_batch_is_completed_not_stuck(annual):
    ctx, clock = annual
    batch_id = service.create_batch(ctx.connection, 'manual')
    clock[0] = '2026-11-03T12:00:00+08:00'
    ctx.connection.execute("UPDATE batches SET status='closed',as_of='2026-11-02',frozen_at=? WHERE id=?",
                           ('2026-11-02T11:30:00+08:00', batch_id))
    assert run(ctx, 'annual_status', '2026-11-03T12')['text'] == ''


def test_unadmitted_submit_expires_after_its_day(annual):
    ctx, clock = annual
    clock[0] = '2026-12-01T10:00:00+08:00'
    row = run(ctx, 'annual_submit', '2026-11-30')
    assert row['status'] == 'expired' and row['text'] == ''
    assert not ctx.connection.execute('SELECT id FROM batches').fetchone()


@pytest.mark.parametrize('job,slot', [('annual_status', '2026-11-01T10:00'), ('annual_status', '2026-05-08T21'),
                                      ('annual_submit', '2026-05')])
def test_annual_slots_must_be_canonical_and_started(annual, job, slot):
    ctx, _ = annual
    with pytest.raises(ToolError) as exc:
        run(ctx, job, slot)
    assert exc.value.code == 'invalid_arguments'
    assert not ctx.connection.execute('SELECT id FROM scheduled_runs').fetchone()
