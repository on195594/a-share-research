"""Annual admission and mechanical screening recovery."""
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from threading import Barrier

import pytest

from support.continuation import insert_captured_report
from a_share_research.report import BatchScreenRun, UserQuestionRun
from a_share_research import api_keys, batches, charts, db, research_queries, screening, service
from a_share_research.policy import registry
from a_share_research.tools.registry import Context, ToolError, invoke
from support.batches import LARGE_RULE, groups as tracked_groups
from support.policy import scoped_parameters
from support.templates import ENV

DATA = Path(__file__).parent / "data"
PRICES = json.loads((DATA / 'screen-prices.json').read_text())
HISTORICAL_RULE = LARGE_RULE | batches.NEW_RULE | {
    'small': batches.NEW_RULE['small'] | {'picks': 3, 'picks_per_industry': 1, 'mechanical_per_industry': 1},
}
V13_RULE = HISTORICAL_RULE | {'version': 'screen-v1.3'}
V12_RULE = HISTORICAL_RULE | {'version': 'screen-v1.2',
                              'small': HISTORICAL_RULE['small'] | {'mechanical_per_industry': 2}}


def test_concurrent_annual_requests_are_one_batch(tmp_path, annual_clock):
    path = tmp_path / 'annual.db'
    db.migrate_database(path).close()
    year = '2026'
    barrier = Barrier(2)

    def submit():
        conn = db.migrate_database(path)
        barrier.wait()
        try:
            return service.annual_batch(conn, year, submit=True)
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
    retry = service.request_batch(conn, 'web-owner', 'manual-retry')
    assert retry != row['id']
    assert service.annual_batch(conn, year)['batch']['id'] == retry
    assert conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0] == 0
    conn.close()


@pytest.mark.parametrize('status', ['queued', 'screening', 'frozen', 'tracking', 'closed'])
def test_existing_manual_batch_suppresses_automatic(tmp_path, status, annual_clock):
    conn = db.migrate_database(tmp_path / 'annual.db')
    ident = service.create_batch(conn, 'manual')
    conn.execute('UPDATE batches SET status=? WHERE id=?', (status, ident))
    year = '2026'
    result = service.annual_batch(conn, year, submit=True)
    assert not result['created'] and result['batch']['id'] == ident
    with pytest.raises(service.RequestError, match='本年度已有未失败批次'):
        service.request_batch(conn, 'web-owner', 'duplicate-year')
    with pytest.raises(service.RequestError, match='不补跑'):
        service.annual_batch(conn, '2020', submit=True)
    conn.close()


def test_shanghai_year_boundary_reads_utc_stamp(tmp_path):
    path = tmp_path / 'annual.db'
    conn = db.migrate_database(path)
    # Time-only boundary inputs: UTC December ends while Shanghai January has begun.
    conn.execute("INSERT INTO batches(status,created_at,rule) VALUES ('failed','2025-12-31T16:00:00+00:00','{}')")
    reader = db.migrate_database(path)
    reader.execute('PRAGMA busy_timeout = 0')
    with db.transaction(conn):
        assert service.annual_batch(reader, '2026')['batch']['status'] == 'failed'
        assert service.annual_batch(reader, '2025')['batch'] is None
    reader.close()
    conn.close()


