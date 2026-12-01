"""Monthly admission and mechanical screening recovery."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from threading import Barrier

import pytest

from a_share_research import batches, db, screening, service
from a_share_research.policy import registry
from support.policy import scoped_parameters


def test_concurrent_monthly_requests_are_one_batch(tmp_path):
    path = tmp_path / 'monthly.db'
    db.migrate_database(path).close()
    month = datetime.now(db.SHANGHAI).strftime('%Y-%m')
    barrier = Barrier(2)

    def submit():
        conn = db.migrate_database(path)
        barrier.wait()
        try:
            return service.monthly_batch(conn, month, submit=True)
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: submit(), range(2)))
    assert sum(r['created'] for r in results) == 1
    assert len({r['batch']['id'] for r in results}) == 1
    conn = db.migrate_database(path)
    row = conn.execute('SELECT * FROM batches').fetchone()
    assert batches.load(row)['rule'] == batches.NEW_RULE
    conn.execute("UPDATE batches SET status='failed',error='test interrupted' WHERE id=?", (row['id'],))
    assert service.monthly_batch(conn, month, submit=True)['batch']['status'] == 'failed'
    assert conn.execute('SELECT COUNT(*) FROM batches').fetchone()[0] == 1
    # Explicit manual retry after failure remains available, unlike automatic admission.
    assert service.create_batch(conn, 'manual-retry') != row['id']
    assert conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0] == 0
    conn.close()


@pytest.mark.parametrize('status', ['queued', 'screening', 'frozen', 'tracking', 'closed', 'failed'])
def test_existing_manual_batch_suppresses_automatic(tmp_path, status):
    conn = db.migrate_database(tmp_path / 'monthly.db')
    ident = service.create_batch(conn, 'manual')
    conn.execute('UPDATE batches SET status=? WHERE id=?', (status, ident))
    month = datetime.now(db.SHANGHAI).strftime('%Y-%m')
    result = service.monthly_batch(conn, month, submit=True)
    assert not result['created'] and result['batch']['id'] == ident
    if status == 'closed':
        with pytest.raises(service.RequestError):
            service.create_batch(conn, 'duplicate-closed-month')
    with pytest.raises(service.RequestError, match='不补跑'):
        service.monthly_batch(conn, '2020-01', submit=True)
    conn.close()


def test_shanghai_month_boundary_reads_utc_stamp(tmp_path):
    path = tmp_path / 'monthly.db'
    conn = db.migrate_database(path)
    # Time-only boundary inputs: UTC November ends while Shanghai December has begun.
    conn.execute("INSERT INTO batches(status,created_at,rule) VALUES ('failed','2026-11-30T16:00:00+00:00','{}')")
    reader = db.migrate_database(path)
    reader.execute('PRAGMA busy_timeout = 0')
    with db.transaction(conn):
        assert service.monthly_batch(reader, '2026-12')['batch']['status'] == 'failed'
        assert service.monthly_batch(reader, '2026-11')['batch'] is None
    reader.close()
    conn.close()


def test_monthly_tool_replays_web_batch_and_preserves_conflict(tmp_path):
    from a_share_research import api_keys
    from a_share_research.tools.registry import Context, ToolError, invoke

    path = tmp_path / 'monthly.db'
    conn = db.migrate_database(path)
    try:
        token = api_keys.create(conn, 'monthly-test')
        ctx = Context(conn, path, api_keys.authenticate(conn, token))
        month = datetime.now(db.SHANGHAI).strftime('%Y-%m')
        original = service.monthly_batch(conn, month, submit=True)['batch']['id']
        result = invoke(ctx, 'research_batch_monthly_request', {'month': month})['data']
        assert not result['created'] and result['batch_id'] == original
        assert result['status'] == 'queued' and result['path'] == f'/batches/{original}'
        with pytest.raises(ToolError) as error:
            invoke(ctx, 'research_batch_monthly_request', {'month': '2020-01'})
        assert (error.value.status, error.value.code) == (409, 'conflict')
        assert conn.execute('SELECT COUNT(*) FROM batches').fetchone()[0] == 1
    finally:
        conn.close()


def test_interrupted_screening_keeps_the_same_failed_batch(tmp_path):
    from a_share_research import screening

    conn = db.migrate_database(tmp_path / 'monthly.db')
    month = datetime.now(db.SHANGHAI).strftime('%Y-%m')
    ident = service.monthly_batch(conn, month, submit=True)['batch']['id']
    conn.execute("UPDATE batches SET status='screening' WHERE id=?", (ident,))
    screening.recover(conn)
    receipt = service.monthly_batch(conn, month, submit=True)
    assert not receipt['created'] and receipt['batch']['id'] == ident
    assert receipt['batch']['status'] == 'failed' and receipt['batch']['error']
    assert not screening.tick(conn)
    assert conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0] == 0
    conn.close()


def test_queued_monthly_batch_cannot_start_in_a_later_month(tmp_path):
    from a_share_research import screening

    conn = db.migrate_database(tmp_path / 'late.db')
    ident = service.create_batch(conn, 'monthly:2020-01')
    assert screening.tick(conn)
    row = conn.execute('SELECT status,error FROM batches WHERE id=?', (ident,)).fetchone()
    assert row['status'] == 'failed' and '不使用后来数据补跑' in row['error']
    assert not screening.tick(conn)
    assert conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0] == 0
    conn.close()


def test_freeze_queues_blind_research_for_eligible_candidates_once(tmp_path, monkeypatch, caplog):
    conn = db.migrate_database(tmp_path / 'candidates.db')
    manifest = registry.register(conn, scoped_parameters(untradable_boards=['STAR']))
    registry.activate(conn, manifest['identity'], expected_id=0, request_id='test', reason='板块测试')
    batch_id = service.create_batch(conn, 'candidate-test')
    codes = ['601001', '601002', '688001', '601003', '601004']
    rows = [dict(code=f'{code}.SH', name=f'虚构公司{i}') for i, code in enumerate(codes)]
    result = dict(as_of='20261130', universe={}, q20=rows[:3], q5=[], s10=rows[3:], sq3=[])
    monkeypatch.setattr(screening, 'screen', lambda rule: result)

    # A blind report is usable. The same formal report in holdings mode cannot supply a blind card.
    for code, request in [(codes[1], {}), (codes[4], {'holdings_context': True})]:
        ident = db.create_run(conn, code, f'report-{code}', status='done', request=request)
        db.save_report(conn, ident, code, '虚构公司', '2025', True, None, {})
    replay_id = service.submit(conn, codes[0], f'batch{batch_id}:{codes[0]}', requester='screening-batch')
    # Exercise the real submission error for an idempotency key bound to conflicting contents.
    failure_key = f'batch{batch_id}:{codes[3]}'
    service.submit(conn, codes[3], failure_key, requester='screening-batch', question='冲突请求')

    assert screening.tick(conn)
    batch = batches.load(conn.execute('SELECT * FROM batches').fetchone())
    assert (batch['status'], batch['step'], batch['q20'], batch['s10']) == ('frozen', None, rows[:3], rows[3:])
    assert batch['universe']['research_gaps'] == ['601003.SH：请求编号已用于不同内容，请换一个编号']
    assert 'cannot submit research for 601003.SH' in caplog.text
    queued = conn.execute("SELECT * FROM runs WHERE status='queued' ORDER BY id").fetchall()
    assert [r['code'] for r in queued] == [codes[0], codes[3], codes[4]]
    assert queued[0]['id'] == replay_id
    for row in (queued[0], queued[-1]):
        request = json.loads(row['request'])
        assert row['kind'] == 'research' and request['question'] == '' and db.input_mode(request) == 'blind'
    conn.close()


def test_interrupted_candidate_submission_resumes_the_committed_freeze(tmp_path, monkeypatch):
    path = tmp_path / 'interrupted-freeze.db'
    conn = db.migrate_database(path)
    manifest = registry.register(conn, scoped_parameters())
    registry.activate(conn, manifest['identity'], expected_id=0, request_id='test', reason='中断测试')
    service.create_batch(conn, 'interrupted')
    rows = [{'code': '601001.SH', 'name': '虚构公司'}]
    monkeypatch.setattr(screening, 'screen', lambda rule: dict(as_of='20261130', universe={},
                        q20=[], q5=[], s10=rows, sq3=[]))
    submit = service.submit

    def interrupt(*args, **kwargs):
        reader = db.open(path, read_only=True)
        try:
            assert reader.execute('SELECT status,step FROM batches').fetchone()[:] == ('frozen', 'research')
        finally:
            reader.close()
        raise KeyboardInterrupt

    monkeypatch.setattr(service, 'submit', interrupt)
    with pytest.raises(KeyboardInterrupt):
        screening.tick(conn)
    monkeypatch.setattr(service, 'submit', submit)
    screening.recover(conn)
    assert screening.tick(conn)
    assert conn.execute('SELECT status,step FROM batches').fetchone()[:] == ('frozen', None)
    assert conn.execute('SELECT code,status FROM runs').fetchone()[:] == ('601001', 'queued')
    conn.close()
