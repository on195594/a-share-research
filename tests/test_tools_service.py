"""Credential isolation and physical database access modes at the tool boundary."""
from dataclasses import replace
from datetime import datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from a_share_research import api_keys, companies, db, reading, service
from a_share_research.account import evidence, ledger
from a_share_research.account.reconciliation import Opening
from a_share_research.core.market_data import ProviderTransportError
from a_share_research.tools.control import ControlError, Gate
from a_share_research.tools.registry import Arguments, Context, Payload, TOOLS, ToolError, invoke
from support.batches import groups
from support.mcp import ORIGIN, list_tools, protocol_error, rpc, tool_data, tool_error


@pytest.fixture
def setup(tmp_path, mcp_app):
    path = tmp_path / 'app.db'
    conn = db.migrate_database(path)
    tokens = {'assistant': api_keys.create(conn, 'tool-caller')}
    conn.close()
    with TestClient(mcp_app(path), base_url=ORIGIN) as client:
        yield path, tokens, client


@pytest.mark.parametrize(('question_args', 'intent'), [({}, 'continuation'), ({'question': '现金流'}, 'user_question')])
def test_research_replays_admission_before_cninfo_and_scopes_request_ids(web, tmp_path, monkeypatch, mcp_app, question_args, intent):
    company = dict(web.conn.execute("SELECT company_key AS code, name AS zwjc FROM reports WHERE id=39").fetchone())
    monkeypatch.setattr(companies, 'stock_list', lambda: {company['code']: company})
    first = api_keys.create(web.conn, 'first-caller')
    second = api_keys.create(web.conn, 'second-caller')
    args = {'code': company['code'], 'request_id': 'x' * 128, **question_args}
    # A bare legacy receipt remains reachable by run ID. A scoped key cannot claim it.
    legacy = args | {'request_id': 'before-caller-scoping'}
    old_run = service.submit(web.conn, **legacy)
    before = web.conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0]

    with TestClient(mcp_app(tmp_path / 'app.db'), base_url=ORIGIN) as tools:
        accepted = tool_data(tools, first, 'research_request', args)['data']
        run_id = accepted['run_id']
        assert web.conn.execute('SELECT intent FROM runs WHERE id=?', (run_id,)).fetchone()[0] == intent
        assert (accepted['status'], accepted['path']) == ('queued', f'/runs/{run_id}')
        by_key = {'request_id': args['request_id']}
        assert tool_error(tools, second, 'research_status', by_key)['code'] == 'not_found'
        other = tool_data(tools, second, 'research_request', args)['data']
        assert other['run_id'] != run_id
        assert tool_data(tools, second, 'research_status', by_key)['data']['id'] == other['run_id']

        def unavailable():
            raise ProviderTransportError('offline directory')

        monkeypatch.setattr(companies, 'stock_list', unavailable)
        assert tool_error(tools, first, 'research_request', legacy)['code'] == 'unavailable'
        assert tool_error(tools, first, 'research_status', {'request_id': legacy['request_id']})['code'] == 'not_found'
        assert tool_data(tools, first, 'research_status', {'run_id': old_run})['data']['id'] == old_run
        replay = tool_data(tools, first, 'research_request', args)['data']
        assert (replay['run_id'], replay['status'], replay['path']) == (run_id, 'queued', f'/runs/{run_id}')
        assert replay['created_at'] and replay['gaps'] == []
        for changed in ({'question': '分红'}, {'code': '600519'}, {'parent_report_id': 39}):
            assert tool_error(tools, first, 'research_request', args | changed)['code'] == 'conflict'
        assert tool_error(tools, first, 'research_request', args | {'request_id': 'new'})['code'] == 'unavailable'
        for selector in (by_key, {'run_id': run_id}):
            status = tool_data(tools, first, 'research_status', selector)['data']
            assert status['id'] == run_id and status['path'] == replay['path']
    assert web.conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0] == before + 2