def test_annual_tool_replays_existing_batch_and_preserves_conflict(tmp_path, annual_clock):
    from a_share_research import api_keys
    from a_share_research.tools.registry import Context, ToolError, invoke

    path = tmp_path / 'annual.db'
    conn = db.migrate_database(path)
    try:
        token = api_keys.create(conn, 'annual-test')
        ctx = Context(conn, path, api_keys.authenticate(conn, token))
        year = '2026'
        original = service.annual_batch(conn, year, submit=True)['batch']['id']
        result = invoke(ctx, 'research_batch_annual_request', {'year': year})['data']
        assert not result['created'] and result['batch_id'] == original
        assert result['status'] == 'queued' and result['path'] == f'/batches/{original}'
        assert result['status_text'] == '排队中'
        with pytest.raises(ToolError) as error:
            invoke(ctx, 'research_batch_annual_request', {'year': '2020'})
        assert (error.value.status, error.value.code) == (409, 'conflict')
        frozen_groups = tracked_groups([{'code': '600519.SH'}], small=[])
        conn.execute("UPDATE batches SET status='frozen',as_of='20261127',frozen_at=?,groups=? WHERE id=?",
                     (result['created_at'], json.dumps(frozen_groups), original))
        status = invoke(ctx, 'research_batch_annual_status', {'year': year, 'compact': False})['data']
        assert status['batch'] == {
            'id': original, 'status': 'frozen', 'created_at': result['created_at'],
            'error': None, 'frozen_at': result['created_at'], 'as_of': '20261127',
            'groups': frozen_groups, 'h1_meta': None, 'research_gaps': [],
        }
        assert conn.execute('SELECT COUNT(*) FROM batches').fetchone()[0] == 1
    finally:
        conn.close()


@pytest.mark.parametrize('tool,args', [
    ('research_batch_request', {'request_id': 'manual'}),
    ('research_batch_annual_request', {'year': '2026'}),
    ('schedule_run', {'job': 'annual_submit', 'slot': '2026-05-08'}),
])
def test_revocation_during_calendar_collection_blocks_batch_write(tmp_path, annual_clock, monkeypatch, tool, args):
    from contextlib import closing
    from a_share_research import api_keys
    from a_share_research.market import CloseHistory
    from a_share_research.tools.registry import Context, ToolError, invoke

    path = tmp_path / 'annual.db'
    with closing(db.migrate_database(path)) as conn:
        token = api_keys.create(conn, 'annual-revocation')
        ctx = Context(conn, path, api_keys.authenticate(conn, token))
        trading_days = CloseHistory.trading_days

        def revoke_during_calendar(history, start, end):
            with closing(db.open(path)) as owner:
                assert api_keys.revoke(owner, ctx.principal.key_id)
            return trading_days(history, start, end)

        monkeypatch.setattr(CloseHistory, 'trading_days', revoke_during_calendar)
        with pytest.raises(ToolError) as error:
            invoke(ctx, tool, args)
        assert (error.value.status, error.value.code) == (403, 'forbidden')
        assert conn.execute('SELECT count(*) FROM batches').fetchone()[0] == 0


@pytest.mark.parametrize('manual', [False, True])
def test_window_closes_during_calendar_collection(tmp_path, annual_clock, monkeypatch, manual):
    from contextlib import closing
    from a_share_research.market import CloseHistory

    annual_clock[0] = '2026-11-30T23:59:59+08:00'
    trading_days = CloseHistory.trading_days

    def cross_midnight(history, start, end):
        annual_clock[0] = '2026-12-01T00:00:00+08:00'
        return trading_days(history, start, end)

    monkeypatch.setattr(CloseHistory, 'trading_days', cross_midnight)
    with closing(db.migrate_database(tmp_path / 'annual.db')) as conn:
        if manual:
            with pytest.raises(service.RequestError, match='2026-11-30'):
                service.request_batch(conn, 'web-owner', 'manual')
        else:
            assert not service.annual_batch(conn, '2026', submit=True)['created']
        assert conn.execute('SELECT count(*) FROM batches').fetchone()[0] == 0


def test_interrupted_screening_reopens_after_failure(tmp_path, annual_clock):
    conn = db.migrate_database(tmp_path / 'annual.db')
    year = '2026'
    ident = service.annual_batch(conn, year, submit=True)['batch']['id']
    conn.execute("UPDATE batches SET status='screening' WHERE id=?", (ident,))
    screening.recover(conn)
    failed = service.annual_batch(conn, year)['batch']
    assert failed['id'] == ident and failed['status'] == 'failed' and failed['error']
    receipt = service.annual_batch(conn, year, submit=True)
    assert receipt['created'] and receipt['batch']['id'] != ident and receipt['batch']['status'] == 'queued'
    replay = service.annual_batch(conn, year, submit=True)
    assert not replay['created'] and replay['batch']['id'] == receipt['batch']['id']
    assert conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0] == 0
    conn.close()


