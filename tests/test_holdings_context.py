"""Holdings-aware research (contract 12): gates, frozen snapshots and isolation from blind research.

Reports are the captured continuation records; a holdings-aware report is a marked copy of a real one
(only its run request gains holdings_context and a snapshot), never invented company data.
"""
from contextlib import closing
import json
from pathlib import Path
import sys

import pytest

from a_share_research.workspace import evidence_files
from a_share_research import api_keys, db, overview, reading, research, research_queries, service
from a_share_research.account import ledger
from a_share_research.research_tools import research_methods
from a_share_research.tools import Context
from a_share_research.tools.registry import invoke
from support import offline_scoring
from support.continuation import insert_report

offline = offline_scoring.load()

DATA = Path(__file__).with_name('data')
SNAPSHOT = {'code': '603606', 'frozen_at': '2026-11-26T10:00:00+08:00', 'status': 'unheld',
            'account': {'account_id': 'a', 'version': 3, 'source_updated_at': '2026-11-25T15:00:00+08:00'},
            'policy_gaps': []}


def _aware_copy(conn, report_id: int, created_at: str, snapshot=SNAPSHOT) -> int:
    """Marked variant: the same reviewed report, accepted later as holdings-aware research."""
    run_id = conn.execute('SELECT run_id FROM reports WHERE id=?', (report_id,)).fetchone()[0]

    def copy(table, row_id, changes):
        stored = [c[1] for c in conn.execute(f'PRAGMA table_xinfo({table})') if c[6] == 0 and c[1] != 'id']
        row = dict(conn.execute(f'SELECT {",".join(stored)} FROM {table} WHERE id=?', (row_id,)).fetchone()) | changes
        return conn.execute(f'INSERT INTO {table}({",".join(row)}) VALUES ({",".join("?" * len(row))})',
                            list(row.values())).lastrowid

    request = json.loads(conn.execute('SELECT request FROM runs WHERE id=?', (run_id,)).fetchone()[0] or '{}') or {}
    new_run = copy('runs', run_id, {'request_id': None, 'created_at': created_at, 'replay_of': None,
                                    'request': json.dumps(request | {'holdings_context': True,
                                                                     'holdings_snapshot': snapshot})})
    return copy('reports', report_id, {'run_id': new_run, 'created_at': created_at})


def _latest_blind(conn, code):
    return conn.execute(research_queries.LATEST_FORMAL_REPORT_ID, (code,)).fetchone()[0]


# ---------- permission gates ----------

def test_tool_research_uses_the_requested_holdings_context(conn, monkeypatch):
    blind = _latest_blind(conn, '603606')
    aware = _aware_copy(conn, blind, '2026-11-26T10:00:00+08:00')
    aware_run = conn.execute('SELECT run_id FROM reports WHERE id=?', (aware,)).fetchone()[0]
    monkeypatch.setattr(service.companies, 'company', lambda code: {'code': code, 'zwjc': '东方电缆'})
    token = api_keys.create(conn, 'holdings-research')
    context = Context(conn, Path('unused'), api_keys.authenticate(conn, token))
    calls = {
        'research_request': {'code': '603606', 'request_id': 'aware-1', 'holdings_context': True},
        'research_status': {'run_id': aware_run},
        'research_report': {'report_id': aware},
    }
    assert invoke(context, 'research_report', {'report_id': blind})['data']['input_mode'] == 'blind'
    assert invoke(context, 'research_report', {'report_id': aware})['data']['input_mode'] == 'holdings_context'
    assert invoke(context, 'research_status', {'run_id': aware_run})['data']['input_mode'] == 'holdings_context'
    queued = invoke(context, 'research_request', calls['research_request'])['data']
    request = json.loads(conn.execute('SELECT request FROM runs WHERE id=?', (queued['run_id'],)).fetchone()[0])
    # No ledger is bound in this database: the position is unknown, never presumed unheld.
    assert request['holdings_context'] is True and request['holdings_snapshot']['status'] == 'unverified'