def test_owner_form_replays_the_accepted_short_name_during_directory_outage(web, monkeypatch):
    company = dict(web.conn.execute("SELECT company_key AS code, name AS zwjc FROM reports WHERE id=39").fetchone())
    monkeypatch.setattr(companies, 'stock_list', lambda: {company['code']: company})
    origin = {'Origin': web.settings.base_url}
    with TestClient(web.app, base_url=web.settings.base_url, follow_redirects=False) as browser:
        assert browser.post('/auth/dev', headers=origin).status_code == 303
        form = browser.get('/research-library', params={'q': company['code']}).context
        args = {'csrf': form['csrf'], 'request_id': form['request_id'], 'q': company['zwjc'][:2], 'again': '1'}
        accepted = browser.post('/research', headers=origin, data=args)
        assert accepted.status_code == 303
        run_id = accepted.headers['location'].split('/')[-1]
        assert tuple(web.conn.execute("SELECT intent, request ->> '$.company_query' FROM runs WHERE id=?",
                                      (run_id,)).fetchone()) == ('continuation', args['q'])

        def unavailable():
            raise ProviderTransportError('offline directory')

        monkeypatch.setattr(companies, 'stock_list', unavailable)
        replay = browser.post('/research', headers=origin, data=args)
        assert replay.status_code == 303 and replay.headers['location'] == accepted.headers['location']
        assert browser.post('/research', headers=origin, data=args | {'question': '现金流'}).status_code == 409


def test_discovery_and_call_use_the_same_catalog(setup):
    path, tokens, client = setup
    assert rpc(client, None, 'tools/list').status_code == 401
    token = tokens['assistant']
    assert set(list_tools(client, token)) == set(TOOLS)
    assert tool_error(client, token, 'account_research_coverage')['code'] == 'conflict'
    with db.migrate_database(path) as conn:
        assert api_keys.revoke(conn, api_keys.authenticate(conn, token).key_id)
    assert rpc(client, token, 'tools/list').status_code == 401


def test_validation_errors_identify_field_and_reason(setup):
    _, tokens, client = setup
    token = tokens['assistant']
    error = tool_error(client, token, 'research_report', {'report_id': True})
    assert error['code'] == 'invalid_arguments'
    assert 'report_id' in error['message'] and 'integer' in error['message']
    shape = rpc(client, token, 'tools/call', {'name': 'research_report', 'arguments': []}).json()['error']
    assert shape['code'] == -32602 and 'arguments' in shape['message'] and 'dictionary' in shape['message']
    unknown = protocol_error(client, token, 'missing')
    assert unknown['code'] == -32602 and '工具不存在' in unknown['message']
    assert tool_error(client, token, 'research_report', {'report_id': 999})['code'] == 'not_found'


def test_service_connection_enforces_declared_access(setup, monkeypatch):
    _, tokens, client = setup
    class Submission(Arguments):
        question: str

    def submit(ctx, args):
        run_id = service.submit(ctx.connection, '600519', 'lost-http-response', question=args.question)
        return Payload(data={'run_id': run_id})

    tool = replace(TOOLS['research_queue'], name='test_submit', arguments=Submission, result=Payload, handler=submit)
    monkeypatch.setitem(TOOLS, tool.name, tool)
    token = tokens['assistant']
    args = {'question': '现金流'}
    assert tool_error(client, token, 'test_submit', args)['code'] == 'unavailable'
    monkeypatch.setitem(TOOLS, tool.name, replace(tool, access='write'))
    saved = tool_data(client, token, 'test_submit', args)
    assert tool_data(client, token, 'test_submit', args) == saved
    assert tool_error(client, token, 'test_submit', {'question': '估值'})['code'] == 'conflict'


@pytest.mark.parametrize('error', [service.RequestError('暂时无法连接巨潮资讯，请稍后重试', 503),
                                   ProviderTransportError('connection unavailable')])
def test_upstream_failure_is_retryable(setup, monkeypatch, error):
    _, tokens, client = setup

    def unavailable(conn):
        raise error

    monkeypatch.setattr(reading, 'active_runs', unavailable)
    failure = tool_error(client, tokens['assistant'], 'research_queue')
    assert failure['code'] == 'unavailable' and '重试' in failure['message']


def test_invoke_rechecks_grant_revoked_after_authentication(setup):
    path, tokens, _ = setup
    conn = db.migrate_database(path)
    try:
        principal = api_keys.authenticate(conn, tokens['assistant'])
        api_keys.revoke(conn, principal.key_id)
        with pytest.raises(ToolError, match='撤销') as error:
            invoke(Context(conn, path, principal), 'research_queue', {})
        assert error.value.status == 403
    finally:
        conn.close()


