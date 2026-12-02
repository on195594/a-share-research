"""Monthly admission and mechanical screening recovery."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from pathlib import Path
from threading import Barrier

import pytest

from a_share_research import batches, charts, db, screening, service
from a_share_research.policy import registry
from support.policy import scoped_parameters
from support.templates import ENV

DATA = Path(__file__).parent / "data"
PRICES = json.loads((DATA / 'screen-prices.json').read_text())
MARKET = json.loads((DATA / 'screen-entry-market.json').read_text())
V13_RULE = batches.NEW_RULE | {'version': 'screen-v1.3'}
V12_RULE = batches.NEW_RULE | {'version': 'screen-v1.2',
                              'small': batches.NEW_RULE['small'] | {'mechanical_per_industry': 2}}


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


@pytest.mark.parametrize('rule', [V12_RULE, V13_RULE], ids=['v12', 'v13'])
def test_small_simulation_shares_entry_prices_fees_and_cash_accounting(rule):
    codes = list(PRICES['entry']['prices'])
    batch = {'rule': rule, 'entry': PRICES['entry'], 'marks': {'latest': PRICES['mark']},
             'q20': [{'code': c} for c in codes[:2]], 'q5': codes[:2], 'l5': {'codes': codes[:2]},
             'sq3': codes[2:3], 'sl3': {'codes': codes[2:3]}}
    assert screening.entry_codes(batch) == codes[:3]
    result = batches.returns(batch)['values']
    expected = batches.group_return(PRICES['entry'], PRICES['mark'], codes[2:3], 3, batches.RULE['cost'])
    assert result['SQ3'] == result['SL3'] == expected
    empty = batches.returns(batch | {'sq3': [], 'sl3': {'codes': []}})['values']
    assert empty['SQ3'] == empty['SL3'] == pytest.approx(-batches.RULE['cost'])
    legacy = batches.returns(batch | {'rule': batches.RULE})['values']
    assert 'SQ3' not in legacy and 'SL3' not in legacy
    assert all(result[g] == legacy[g] for g in ('Q20', 'Q5', 'L5'))


@pytest.mark.parametrize('version', ['screen-v1.4', 'screen-v1.5'])
def test_all_s10_members_enter_and_score_even_outside_sq3(version):
    # Pool membership is an inline batch fixture; every simulated price is from the captured session.
    codes = list(PRICES['entry']['prices'])
    rows = [{'code': code} for code in codes]
    batch = {'rule': batches.NEW_RULE | {'version': version}, 'entry': PRICES['entry'], 'marks': {'latest': PRICES['mark']},
             'q20': rows[:1], 'q5': codes[:1], 's10': rows[1:], 'sq3': codes[1:2]}
    assert screening.entry_codes(batch) == codes
    values = batches.returns(batch)['values']
    assert values['S10'] == batches.group_return(PRICES['entry'], PRICES['mark'], codes[1:], len(codes) - 1, 0.002)
    assert values['SQ3'] == batches.group_return(PRICES['entry'], PRICES['mark'], codes[1:2], 3, 0.002)


@pytest.mark.parametrize('seats', [3, 5])
def test_empty_group_with_seats_is_cash(seats):
    assert batches.group_return(PRICES['entry'], PRICES['mark'], [], seats, batches.RULE['cost']) == pytest.approx(-0.002)
    assert batches.group_return(PRICES['entry'], PRICES['mark'], [], seats, 0) == 0
    assert batches.group_return(PRICES['entry'], PRICES['mark'], [], 0, batches.RULE['cost']) is None


@pytest.mark.parametrize('rule', [batches.RULE, V12_RULE, V13_RULE], ids=['v11', 'v12', 'v13'])
@pytest.mark.parametrize('status', batches.ENTERED)
def test_cash_returns_render_while_missing_marks_and_zero_seats_stay_uncomputed(rule, status):
    batch = {'id': 1, 'status': status, 'created_at': '2026-09-18', 'rule': rule,
             'entry': PRICES['entry'], 'marks': {'latest': PRICES['mark']},
             'q20': [], 'q5': [], 'l5': {'codes': []}, 'sq3': [], 'sl3': {'codes': []}}
    results = batches.returns(batch)
    groups = ['L5', 'Q5'] + (['SQ3', 'SL3'] if 'small' in rule else [])
    assert all(results['values'][g] == pytest.approx(-rule['cost']) for g in groups)
    assert results['values']['Q20'] is None
    performance = charts.batch_returns(batch, results, {})
    assert performance['groups']['rows'][0]['text'] == '-0.20%'
    assert performance['groups']['rows'][2]['text'] == '—'
    assert '未计算' in performance['groups']['rows'][2]['tip']
    # Both legacy and dual-pool pages consume the same saved horizon result and pct macro.
    batch['marks']['horizons'] = {'6m': results}
    html = ENV.get_template('batch.html').render(batch=batch, results=results, performance=performance,
                                                 pools=[], names={}, frozen_by={})
    if status == 'closed':
        assert '模拟结束：全部期限收益已记录。' in html
        assert '约 30 分钟后自动重试' not in html
    assert '<td class="num">-0.20%</td>' in html
    assert '<td class="num">—</td>' in html
    for missing in ({'entry': None}, {'marks': {}}, {'marks': {'latest': None}}):
        assert batches.returns(batch | missing) is None
        assert charts.batch_returns(batch | missing, None, {}) is None


def test_csi1000_mapping_and_shared_total_return_entry_derivation():
    assert screening.PRICE_INDEX['H00852.CSI'] == '000852.SH'
    assert 'H00852.CSI' in batches.NEW_RULE['benchmarks']
    assert 'H00852.CSI' not in batches.RULE['benchmarks']
    # The same entry arithmetic is validated on captured CSI800/300 rows. No CSI1000
    # response is available offline; do not relabel another index's prices as CSI1000.
    for code in batches.RULE['benchmarks']:
        total = MARKET['index_daily'][code][0]
        price = MARKET['index_daily'][screening.PRICE_INDEX[code]][0]
        assert screening.benchmark_entry_point(total['pre_close'], price['open'], price['pre_close']) == (
            total['pre_close'] * price['open'] / price['pre_close'])


def _render_two_pools(small_rows):
    captured = json.loads((DATA / 'batch-candidate-matrix.json').read_text())
    batch = {'id': 1, 'status': 'tracking', 'entry': PRICES['entry'], 'created_at': '2026-12-01', 'as_of': '20261023',
             'rule': {'version': 'screen-v1.2', 'picks': 5, 'picks_per_industry': 2,
                      'small': {'picks': 3, 'picks_per_industry': 1}},
             'q20': captured['rows'], 'q5': captured['q5'], 'l5': None, 'universe': None,
             'selection': {'draft': {'picks': []}}, 's10': small_rows, 'coverage': {}}
    small = dict(batch, q20=small_rows, q5=[], selection={'draft': {'picks': []}},
                 rule=dict(batch['rule'], picks=3, picks_per_industry=1))
    pools = []
    for item, prefix, label in [(batch, '', '大市值组'), (small, 'small-', '小市值组')]:
        pools.append({'batch': item, 'prefix': prefix, 'label': label,
                      'description': '', 'mechanical_label': '机械前三' if prefix else '机械前五',
                      'mechanical_short': '前三' if prefix else '前五',
                      'draft': {}, 'overview': charts.batch_overview(item),
                      'sparks': {}, 'market_strip': None})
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