def test_mcp_status_reads_blind_and_holdings_runs(conn, tmp_path, monkeypatch, mcp_app):
    from fastapi.testclient import TestClient

    from support.mcp import ORIGIN, tool_data, tool_error

    token = api_keys.create(conn, 'holdings-http')
    principal = api_keys.authenticate(conn, token)
    ctx = Context(conn, Path('unused'), principal)
    monkeypatch.setattr(service.companies, 'company', lambda code: {'code': code, 'zwjc': '东方电缆'})
    run = invoke(ctx, 'research_request', {'code': '603606', 'request_id': 'aware',
                                           'holdings_context': True})['data']['run_id']
    invoke(ctx, 'research_request', {'code': '603606', 'request_id': 'blind'})
    with TestClient(mcp_app(tmp_path / 'scans.db'), base_url=ORIGIN) as client:
        assert tool_data(client, token, 'research_status', {'request_id': 'blind', 'compact': False})['data']['input_mode'] == 'blind'
        for selector in ({'request_id': 'aware'}, {'run_id': run}):
            for compact in (False, True):
                status = tool_data(client, token, 'research_status', selector | {'compact': compact})['data']
                assert (status['id'], status['input_mode']) == (run, 'holdings_context')
        assert tool_error(client, token, 'research_status', {'request_id': 'missing'})['code'] == 'not_found'


def test_web_holdings_actions_and_forms_follow_account_capability(web, owner_request, bound_book):

    _, conn, *_ = bound_book
    request = owner_request('/')
    csrf = web.csrf_token(web.current_session(request))
    blind = _latest_blind(web.conn, '603606')
    aware = _aware_copy(web.conn, blind, '2026-11-26T10:00:00+08:00')
    run = service.submit(web.conn, '603606', 'retry-aware', holdings_context=True)
    db.update_run(web.conn, run, status='failed')
    proxy_id = api_keys.enable_web_proxy(conn)
    conn.execute("UPDATE account_books SET is_bound=0 WHERE is_bound=1")
    assert not web._holdings_actions()  # Proxy configured without a bound ledger.
    ledger.bind_account(conn, 'a')
    assert api_keys.revoke(conn, proxy_id)
    initial = web.conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0]
    assert web.retry_run(request, run, csrf).status_code == 403
    assert web.conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0] == initial
    html = web.report_page(request, aware).body.decode()
    assert 'name="parent_report_id"' not in html and "通过 MCP 发起" in html
    html = web.run_page(request, run).body.decode()
    assert '受理时冻结持仓快照（未持有）' in html
    assert '受理时冻结持仓快照' not in web.report_page(request, blind).body.decode()  # blind is the unstated default
    assert '输入模式 · 知仓研究' in html and f'action="/runs/{run}/retry"' not in html
    assert "网页重试需要已配置的账户代理和绑定账本" in html
    assert not web._holdings_actions()  # A bound ledger alone cannot enable the proxy.
    assert api_keys.enable_web_proxy(conn) == proxy_id
    assert web._holdings_actions()
    assert 'name="parent_report_id"' not in web.report_page(request, aware).body.decode()
    response = web.retry_run(request, run, csrf)
    assert response.status_code == 303
    assert service.run_input_mode(conn, int(response.headers['location'].split('/')[-1])) == 'holdings_context'

    assert api_keys.revoke(conn, proxy_id)
    count = conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0]
    assert web.retry_run(request, run, csrf).status_code == 403
    assert conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0] == count


def test_progress_shows_public_held_snapshot(web, owner_request, bound_book):
    _, conn, *_ = bound_book
    snapshot = overview.holdings_snapshot(conn, '600001', frozen_at=db.now())
    snapshot['account']['account_id'] = 'private-account-marker'
    snapshot['weight']['total_assets'] = '981234567.89'  # Privacy marker.
    run = service.submit(conn, '600001', 'held-progress', holdings_context=True, holdings_snapshot=snapshot)
    html = web.run_page(owner_request('/'), run).body.decode()
    assert '受理时冻结持仓快照（在仓' in html and f"{snapshot['position']['shares']} 股" in html
    assert f"持有 {snapshot['position']['holding_days']} 天" in html and snapshot['weight']['reason'] in html
    assert 'private-account-marker' not in html and '981234567.89' not in html