def test_tools_write_connection_keeps_full_synchronous_and_rechecks_revoke_in_tx(tmp_path, monkeypatch, mcp_app):
    from contextlib import closing
    from datetime import date

    path = tmp_path / 'app.db'
    with closing(db.migrate_database(path)) as conn:
        token = api_keys.create(conn, 'assistant')
        principal = api_keys.authenticate(conn, token)

    sync_levels = []
    tool = TOOLS['research_queue']
    monkeypatch.setitem(TOOLS, 'test_sync', replace(
        tool, name='test_sync', access='write', result=Payload,
        handler=lambda ctx, args: sync_levels.append(ctx.connection.execute('PRAGMA synchronous').fetchone()[0]) or Payload(data={}),
    ))

    def revoke_during_window(year):
        with closing(db.migrate_database(path)) as other:
            api_keys.revoke(other, principal.key_id)
        return date(year, 5, 6), date(year, 11, 30)

    monkeypatch.setattr(db, 'now', lambda: '2026-06-01T10:00:00+08:00')
    monkeypatch.setattr(service, '_annual_window', revoke_during_window)
    with TestClient(mcp_app(path), base_url=ORIGIN) as client:
        tool_data(client, token, 'test_sync')
        assert sync_levels == [2]
        # Grant is revoked while collecting the trading calendar; the write transaction must still reject.
        assert tool_error(client, token, 'research_batch_request', {'request_id': 'revoked-1'})['code'] == 'forbidden'
    with closing(db.migrate_database(path)) as check:
        assert check.execute('SELECT COUNT(*) FROM batches').fetchone()[0] == 0


def test_retired_tools_routes_and_historical_runs_are_rejected_cleanly(web, tmp_path, mcp_app):
    for retired_tool in ('research_cards', 'research_price', 'research_price_request', 'research_subscriptions', 'research_subscriptions_replace'):
        assert retired_tool not in TOOLS

    token = api_keys.create(web.conn, 'retired-check')
    price_run = web.conn.execute(
        "INSERT INTO runs(kind, intent, code, name, request_id, status, created_at, request) "
        "VALUES ('price', 'price', '600900.SH', '长江电力', 'legacy-price-1', 'failed', ?, '{}')",
        (db.now(),),
    ).lastrowid
    diag_run = web.conn.execute(
        "INSERT INTO runs(kind, intent, code, name, request_id, status, created_at, request) "
        "VALUES ('diagnostic', 'diagnostic', '600519.SH', '贵州茅台', 'legacy-diag-1', 'done', ?, '{}')",
        (db.now(),),
    ).lastrowid
    web.conn.commit()

    with TestClient(mcp_app(tmp_path / 'app.db'), base_url=ORIGIN) as tools:
        for run_id in (price_run, diag_run):
            for compact in (True, False):
                err = tool_error(tools, token, 'research_status', {'run_id': run_id, 'compact': compact})
                assert err['code'] == 'not_found' and '该类任务已下线' in err['message']

    origin = {'Origin': web.settings.base_url}
    with TestClient(web.app, base_url=web.settings.base_url, follow_redirects=False) as browser:
        assert browser.post('/auth/dev', headers=origin).status_code == 303
        for run_id in (price_run, diag_run):
            page = browser.get(f'/runs/{run_id}')
            assert page.status_code == 410 and '该类任务已下线' in page.text
        assert browser.get('/subscriptions').status_code == 404
        assert browser.post('/price', headers=origin, data={'code': '600519'}).status_code == 404


