"""Monthly admission and acknowledged event delivery through the schedule tools."""
from contextlib import closing

import pytest

from a_share_research import api_keys, db, service
from a_share_research.tools.registry import Context, ToolError, invoke

@pytest.fixture
def monthly(tmp_path, monkeypatch):
    database = tmp_path / 'monthly.db'
    with closing(db.connect(database)) as conn:
        token = api_keys.create(conn, 'monthly-schedule', role='assistant')
        ctx = Context(conn, database, api_keys.authenticate(conn, token), True)
        clock = ['2026-11-01T10:00:00+08:00']
        monkeypatch.setattr(db, 'now', lambda: clock[0])
        yield ctx, clock


def run(ctx, job, slot):
    return invoke(ctx, 'schedule_run', {'job': job, 'slot': slot})['data']


def ack(ctx, row):
    return invoke(ctx, 'schedule_ack', {'run_id': row['run_id']})['data']


def test_scheduled_submit_reuses_admission_and_final_text(monthly):
    ctx, _ = monthly
    month = '2026-11'
    row = run(ctx, 'monthly_submit', month)
    batch_id = service.monthly_batch(ctx.connection, month)['batch']['id']
    assert row['status'] == 'ready'
    assert row['text'] == (f'【月批】已发起 {month} 月度候选批次 #{batch_id}（排队中）；机械初筛冻结或失败时另行通知。\n')
    assert run(ctx, 'monthly_submit', month) == row
    assert ack(ctx, row) == run(ctx, 'monthly_submit', month)
    ctx.connection.execute("UPDATE batches SET status='failed' WHERE id=?", (batch_id,))
    token = api_keys.create(ctx.connection, 'other-schedule', role='assistant')
    other = Context(ctx.connection, ctx.database, api_keys.authenticate(ctx.connection, token), True)
    existing = run(other, 'monthly_submit', month)
    assert existing['text'] == f'【月批】{month} 已有批次 #{batch_id}（失败），按规则不再新建（失败批次也不自动重开）。\n'
    assert ctx.connection.execute('SELECT COUNT(*) FROM batches').fetchone()[0] == 1


def test_hourly_status_repeats_until_ack_and_delivers_new_events(monthly):
    ctx, clock = monthly
    conn = ctx.connection
    def hourly(stamp):
        clock[0] = stamp + ':30:00+08:00'
        return run(ctx, 'monthly_status', stamp)

    assert ack(ctx, hourly('2026-11-01T09'))['text'] == ''
    batch_id = service.monthly_batch(conn, '2026-11', submit=True)['batch']['id']
    conn.execute("UPDATE batches SET status='frozen', as_of='20261030', frozen_at=? WHERE id=?", (clock[0], batch_id))
    first, second = (hourly(f'2026-11-01T{hour}') for hour in (11, 12))
    head = f"【月批】2026-11 批次 #{batch_id}"
    assert first['text'] == second['text'] == head + '（已冻结）已完成，冻结于 2026-11-01T09:30，基准日 20261030。\n详情见批次页。\n'
    assert ack(ctx, second)['status'] == 'acked'
    silent = ack(ctx, hourly('2026-11-01T13'))
    assert silent['text'] == '' and silent['state'] == second['state']

    conn.execute("UPDATE batches SET status='tracking',error='基准行情缺失' WHERE id=?", (batch_id,))
    completed = hourly('2026-11-01T14')
    assert '跟踪中' in completed['text'] and '批次备注：基准行情缺失' in completed['text']
    # Two different results are ready at once. A later acknowledgement of the older row
    # must retain both delivered events, including the one absent when that row was built.
    conn.execute("UPDATE batches SET status='failed' WHERE id=?", (batch_id,))
    failed = hourly('2026-11-01T15')
    assert '失败' in failed['text']
    ack(ctx, failed)
    clock[0] = '2026-11-01T15:31:00+08:00'
    ack(ctx, completed)
    assert ack(ctx, hourly('2026-11-01T16'))['text'] == ''
    conn.execute("UPDATE batches SET status='tracking' WHERE id=?", (batch_id,))
    assert ack(ctx, hourly('2026-11-01T17'))['text'] == ''

    # A different assistant still gets its first notification, and the next month starts fresh.
    token = api_keys.create(conn, 'other-assistant', role='assistant')
    other = Context(conn, ctx.database, api_keys.authenticate(conn, token), True)
    assert run(other, 'monthly_status', '2026-11-01T17')['text'] == completed['text']
    next_month = hourly('2026-12-01T00')
    assert next_month['text'] == '' and not next_month['state'].get('seen')


def test_hourly_status_stuck_boundary_and_terminal_messages(monthly):
    ctx, clock = monthly
    conn = ctx.connection
    batch_id = service.monthly_batch(conn, '2026-11', submit=True)['batch']['id']
    tail = '详情见批次页。\n'
    head = f'【月批】2026-11 批次 #{batch_id}'
    for hour, status, body in [
        (10, 'queued', ''),
        (11, 'queued', '（排队中）创建超过 48 小时仍未完成，请查看 Research 服务。'),
        (12, 'failed', '（失败）失败：未记录原因。自动月批不自动重跑，需你决定是否在网页手动重开。'),
        (13, 'frozen', '（已冻结）已完成，冻结于 2026-11-03T13:00，基准日 2026-11-02。'),
    ]:
        clock[0] = f'2026-11-03T{hour}:00:00+08:00'
        conn.execute('UPDATE batches SET status=?,as_of=?,frozen_at=? WHERE id=?',
                     (status, '2026-11-02', clock[0] if status == 'frozen' else None, batch_id))
        row = run(ctx, 'monthly_status', clock[0][:13])
        assert row['status'] == 'ready' and row['text'] == (head + body + '\n' + tail if body else '')
        ack(ctx, row)


def test_closed_batch_is_completed_not_stuck(monthly):
    ctx, clock = monthly
    batch_id = service.monthly_batch(ctx.connection, '2026-11', submit=True)['batch']['id']
    clock[0] = '2026-11-03T12:00:00+08:00'
    ctx.connection.execute("UPDATE batches SET status='closed',as_of='2026-11-02',frozen_at=? WHERE id=?",
                           ('2026-11-02T11:30:00+08:00', batch_id))
    assert run(ctx, 'monthly_status', '2026-11-03T12')['text'].startswith(
        f'【月批】2026-11 批次 #{batch_id}（已结束）已完成，冻结于 2026-11-02T11:30')


def test_unadmitted_submit_expires_after_its_month(monthly):
    ctx, clock = monthly
    clock[0] = '2026-12-01T10:00:00+08:00'
    row = run(ctx, 'monthly_submit', '2026-11')
    assert row['status'] == 'expired' and row['text'] == '2026-11 的定时任务已跨月过期，本次未推送原时段正文。\n'
    assert not ctx.connection.execute('SELECT id FROM batches').fetchone()


@pytest.mark.parametrize('job,slot', [('monthly_status', '2026-11-01T10:00'), ('monthly_status', '2026-11-01T11'),
                                      ('monthly_submit', '2026-11-01')])
def test_monthly_slots_must_be_canonical_and_started(monthly, job, slot):
    ctx, _ = monthly
    with pytest.raises(ToolError) as exc:
        run(ctx, job, slot)
    assert exc.value.code == 'invalid_arguments'
    assert not ctx.connection.execute('SELECT id FROM scheduled_runs').fetchone()