def test_stock_page_with_only_holdings_reports_keeps_history_without_card_or_vitals(web, owner_request):
    conn = web.conn
    report_id = _latest_blind(conn, '603606')
    aware = _aware_copy(conn, report_id, '2026-11-26T10:00:00+08:00')
    page = web.stock_page(owner_request('/stock/603606'), '603606')
    assert page.context['card']['id'] == report_id
    assert page.context['vitals_report'] is None or page.context['vitals_report']['input_mode'] == 'blind'
    conn.execute("UPDATE runs SET request=json_set(COALESCE(NULLIF(request,'null'),'{}'),"
                 "'$.holdings_context',json('true')) WHERE company_key='603606'")
    for selected in (None, aware):
        page = web.stock_page(owner_request('/stock/603606'), '603606', selected)
        assert page.context['card'] is None and page.context['vitals'] is None
        html = page.body.decode()
        assert '暂无盲研究论点卡' in html and f'href="/reports/{aware}"' in html


# ---------- snapshot freezing ----------

@pytest.mark.parametrize('second', ['现金流', '分红'])
def test_concurrent_requests_recheck_intent_under_write_lock(tmp_path, monkeypatch, second):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    path = tmp_path / 'race.db'
    db.migrate_database(path).close()
    directory = Barrier(2, timeout=5)
    snapshots = []
    freeze = overview.holdings_snapshot

    def company(code):
        directory.wait()  # Both receipt lookups missed; neither writer holds a lock yet.
        return {'code': code, 'zwjc': '东方电缆'}

    def capture(*args, **kwargs):
        snapshots.append(freeze(*args, **kwargs))
        return snapshots[-1]

    def submit(question):
        with closing(db.open(path)) as connection:
            try:
                return service.request_research(connection, 'web-owner', 'race', '603606', question=question,
                                                holdings_context=True)['run_id']
            except service.RequestError as exc:
                assert exc.status == 409
                return None

    monkeypatch.setattr(service.companies, 'company', company)
    monkeypatch.setattr(overview, 'holdings_snapshot', capture)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, ['现金流', second]))
    with closing(db.open(path)) as connection:
        row, = connection.execute('SELECT id,request FROM runs')
    expected = [row['id'], row['id']] if second == '现金流' else [row['id'], None]
    assert results == expected or results == expected[::-1]
    saved = json.loads(row['request'])
    assert saved['question'] == ['现金流', second][results.index(row['id'])]
    assert snapshots == [saved['holdings_snapshot']]


def test_snapshot_is_frozen_once_per_request_and_inherited_by_retries(conn):
    run_id = service.submit(conn, '603606', 'aware', holdings_context=True)
    saved = conn.execute('SELECT created_at, request FROM runs WHERE id=?', (run_id,)).fetchone()
    request = json.loads(saved['request'])
    snapshot = request['holdings_snapshot']
    assert snapshot['frozen_at'] == saved['created_at'] and snapshot['status'] == 'unverified' and snapshot['reason']
    # Same intent returns the original run and snapshot; a different question or mode conflicts.
    assert service.submit(conn, '603606', 'aware', holdings_context=True) == run_id
    for change in ({'question': '新问题', 'holdings_context': True}, {}):
        with pytest.raises(service.RequestError) as error:
            service.submit(conn, '603606', 'aware', **change)
        assert error.value.status == 409
    assert conn.execute('SELECT request FROM runs WHERE id=?', (run_id,)).fetchone()[0] == saved['request']
    # The relational intent suffices for an ordinary blind request.
    blind = service.submit(conn, '603606', 'blind')
    assert json.loads(conn.execute('SELECT request FROM runs WHERE id=?', (blind,)).fetchone()[0]) == {}
    with pytest.raises(service.RequestError):
        service.submit(conn, '603606', 'blind-with-snapshot', holdings_snapshot=snapshot)

    db.update_run(conn, run_id, status='failed')
    retried = service.retry_run(conn, run_id)
    assert json.loads(conn.execute('SELECT request FROM runs WHERE id=?', (retried,)).fetchone()[0]) == request