def test_queue_reports_and_batch_tools(web, tmp_path, mcp_app, monkeypatch):
    import json
    from pathlib import Path

    token = api_keys.create(web.conn, 'parity')
    failed = service.submit(web.conn, '600519', 'followup-failure', question='现金流是否一致？', parent_report_id=11)
    web.conn.execute("UPDATE runs SET status='failed' WHERE id=?", (failed,))
    batch = service.create_batch(web.conn, 'parity-batch')
    with TestClient(mcp_app(tmp_path / 'app.db'), base_url=ORIGIN) as tools:
        queue = tool_data(tools, token, 'research_queue', {})['data']
        assert failed in [row['id'] for row in queue['active'] if row['status'] == 'failed']

        reports = tool_data(tools, token, 'research_reports', {'code': '600519'})['data']
        ids = [row['id'] for row in reports['reports']]
        assert 11 in ids and ids == sorted(ids, reverse=True) and reports['more'] is False
        assert {row['input_mode'] for row in reports['reports']} == {'blind'}
        assert tool_data(tools, token, 'research_reports', {'code': '600519', 'page': 2})['data']['reports'] == []
        followups = tool_data(tools, token, 'research_report', {'report_id': 11})['data']['followups']
        assert (failed, 'failed', f'/runs/{failed}') in {(row['id'], row['status'], row['path']) for row in followups}

        listed = tool_data(tools, token, 'research_batch_list', {})['data']['batches']
        assert next(row for row in listed if row['batch_id'] == batch)['status'] == 'queued'
        assert tool_error(tools, token, 'research_batch_request', {'request_id': 'month'})['code'] == 'conflict'
        assert tool_error(tools, token, 'research_batch', {'batch_id': 999999})['code'] == 'not_found'
        # Replay the captured entry and mark under the annual rule.
        captured = json.loads((Path(__file__).parent / 'data/batch-candidate-matrix.json').read_text())
        row = {k: v for k, v in captured['rows'][0].items() if k not in ('report_id', 'verdict', 'research_status')}
        prices = json.loads((Path(__file__).parent / 'data/screen-prices.json').read_text())
        web.conn.execute("UPDATE batches SET status='tracking',groups=?,entry=?,marks=?,"
                         "frozen_at=created_at WHERE id=?",
                         (json.dumps(groups([row], small=[])), json.dumps(prices['entry']),
                          json.dumps({'latest': prices['mark']}), batch))
        listed = tool_data(tools, token, 'research_batch_list', {})['data']['batches']
        summary = next(item for item in listed if item['batch_id'] == batch)
        assert (summary['groups']['Q20']['codes'], summary['groups']['S10']['codes']) == ([row['code']], [])
        detail = tool_data(tools, token, 'research_batch', {'batch_id': batch})['data']
        assert detail['groups']['Q20']['codes'] == [row['code']] and set(detail['returns']['values']) >= {'Q20', 'S10'}
        assert {'Q5', 'SQ3'}.isdisjoint(detail['returns']['values'])
        assert 'batch' not in detail
        full = tool_data(tools, token, 'research_batch', {'batch_id': batch, 'compact': False})['data']['batch']
        assert full['groups']['Q20']['candidates'][0]['code'] == row['code'] and 'request_id' not in full


def test_batch_request_replays_scoped_ids_and_owner_form_shares_the_admission(web, tmp_path, mcp_app, annual_clock):
    token = api_keys.create(web.conn, 'batches')
    with TestClient(mcp_app(tmp_path / 'app.db'), base_url=ORIGIN) as tools:
        for day in ('2026-01-02', '2026-05-07'):
            annual_clock[0] = day + 'T15:59:59+00:00'
            error = tool_error(tools, token, 'research_batch_request', {'request_id': 'month-1'})
            assert error['code'] == 'conflict' and '2026-05-08' in error['message']
        annual_clock[0] = '2026-05-07T16:00:00+00:00'
        first = tool_data(tools, token, 'research_batch_request', {'request_id': 'month-1'})['data']
        assert (first['status'], first['path']) == ('queued', f"/batches/{first['batch_id']}")
        annual_clock[0] = '2026-12-01T00:00:00+08:00'
        assert tool_data(tools, token, 'research_batch_request', {'request_id': 'month-1'})['data']['batch_id'] == first['batch_id']
        assert tool_error(tools, token, 'research_batch_request', {'request_id': 'month-2'})['code'] == 'conflict'
        assert tool_error(tools, token, 'research_batch_request', {'request_id': ' '})['code'] == 'invalid_arguments'
        for day, reason in [('2026-12-01', '本年度已有未失败批次'), ('2025-12-01', '本年度受理已结束'),
                            ('2025-05-07', '2025-05-08')]:
            annual_clock[0] = day + 'T20:00:00+08:00'
            rejected = tool_error(tools, token, 'research_batch_request', {'request_id': 'month-2'})
            assert rejected['code'] == 'conflict' and reason in rejected['message']
    origin = {'Origin': web.settings.base_url}
    with TestClient(web.app, base_url=web.settings.base_url, follow_redirects=False) as browser:
        assert browser.post('/auth/dev', headers=origin).status_code == 303
        page = browser.get('/batches')
        assert '年度基线' in page.text and 'action="/batches"' not in page.text
        csrf = page.context['csrf']
        assert browser.post('/batches', headers=origin, data={'csrf': csrf, 'request_id': 'month-1'}).status_code == 405