def test_queued_annual_batch_cannot_start_in_a_later_year(tmp_path):
    conn = db.migrate_database(tmp_path / 'late.db')
    ident = service.create_batch(conn, 'annual:2020')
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
    result = dict(as_of='20261130', universe={}, groups=tracked_groups(rows[:3], small=rows[3:]))
    monkeypatch.setattr(screening, 'screen', lambda rule: result)

    # A blind report is usable. The same formal report in holdings mode cannot supply a blind card.
    for code, request in [(codes[1], {}), (codes[4], {'holdings_context': True})]:
        ident = db.create_run(conn, code, f'report-{code}', status='done', **UserQuestionRun(**request).db_fields())
        insert_captured_report(conn, ident, code, '虚构公司', '2025', True, None, {})
    replay_id = research_queries.enqueue_blind_run(conn, f'batch{batch_id}:{codes[0]}', code=codes[0],
                                                  requester='screening-batch', run_request=BatchScreenRun())
    # Exercise the real submission error for an idempotency key bound to conflicting contents.
    failure_key = f'batch{batch_id}:{codes[3]}'
    service.submit(conn, codes[3], failure_key, requester='screening-batch', question='冲突请求')

    assert screening.tick(conn)
    batch = batches.load(conn.execute('SELECT * FROM batches').fetchone())
    assert (batch['status'], batch['step'], batch['groups']['Q20']['candidates'], batch['groups']['S10']['candidates']) == ('frozen', None, rows[:3], rows[3:])
    assert batch['universe']['research_gaps'] == ['601003.SH：请求编号已用于不同内容，请换一个编号']
    assert 'cannot submit research for 601003.SH' in caplog.text
    queued = conn.execute("SELECT * FROM runs WHERE status='queued' ORDER BY id").fetchall()
    assert [r['code'] for r in queued] == [codes[0], codes[3], codes[4]]
    assert queued[0]['id'] == replay_id
    for row in (queued[0], queued[-1]):
        request = json.loads(row['request'])
        assert row['kind'] == 'research' and row['intent'] == 'batch_screen' and 'question' not in request and research_queries.input_mode(request) == 'blind'
    conn.close()


def test_interrupted_candidate_submission_resumes_the_committed_freeze(tmp_path, monkeypatch):
    path = tmp_path / 'interrupted-freeze.db'
    conn = db.migrate_database(path)
    manifest = registry.register(conn, scoped_parameters())
    registry.activate(conn, manifest['identity'], expected_id=0, request_id='test', reason='中断测试')
    service.create_batch(conn, 'interrupted')
    rows = [{'code': '601001.SH', 'name': '虚构公司'}]
    monkeypatch.setattr(screening, 'screen', lambda rule: dict(as_of='20261130', universe={},
                        groups=tracked_groups([], small=rows)))
    submit = research_queries.enqueue_blind_run

    def interrupt(*args, **kwargs):
        reader = db.open(path, read_only=True)
        try:
            assert reader.execute('SELECT status,step FROM batches').fetchone()[:] == ('frozen', 'research')
        finally:
            reader.close()
        raise KeyboardInterrupt

    monkeypatch.setattr(research_queries, 'enqueue_blind_run', interrupt)
    with pytest.raises(KeyboardInterrupt):
        screening.tick(conn)
    monkeypatch.setattr(research_queries, 'enqueue_blind_run', submit)
    screening.recover(conn)
    assert screening.tick(conn)
    assert conn.execute('SELECT status,step FROM batches').fetchone()[:] == ('frozen', None)
    assert conn.execute('SELECT code,status FROM runs').fetchone()[:] == ('601001', 'queued')
    conn.close()