def test_held_unheld_and_unverified_come_from_stored_ledger_records(bound_book):
    _, conn, _, _, _ = bound_book
    frozen_at = db.now()
    held = overview.holdings_snapshot(conn, '600001', frozen_at=frozen_at)
    unheld = overview.holdings_snapshot(conn, '603606', frozen_at=frozen_at)
    assert held['status'] == 'held' and unheld['status'] == 'unheld'
    assert held['account'] == unheld['account'] and held['account']['account_id'] == 'a'
    position = held['position']
    assert {'shares', 'cost_price', 'buy_date', 'holding_days', 'theses'} <= position.keys()
    assert all({'version', 'l1', 'l2'} <= thesis.keys() for thesis in position['theses'])
    # No stored close or verified total-asset record: the weight is a recorded gap, not an estimate.
    assert held['weight']['weight_pct'] is None and held['weight']['reason']
    assert any(gap.startswith('仓位权重缺失') for gap in held['gaps'])
    conn.execute("UPDATE account_books SET is_bound=0 WHERE is_bound=1")
    assert overview.holdings_snapshot(conn, '600001', frozen_at=frozen_at)['status'] == 'unverified'


def test_weight_needs_a_stored_close_and_a_verified_total():
    position = {'shares': 100}
    close = {'last_close': 41.0, 'last_close_date': '2026-11-25'}
    asset = {'portfolio_value': '10250', 'portfolio_value_as_of': '2026-11-25', 'source': 'observation',
             'record_id': 7, 'recorded_at': '2026-11-25T15:00:00+08:00'}
    weight = overview._weight(position, close, asset)
    assert (weight['weight_pct'], weight['close_date'], weight['total_assets_as_of']) == (40.0, '2026-11-25', '2026-11-25')
    undated = overview._weight(position, close, asset | {'portfolio_value_as_of': None})
    assert undated['weight_pct'] is None and '缺少估值时点' in undated['reason']
    assert overview._weight(position, close, None)['reason'] == '没有已核实的账户总资产记录'
    missing = overview._weight(position, {'last_close': None, 'last_close_date': None}, asset)
    assert missing['weight_pct'] is None and missing['reason'] == '没有已保存的收盘价'
    assert overview._weight(position, close, asset | {'portfolio_value': '0'})['reason'] == '已核实总资产不为正'


def test_snapshot_renders_for_research_without_account_identity_and_saves_snapshot(conn):
    from support.reports import MATERIAL, load_material
    from copy import deepcopy

    blind = deepcopy(MATERIAL)
    aware = deepcopy(MATERIAL)
    held = {'code': '603606', 'frozen_at': '2026-11-26T10:00:00+08:00', 'status': 'held',
            'account': {'account_id': 'secret-account', 'version': 9, 'source_updated_at': 'x'},
            'position': {'cycle_id': 'c1', 'name': '东方电缆', 'shares': 300, 'cost_price': '38.5',
                         'buy_date': '2026-06-02', 'holding_days': 177, 'revision_version': 4,
                         'theses': [{'version': 2, 'l1': '海缆订单', 'l2': '毛利率', 'created_at': '2026-06-02'}]},
            'monitor': None, 'weight': {'weight_pct': None, 'reason': '没有已核实的账户总资产记录',
                                        'total_assets': None, 'close': 41.0, 'close_date': '2026-11-25'},
            'gaps': ['本次持仓周期暂无可引用的监控评估']}
    aware.extra |= {'holdings_context': True, 'holdings_snapshot': held}
    block = evidence_files(aware)['company.md']
    assert block.startswith(evidence_files(blind)['company.md'])
    assert '知仓研究' not in evidence_files(blind)['company.md'] and '知仓研究' in block
    assert '海缆订单' in block and '受理时在仓' in block
    # The evidence file states facts; how to use them is task instruction (see the prompt test below).
    assert '逐条检验' not in block and '与持仓成本、买入日期、持有天数和仓位无关' not in block
    assert 'frozen_at' not in block
    assert 'secret-account' not in block and 'revision_version' not in block
    assert aware.snapshot() != blind.snapshot() and 'sha256' not in aware.snapshot()

    run_id = db.create_run(conn, aware.code, status='failed')
    db.save_material(conn, run_id, aware.snapshot())
    saved = json.loads(conn.execute('SELECT material FROM runs WHERE id=?', (run_id,)).fetchone()[0])
    restored = load_material(saved)
    assert saved == json.loads(json.dumps(aware.snapshot()))
    assert restored.extra['holdings_snapshot'] == held and evidence_files(restored)['company.md'] == block