def test_capital_scores_and_company_lookup_tools(web, tmp_path, mcp_app, monkeypatch):
    from a_share_research import overview

    token = api_keys.create(web.conn, 'scores')
    company = dict(web.conn.execute('SELECT company_key AS code, name AS zwjc FROM reports WHERE id=11').fetchone())
    with TestClient(mcp_app(tmp_path / 'app.db'), base_url=ORIGIN) as tools:
        scores = tool_data(tools, token, 'capital_scores', {})['data']
        with db.transaction(web.conn, immediate=False):
            expected = overview.capital_scores(web.conn, overview.bound_scope(web.conn))
        assert set(scores) == set(expected) and len(scores['rows']) == len(expected['rows'])
        assert {'weighted_mean_pct', 'owner_activity'} <= set(scores)

        monkeypatch.setattr(companies, 'stock_list', lambda: {company['code']: company})
        found = tool_data(tools, token, 'research_company_lookup', {'q': company['zwjc'][:2]})['data']
        assert found['company'] == {'code': company['code'], 'name': company['zwjc']} and found['choices'] == []
        assert tool_data(tools, token, 'research_company_lookup', {'q': '不存在'})['data']['gaps']

        def offline():
            raise ProviderTransportError('offline')
        monkeypatch.setattr(companies, 'stock_list', offline)
        assert tool_error(tools, token, 'research_company_lookup', {'q': '茅台'})['code'] == 'unavailable'


def test_admission_limit_and_exception_release():
    gate = Gate()
    assert gate.status() == {'in_flight': 0}
    with gate.acquire(limited=False), gate.acquire(), gate.acquire():
        assert gate.status() == {'in_flight': 3}
        with pytest.raises(ControlError) as error:
            with gate.acquire():
                pytest.fail('full gate admitted request')
        assert (error.value.code, error.value.status) == ('busy', 503)
        with gate.acquire(limited=False):
            assert gate.status() == {'in_flight': 4}
    with pytest.raises(RuntimeError, match='request failed'):
        with gate.acquire():
            raise RuntimeError('request failed')
    with gate.acquire(), gate.acquire():
        assert gate.status()['in_flight'] == 2
    assert gate.status()['in_flight'] == 0


def test_research_request_independent_flag_idempotency_and_exclusivity(web, tmp_path, monkeypatch, mcp_app):
    import json

    company = {'code': '600519', 'zwjc': '贵州茅台'}
    cninfo_calls = []

    def fake_stock_list():
        cninfo_calls.append(1)
        return {'600519': company}

    monkeypatch.setattr(companies, 'stock_list', fake_stock_list)
    token = api_keys.create(web.conn, 'independent-caller')
    before = web.conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0]

    with TestClient(mcp_app(tmp_path / 'app.db'), base_url=ORIGIN) as tools:
        desc = next(t['description'] for t in list_tools(tools, token).values() if t['name'] == 'research_request')
        assert 'independent=true' in desc

        # Exclusivity checks run on line 1 before DB lookup or cninfo network calls.
        for bad_extra in (
            {'question': '现在能买吗'},
            {'holdings_context': True},
            {'parent_report_id': 39},
        ):
            err = tool_error(tools, token, 'research_request',
                             {'code': '600519', 'request_id': 'bad-ind', 'independent': True} | bad_extra)
            assert err['code'] == 'invalid_arguments'
        assert cninfo_calls == []
        assert web.conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0] == before

        # Valid independent blind recheck admission and idempotent replay.
        accepted = tool_data(tools, token, 'research_request',
                             {'code': '600519', 'request_id': 'ind-1', 'independent': True})['data']
        run_id = accepted['run_id']
        saved_req = json.loads(web.conn.execute('SELECT request FROM runs WHERE id=?', (run_id,)).fetchone()[0])
        assert saved_req == {}
        assert web.conn.execute('SELECT intent FROM runs WHERE id=?', (run_id,)).fetchone()[0] == 'blind_second_check'
        assert len(cninfo_calls) == 1

        monkeypatch.setattr(companies, 'stock_list',
                            lambda: (_ for _ in ()).throw(AssertionError('replay/validation must not hit cninfo')))
        replay = tool_data(tools, token, 'research_request',
                           {'code': '600519', 'request_id': 'ind-1', 'independent': True})['data']
        assert replay['run_id'] == run_id

        # Changing independent on the same request_id returns 409 conflict.
        conflict = tool_error(tools, token, 'research_request',
                              {'code': '600519', 'request_id': 'ind-1', 'independent': False})
        assert conflict['code'] == 'conflict'

        # Invalid combination with an already-used request_id still fails upfront with 400 invalid_arguments (not 409).
        for bad_extra in ({'question': '现在能买吗'}, {'holdings_context': True}, {'parent_report_id': 39}):
            err = tool_error(tools, token, 'research_request',
                             {'code': '600519', 'request_id': 'ind-1', 'independent': True} | bad_extra)
            assert err['code'] == 'invalid_arguments'

    # Direct service-level status code verification (including feedback path in submit()).
    with pytest.raises(service.RequestError) as exc_q:
        service.request_research(web.conn, 'direct', 'ind-q', '600519', question='自定义问题', independent=True)
    assert exc_q.value.status == 400
    assert web.conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0] == before + 1