@pytest.mark.parametrize('rule', [V12_RULE, V13_RULE], ids=['v12', 'v13'])
def test_small_simulation_shares_entry_prices_fees_and_cash_accounting(rule):
    codes = list(PRICES['entry']['prices'])
    batch = {'rule': rule, 'entry': PRICES['entry'], 'marks': {'latest': PRICES['mark']},
             'groups': tracked_groups([{'code': c} for c in codes[:2]], q5=codes[:2], l5=codes[:2],
                                      sq3=codes[2:3], sl3=codes[2:3])}
    assert screening.entry_codes(batch) == codes[:3]
    result = batches.returns(batch)['values']
    expected = batches.group_return(PRICES['entry'], PRICES['mark'], codes[2:3], 3, LARGE_RULE['cost'])
    assert result['SQ3'] == result['SL3'] == expected
    empty = batches.returns(batch | {'groups': batch['groups'] | tracked_groups(None, sq3=[], sl3=[])})['values']
    assert empty['SQ3'] == empty['SL3'] == pytest.approx(-LARGE_RULE['cost'])
    empty_sq3 = {'codes': [], 'seats': 3, 'candidates': []}
    values = batches.returns(batch | {'groups': batch['groups'] | {'SQ3': empty_sq3}})['values']
    assert values['SQ3'] == pytest.approx(-rule['cost'])
    legacy = batches.returns(batch | {'rule': LARGE_RULE, 'groups': {k:v for k,v in batch['groups'].items() if k in ('Q20','Q5','L5')}})['values']
    assert 'SQ3' not in legacy and 'SL3' not in legacy
    assert all(result[g] == legacy[g] for g in ('Q20', 'Q5', 'L5'))


@pytest.mark.parametrize('version', ['screen-v1.4', 'screen-v1.5'])
def test_all_s10_members_enter_and_score_even_outside_sq3(version):
    # Pool membership is an inline batch fixture; every simulated price is from the captured session.
    codes = list(PRICES['entry']['prices'])
    rows = [{'code': code} for code in codes]
    batch = {'rule': HISTORICAL_RULE | {'version': version}, 'entry': PRICES['entry'], 'marks': {'latest': PRICES['mark']},
             'groups': tracked_groups(rows[:1], q5=codes[:1], small=rows[1:], sq3=codes[1:2])}
    assert screening.entry_codes(batch) == codes
    values = batches.returns(batch)['values']
    assert values['S10'] == batches.group_return(PRICES['entry'], PRICES['mark'], codes[1:], len(codes) - 1, 0.002)
    assert values['SQ3'] == batches.group_return(PRICES['entry'], PRICES['mark'], codes[1:2], 3, 0.002)


@pytest.mark.parametrize('rule', [LARGE_RULE, V12_RULE, V13_RULE], ids=['v11', 'v12', 'v13'])
@pytest.mark.parametrize('status', batches.ENTERED)
def test_empty_pool_and_cash_returns(rule, status):
    for seats in (3, 5):
        assert batches.group_return(PRICES['entry'], PRICES['mark'], [], seats, LARGE_RULE['cost']) == pytest.approx(-0.002)
        assert batches.group_return(PRICES['entry'], PRICES['mark'], [], seats, 0) == 0
    assert batches.group_return(PRICES['entry'], PRICES['mark'], [], 0, LARGE_RULE['cost']) is None

    v13_empty = {'rule': V13_RULE, 'entry': PRICES['entry'], 'marks': {'latest': PRICES['mark']},
                 'groups': {'S10': {'codes': [], 'candidates': [], 'seats': 10}, 'L5': {'codes': [], 'seats': 5}}}
    v13_values = batches.returns(v13_empty)['values']
    assert v13_values['S10'] is None
    assert v13_values['L5'] == pytest.approx(-V13_RULE['cost'])

    batch = {'id': 1, 'status': status, 'created_at': '2026-09-18', 'rule': rule,
             'entry': PRICES['entry'], 'marks': {'latest': PRICES['mark']},
             'groups': tracked_groups([], q5=[], l5=[], sq3=[], sl3=[]), 'h1_meta': None}
    results = batches.returns(batch)
    groups = ['L5', 'Q5'] + (['SQ3', 'SL3'] if 'small' in rule else [])
    assert all(results['values'][g] == pytest.approx(-rule['cost']) for g in groups)
    assert results['values']['Q20'] is None
    performance = charts.batch_returns(batch, results, {})
    assert performance['groups']['rows'][0]['text'] == '-0.20%'
    assert performance['groups']['rows'][2]['text'] == '—'
    # Both legacy and dual-pool pages consume the same saved horizon result and pct macro.
    batch['marks']['horizons'] = {'6m': results}
    html = ENV.get_template('batch.html').render(batch=batch, results=results, performance=performance,
                                                 pools=[], names={}, frozen_by={})
    if status == 'closed':
        assert '模拟结束：全部期限收益已记录。' in html
        assert '约 30 分钟后自动重试' not in html
    assert '<td class="num">-0.20%</td>' in html
    for missing in ({'entry': None}, {'marks': {}}, {'marks': {'latest': None}}):
        assert batches.returns(batch | missing) is None
        assert charts.batch_returns(batch | missing, None, {}) is None