@pytest.mark.parametrize('status, fact, task', [
    ('held', '受理时在仓。', '逐条检验在仓论点的前提今天是否仍成立，证据削弱或证伪了哪条就直说。'),
    ('unheld', '受理时未持有本公司。', None),
    ('unverified', '受理时持仓状态未能核实。', '持仓状态未能核实，按未知处理。'),
])
def test_holdings_task_reaches_author_and_reviewer_from_one_instruction(status, fact, task):
    from copy import deepcopy
    from a_share_research import research_mcp
    from a_share_research.workspace import Submission
    from support.reports import MATERIAL

    rule = '企业价值与等待价只由公司基本面和估值得出，与持仓成本、买入日期、持有天数和仓位无关。'
    submission = Submission('待审正文', '{}', '0' * 64)

    def stages(material):
        return (research_mcp.author_prompt(material),
                research_mcp.review_prompt(material, submission, valuation='', doubts=[]),
                # A fresh runner after interruption can start with the follow-up rather than the initial review.
                research_mcp.review_prompt(material, submission, valuation='', doubts=[], previous=[]))

    blind = deepcopy(MATERIAL)
    aware = deepcopy(MATERIAL)
    aware.extra |= {'holdings_context': True, 'holdings_snapshot': SNAPSHOT | {'status': status}}
    company = evidence_files(aware)['company.md']
    assert fact in company and rule not in company and (task is None or task not in company)
    for seen, unseen in zip(stages(aware), stages(blind)):
        # Same cacheable system prefix; only the user prompt of a holdings-aware run carries the task.
        assert seen['system_prompt'] == unseen['system_prompt']
        assert rule in seen['prompt'] and '知仓研究' in seen['prompt']
        if task:
            assert task in seen['prompt']
        else:
            assert '逐条检验' not in seen['prompt'] and '按未知处理' not in seen['prompt']
        assert '知仓' not in unseen['prompt'] and rule not in unseen['prompt']


def test_eval_cli_initializes_fresh_database(tmp_path, monkeypatch):
    class EvaluationStarted(Exception):
        pass

    def first_run(conn, run_id):
        run = conn.execute("SELECT code, status FROM runs WHERE id=?", (run_id,)).fetchone()
        assert tuple(run) == (research.EVAL_SET[0], "running")
        raise EvaluationStarted

    data = tmp_path / "eval"
    monkeypatch.setattr(db, "DATA", data)
    monkeypatch.setattr(sys, "argv", ["research"])
    monkeypatch.setattr(research, "execute", first_run)
    with pytest.raises(EvaluationStarted):
        research.main()
    with closing(db.open()) as conn:
        assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 1


# ---------- isolation of blind research ----------

def test_blind_inputs_and_readers_never_use_a_holdings_report(conn):
    blind = _latest_blind(conn, '603606')
    text = reading.report(conn, blind)['body']
    aware = _aware_copy(conn, blind, '2026-11-26T10:00:00+08:00')

    assert _latest_blind(conn, '603606') == blind
    assert research_queries.company_card(conn, '603606')['report_id'] == blind
    assert research._prior_report(conn, '603606', 10 ** 6)['report_id'] == blind
    assert research._prior_report(conn, '603606', 10 ** 6, holdings=True)['report_id'] == aware
    assert reading.latest_reports(conn, codes=['603606'])[0]['id'] == blind
    phrase = json.loads(text)['risks'][0]['text'][:12]
    hits, _ = reading.search_items(conn, phrase, code='603606', history=True)
    assert hits and aware not in {hit['report_id'] for hit in hits}
    # The company page lists both, labelled; the blind card and default head stay blind.
    modes = {row['id']: row['input_mode'] for row in reading.stock_reports(conn, '603606')}
    assert modes[aware] == 'holdings_context' and modes[blind] == 'blind'
    view = service.report_view(conn, aware)
    assert view['input_mode'] == 'holdings_context' and view['holdings_snapshot']['status'] == 'unheld'
    assert service.report_view(conn, blind)['holdings_snapshot'] is None