@pytest.mark.parametrize(('tool', 'arguments'), [
    ('account_events', {'after_id': -1}),
    ('account_events', {'limit': 0}),
    ('account_events', {'limit': 1001}),
    ('account_events', {'limit': True}),
    ('account_events', {'after_id': 1.0}),
    ('account_cycle_analysis_history', {'cycle_id': 'c', 'after_version': -2}),
    ('account_cycle_analysis_history', {'cycle_id': 'c', 'limit': 1001}),
    ('account_cycle_analysis_history', {'cycle_id': 'c', 'after_version': False}),
])
def test_paging_arguments_are_rejected_at_the_tool_boundary(setup, tool, arguments):
    """Ledger and cycle history paging trust their typed callers; the tool models own the bounds."""
    _, tokens, client = setup
    assert tool_error(client, tokens['assistant'], tool, arguments)['code'] == 'invalid_arguments'


def test_database_failure_returns_service_failure_and_original_request_can_retry(tmp_path, bind_account, setup):
    path, tokens, client = setup
    token = tokens['assistant']
    conn = db.migrate_database(path)
    try:
        principal = api_keys.authenticate(conn, token)
        sha = evidence.store(tmp_path / 'account-evidence', b'Structural database rollback evidence')
        ledger.initialize(conn, principal, 'test', Opening(positions={}, cash='100'), datetime(2026, 11, 1),
                          tmp_path / 'account-evidence', sha, tolerance=Decimal(0))
        bind_account(conn, 'test')
        conn.execute("CREATE TRIGGER fail_journal BEFORE INSERT ON account_journal BEGIN SELECT RAISE(ABORT,'test'); END")
        args = dict(account_id='test', batch=dict(expected_version=0, evidence_hashes=[sha],
                    events=[dict(kind='deposit', cash='5', occurred_at='2026-11-11T15:00:00+08:00')],
                    snapshot=dict(positions={}, cash='105', market_values={}, total_assets='105')))
        snapshot = args['batch']['snapshot'] | {'positions': {'600519': 100}}
        incomplete = args | {'batch': args['batch'] | {'snapshot': snapshot}}
        assert tool_error(client, token, 'account_submit', incomplete) == {
            'code': 'invalid_arguments', 'message': 'batch.snapshot.market_values: 缺 600519 市值'}
        failed = tool_data(client, token, 'account_submit', args)['data']
        assert failed['status'] == 'service_failure'
        read = tool_data(client, token, 'account_receipt', {'account_id': 'test', 'receipt_id': failed['receipt_id']})
        assert read['data'] == failed
        assert conn.execute("SELECT count(*) FROM account_batches WHERE status='posted'").fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM account_journal').fetchone()[0] == 0
        conn.execute('DROP TRIGGER fail_journal')
        success = tool_data(client, token, 'account_submit', args)
        assert success['data']['status'] == 'posted'
        assert tool_data(client, token, 'account_submit', args) == success
    finally:
        conn.close()