def _render_two_pools(small_rows):
    captured = json.loads((DATA / 'batch-candidate-matrix.json').read_text())
    batch = {'id': 1, 'status': 'tracking', 'entry': PRICES['entry'], 'created_at': '2026-12-01', 'as_of': '20261023',
             'rule': {'version': 'screen-v1.2', 'picks': 5, 'picks_per_industry': 2,
                      'small': {'picks': 3, 'picks_per_industry': 1}},
             'groups': tracked_groups(captured['rows'], q5=captured['q5'], small=small_rows),
             'universe': None, 'h1_meta':None, 'coverage': {}}
    pools = []
    for key,prefix,label in [('Q20','','大市值组'),('S10','small-','小市值组')]:
        pools.append(dict(candidates=batch['groups'][key]['candidates'], prefix=prefix, label=label,
                          selected=None, ranking=None, universe=None,
                          mechanical_codes=captured['q5'] if not prefix else [], description='',
                          mechanical_label='机械前三' if prefix else '机械前五',
                          mechanical_short='前三' if prefix else '前五',
                          overview=charts.batch_overview(batch,key), sparks={}, market_strip=None))
    return ENV.get_template('batch.html').render(
        batch=batch, pools=pools, names={r['code']: r['name'] for r in captured['rows']},
        results=None, performance=None, csrf='', frozen_by={})


def test_failed_task_remains_linked_without_report():
    captured = json.loads((DATA / 'batch-candidate-matrix.json').read_text())
    row = dict(captured['rows'][0], research_status='failed', report_id=None, verdict=None,
               run_id=987, research_error='失败状态变体')
    html = _render_two_pools([row])
    small_matrix = html.split('id="small-candidates"', 1)[1].split('</table>', 1)[0]
    assert 'href="/runs/987"' in small_matrix


@pytest.fixture
def annual(tmp_path, annual_clock):
    database = tmp_path / 'annual.db'
    with closing(db.migrate_database(database)) as conn:
        token = api_keys.create(conn, 'annual-schedule')
        ctx = Context(conn, database, api_keys.authenticate(conn, token))
        yield ctx, annual_clock


def _schedule_run(ctx, job, slot):
    return invoke(ctx, 'schedule_run', {'job': job, 'slot': slot})['data']


def _schedule_ack(ctx, row):
    return invoke(ctx, 'schedule_ack', {'run_id': row['run_id']})['data']


def test_daily_ticks_wait_for_third_sse_session_then_admit_once(annual):
    ctx, clock = annual
    conn = ctx.connection
    for day in ('2025-12-01', '2026-01-01', '2026-02-01', '2026-03-01', '2026-04-30',
                '2026-05-01', '2026-05-06', '2026-05-07', '2026-05-08', '2026-05-09', '2026-10-23'):
        clock[0] = day + 'T20:00:00+08:00'
        row = _schedule_run(ctx, 'annual_submit', day)
        assert row['status'] == 'ready' and row['text'] == ''
        assert row['result']['created'] == (day == '2026-05-08')
        if day < '2026-05-08':
            assert row['result']['batch'] is None
        assert _schedule_run(ctx, 'annual_submit', day) == row
        assert _schedule_ack(ctx, row) == _schedule_run(ctx, 'annual_submit', day)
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
        row = _schedule_run(ctx, 'annual_submit', '2026-05-08')
        assert row['status'] == 'failed' and row['error_code'] == 'unavailable'
        assert ctx.connection.execute('SELECT count(*) FROM batches').fetchone()[0] == 0
    retry = _schedule_run(ctx, 'annual_submit', '2026-05-08')
    assert retry['run_id'] == row['run_id'] and retry['result']['created']