def test_blind_never_descends_from_holdings(conn):
    blind = _latest_blind(conn, '603606')
    aware = _aware_copy(conn, blind, '2026-11-26T10:00:00+08:00')
    with pytest.raises(service.RequestError) as error:
        service.submit(conn, '603606', 'blind-child', parent_report_id=aware, question='追问')
    assert error.value.status == 409
    # A holdings-aware follow-up may build on blind research; it projects only public request fields.
    child = service.submit(conn, '603606', 'aware-child', parent_report_id=blind, holdings_context=True, question='追问')
    assert json.loads(conn.execute('SELECT request FROM runs WHERE id=?', (child,)).fetchone()[0])['holdings_context']
    context = research._research_context(conn, '603606', aware, holdings=True)
    assert context[0]['report_id'] == aware
    assert not {'holdings_context', 'holdings_snapshot'} & context[0]['request'].keys()


def test_holdings_corrections_neither_join_nor_retire_blind_methods(tmp_path):
    captured = json.loads((DATA / 'research-methods.json').read_text())['reports']
    conn = db.migrate_database(tmp_path / 'app.db')
    for row in captured:
        conn.execute("INSERT INTO runs(id,code,status,created_at,intent,request) VALUES (?,?,?,?,'feedback',?)",
                     (row['run_id'], row['code'], 'done', row['created_at'], json.dumps(row['request'])))
        conn.execute('INSERT INTO reports(id,run_id,code,period,passed,body,created_at) VALUES (?,?,?,?,?,?,?)',
                     (row['id'], row['run_id'], row['code'], row['period'], row['passed'],
                      json.dumps(row['body']), row['created_at']))
    keys = lambda: {(r['report_id'], r['location']) for r in research_methods(conn, '现金流 口径')}
    assert (12, 'methods[0]') in keys() and (11, 'methods[0]') not in keys()
    # Marked variant: the reviewed correction (run 18) was accepted as holdings-aware research.
    conn.execute("UPDATE runs SET request=json_set(request, '$.holdings_context', json('true')) WHERE id=18")
    assert (12, 'methods[0]') not in keys() and (11, 'methods[0]') in keys()
    blind_context = research._research_context(conn, '600519.SH', None)
    assert 12 not in {entry['report_id'] for entry in blind_context}
    assert 12 in {entry['report_id'] for entry in research._research_context(conn, '600519.SH', None, holdings=True)}
    conn.close()


# ---------- scoring ----------

def test_blind_and_holdings_first_samples_do_not_displace_each_other(tmp_path, monkeypatch):
    row = json.loads((DATA / 'valuation-warning-reports-20261105.json').read_text())['reports'][0]
    forecast = json.loads((DATA / 'k7a-forecast-report.json').read_text())['report']
    body = row['body'] | {'prior': {'report_id': 1, 'period': '2026-06-30'}, 'prior_status': [],
                          'table': forecast['body']['table'], 'checkpoints': forecast['body']['checkpoints']}
    body['judgment'] = (body.get('judgment') or {}) | {'contract': 12}
    blind = {'question': '现金流', 'feedback': None}
    conn = db.migrate_database(tmp_path / 'app.db')
    # Marked variant: holdings-aware 700 lands first, the blind rerun 701 later the same day.
    later = row['created_at'][:11] + '23:59:00+08:00'
    for report_id, created, request in ((700, row['created_at'], blind | {'holdings_context': True}),
                                        (701, later, blind)):
        conn.execute("INSERT INTO runs(id,kind,code,status,created_at,intent,request) VALUES (?,?,?,?,?,'user_question',?)",
                     (report_id, 'research', row['code'], 'done', created, json.dumps(request)))
        insert_report(conn, id=report_id, run_id=report_id, code=row['code'], period=row['period'], passed=1, body=body,
                      created_at=created)
    conn.commit()
    conn.close()
    path = str(tmp_path / 'app.db')

    assert {(r['id'], r['source']) for r in offline.load_reports(path, 12)} == {
        (700, 'holdings_context'), (701, 'active')}
    firsts = {(f['report'], offline.row_mode(f)) for f in offline.load_forecasts(path, 12) if f['first']}
    assert {700, 701} == {report for report, _ in firsts} and (700, 'holdings_context') in firsts
    review = offline.forecast_review([dict(f, result={'status': 'pending'}) for f in offline.load_forecasts(path)])
    assert {offline.row_mode(group) for group in review['model_groups']} == {'blind', 'holdings_context'}
    assert {r['id'] for r in offline.agenda_sample(offline.load_agenda(path, 12))['picked']} == {700, 701}
    assert {offline.row_mode(r) for r in offline.load_zone_reports(path, 12)} == {'blind', 'holdings_context'}
    assert offline.load_zone_reports(path, 11) == []
    output = tmp_path / 'scores.json'

    def cli(main, *args):
        monkeypatch.setattr(sys, 'argv', ['scores', '--database', path, '--contract', '12',
                                          '--json', str(output), *args])
        main()
        return json.loads(output.read_text())

    result = cli(offline.main, '--forecasts', '--frozen')
    assert {(g['contract'], offline.row_mode(g), g['reports']) for g in result['model_groups']} == {
        (12, 'blind', 1), (12, 'holdings_context', 1)}
    assert result['summary'] == result['holdings_context']['summary']
    assert result['summary']['total'] == 2
    assert result['confidence_coverage'] == result['holdings_context']['confidence_coverage']
    # The captured benchmark ends before these reports. Use its through-date for the offline calendar.
    capture = json.loads((DATA / 'validation_v0.json').read_text())
    calendar = [day for day in capture['trade_cal'] if day <= max(capture['benchmark'])]
    monkeypatch.setattr(offline.market, 'client', lambda: object())
    monkeypatch.setattr(offline.market, 'trade_days', lambda pro, lo, hi: [d for d in calendar if lo <= d <= hi])
    assert {r['id'] for r in cli(offline.main)['rows']} == {700, 701}
    stances = cli(offline.main, '--stances')
    assert stances['summary'] == stances['holdings_context']['summary']
    assert sum(g['n'] for g in stances['summary'].values()) == 1
    agenda_scores = cli(offline.main, '--agenda')
    assert agenda_scores['groups'] == agenda_scores['holdings_context']['groups']
    assert sum(g['pending_entry'] for g in agenda_scores['groups'].values()) == 1
    monkeypatch.setattr(offline, 'load_zone_market', lambda *args: (calendar, {row['code']: {
        'pe': {}, 'close': {}, 'adjusted': {}}}, {}))
    zone_scores = cli(offline.main, '--zones')
    assert zone_scores['reports'] == zone_scores['holdings_context_reports'] == 1


def test_size_cut_points_pool_contracts_but_not_input_modes():
    capture = json.loads((DATA / 'screen-small-rows.json').read_text())
    values = sorted({float(row['total_mv']) / 10000 for row in capture['small_market_rows']})[:4]
    blind = [{'contract': 12, 'source': 'active', 'mv': v} for v in values]
    aware = blind[0] | {'source': 'holdings_context'}
    earlier = blind[0] | {'contract': 11}
    offline.assign_size_buckets([*blind, aware, earlier])
    assert [r['size'] for r in [earlier, *blind]] == ['小', '小', '中', '中', '大']