def test_first_tick_after_missed_may_only_admits_current_year(annual):
    ctx, clock = annual
    clock[0] = '2026-11-30T20:00:00+08:00'
    row = _schedule_run(ctx, 'annual_submit', '2026-11-30')
    assert row['result']['created'] and row['result']['year'] == '2026'
    assert ctx.connection.execute('SELECT COUNT(*) FROM batches').fetchone()[0] == 1


def test_hourly_status_repeats_until_ack_and_delivers_new_events(annual):
    ctx, clock = annual
    conn = ctx.connection

    def hourly(stamp):
        clock[0] = stamp + ':30:00+08:00'
        return _schedule_run(ctx, 'annual_status', stamp)

    assert _schedule_ack(ctx, hourly('2026-11-01T09'))['text'] == ''
    batch_id = service.create_batch(conn, 'manual')
    sample = json.loads((DATA / 'batch-candidate-matrix.json').read_text())
    screening._save(conn, batch_id, status='frozen', step='research', as_of='20261030', frozen_at=clock[0],
                    universe={'rows': sample['rows']}, groups=tracked_groups(sample['rows'], small=[]))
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
    _schedule_ack(ctx, failed)
    clock[0] = '2026-11-01T15:31:00+08:00'
    _schedule_ack(ctx, completed)
    assert _schedule_ack(ctx, hourly('2026-11-01T16'))['text'] == ''
    conn.execute("UPDATE batches SET status='tracking' WHERE id=?", (batch_id,))
    assert _schedule_ack(ctx, hourly('2026-11-01T17'))['text'] == ''

    # A different assistant still gets its first notification, and the next year starts fresh.
    token = api_keys.create(conn, 'other-assistant')
    other = Context(conn, ctx.database, api_keys.authenticate(conn, token))
    assert gap in _schedule_run(other, 'annual_status', '2026-11-01T17')['text']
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
        row = _schedule_run(ctx, 'annual_status', clock[0][:13])
        assert row['status'] == 'ready' and row['text'] == (head + body + '\n' + tail if body else '')
        _schedule_ack(ctx, row)


def test_closed_batch_is_completed_not_stuck(annual):
    ctx, clock = annual
    batch_id = service.create_batch(ctx.connection, 'manual')
    clock[0] = '2026-11-03T12:00:00+08:00'
    ctx.connection.execute("UPDATE batches SET status='closed',as_of='2026-11-02',frozen_at=? WHERE id=?",
                           ('2026-11-02T11:30:00+08:00', batch_id))
    assert _schedule_run(ctx, 'annual_status', '2026-11-03T12')['text'] == ''


def test_unadmitted_submit_expires_after_its_day(annual):
    ctx, clock = annual
    clock[0] = '2026-12-01T10:00:00+08:00'
    row = _schedule_run(ctx, 'annual_submit', '2026-11-30')
    assert row['status'] == 'expired' and row['text'] == ''
    assert not ctx.connection.execute('SELECT id FROM batches').fetchone()


@pytest.mark.parametrize('job,slot', [('annual_status', '2026-11-01T10:00'), ('annual_status', '2026-05-08T21'),
                                      ('annual_submit', '2026-05')])
def test_annual_slots_must_be_canonical_and_started(annual, job, slot):
    ctx, _ = annual
    with pytest.raises(ToolError) as exc:
        _schedule_run(ctx, job, slot)
    assert exc.value.code == 'invalid_arguments'
    assert not ctx.connection.execute('SELECT id FROM scheduled_runs').fetchone()