def test_holdings_snapshot_excludes_stale_monitor(ledger_monitor, monkeypatch):
    from datetime import timedelta
    from a_share_research.account import cycle_store
    from a_share_research.policy import domain, monitor_engine, registry, service as policy_service
    from support.account_analysis import open_alert, request
    from support.policy import NOW, observe

    (path, conn, principal, _, _), _, active, _ = ledger_monitor
    now = NOW.replace(hour=16)

    def collect(capture, action, database):
        capture.now, capture.quote_day = now, now.date()
        capture.quotes = {'600001': domain.PriceQuote(price=10, quote_date=now.date().isoformat(),
                                                     quote_time='15:00:00', source='sina')}
        if action == 'daily_brief':
            capture.histories = {'600001': monitor_engine.DividendHistory(rows=[], status='ok',
                                                                         source='tushare.dividend', fetched_at=now)}
        return capture

    monkeypatch.setattr(policy_service, '_collect', collect)
    mon1 = policy_service.evaluate_monitor(conn, principal, path, 'mon-1', active['id'])
    snap1 = overview.holdings_snapshot(conn, '600001', frozen_at=db.now())
    assert snap1['monitor'] == {'evaluation_id': mon1['id'], 'as_of': mon1['result']['as_of'],
                                'stop_risk_pct': mon1['result']['holdings'][0]['stop_risk_pct']}

    # Dividend check progress alone does not invalidate the monitor in holdings_snapshot.
    policy_service.evaluate_daily_brief(conn, principal, path, 'brief-1', active['id'])
    snap_after_div = overview.holdings_snapshot(conn, '600001', frozen_at=db.now())
    assert snap_after_div['monitor']['evaluation_id'] == mon1['id']

    # Observation invalidates the monitor.
    observe(ledger_monitor[0])
    snap_after_obs = overview.holdings_snapshot(conn, '600001', frozen_at=db.now())
    assert snap_after_obs['monitor'] is None
    assert '本次持仓周期暂无可引用的监控评估' in snap_after_obs['gaps']

    # Refresh monitor, then thesis revision invalidates it.
    now += timedelta(days=1)
    mon2 = policy_service.evaluate_monitor(conn, principal, path, 'mon-2', active['id'])
    assert overview.holdings_snapshot(conn, '600001', frozen_at=db.now())['monitor']['evaluation_id'] == mon2['id']
    cycle_store.update(conn, 'a', 'legacy:1', request(ledger_monitor[0][1:], [open_alert()], version=1),
                       actor_key_id=principal.key_id)
    snap_after_thesis = overview.holdings_snapshot(conn, '600001', frozen_at=db.now())
    assert snap_after_thesis['monitor'] is None
    assert '本次持仓周期暂无可引用的监控评估' in snap_after_thesis['gaps']

    # Refresh monitor, then same-policy reactivation invalidates it.
    mon3 = policy_service.evaluate_monitor(conn, principal, path, 'mon-3', active['id'])
    assert overview.holdings_snapshot(conn, '600001', frozen_at=db.now())['monitor']['evaluation_id'] == mon3['id']
    registry.activate(conn, active['identity'], expected_id=active['id'], request_id='reactivate', reason='test')
    snap_after_act = overview.holdings_snapshot(conn, '600001', frozen_at=db.now())
    assert snap_after_act['monitor'] is None
    assert '本次持仓周期暂无可引用的监控评估' in snap_after_act['gaps']


def test_submitted_holdings_memo_uses_only_accepted_snapshot_and_stays_out_of_blind_search(conn, monkeypatch):
    from copy import deepcopy
    from support import memos
    from support.reports import MATERIAL

    before = _latest_blind(conn, "600519")
    run = service.submit(conn, "600519", "memo-held", holdings_context=True, question="持仓假设还成立吗？")
    frozen = json.loads(conn.execute("SELECT request FROM runs WHERE id=?", (run,)).fetchone()[0])["holdings_snapshot"]
    monkeypatch.setattr(research, "gather", lambda code: deepcopy(MATERIAL))
    monkeypatch.setattr(overview, "holdings_snapshot", lambda *args, **kwargs: pytest.fail("no account reread"))
    marker = "仅知仓可见的假设复查"

    def reviewed(session):
        assert session.material.extra["holdings_snapshot"] == frozen
        for role in (session.workspace.author, session.workspace.review):
            text = (role / "company.md").read_text()
            assert "知仓研究" in text and "持仓状态未能核实" in text and "frozen_at" not in text
        memos.reviewed(session, memos.TEXT.replace("现金流波动", marker))

    monkeypatch.setattr(research.runner_process, "run_research", reviewed)
    research.execute(conn, run)
    report_id = conn.execute("SELECT id FROM reports WHERE run_id=? AND passed=1", (run,)).fetchone()[0]
    view = service.report_view(conn, report_id)
    assert view["input_mode"] == "holdings_context" and marker in view["report"]["memo"]
    assert _latest_blind(conn, "600519") == before
    assert not reading.search_items(conn, marker, section="memo", history=True)[0]
    assert research._prior_report(conn, "600519", run + 1)["report_id"] == before
    assert research._prior_report(conn, "600519", run + 1, holdings=True)["report_id"] == report_id
