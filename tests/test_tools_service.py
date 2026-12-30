"""Credential isolation and physical database access modes at the tool boundary."""
from contextlib import closing
from datetime import datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from a_share_research import api_keys, companies, db, service
from a_share_research.account import evidence, ledger
from a_share_research.account.reconciliation import Opening
from a_share_research.core.market_data import ProviderTransportError
from a_share_research.tools.control import ControlError, Gate
from a_share_research.tools.registry import Context, ToolError, invoke
from support.batches import groups
from support.mcp import tool_data, tool_error


@pytest.mark.parametrize(('question_args', 'intent'), [({}, 'continuation'), ({'question': '现金流'}, 'user_question')])
def test_research_replays_admission_before_cninfo_and_scopes_request_ids(web, monkeypatch, mcp_tools, question_args, intent):
    company = dict(web.conn.execute("SELECT company_key AS code, name AS zwjc FROM reports WHERE id=39").fetchone())
    monkeypatch.setattr(companies, 'stock_list', lambda: {company['code']: company})
    first = api_keys.create(web.conn, 'first-caller')
    second = api_keys.create(web.conn, 'second-caller')
    args = {'code': company['code'], 'request_id': 'x' * 128, **question_args}
    # A bare legacy receipt remains reachable by run ID. A scoped key cannot claim it.
    legacy = args | {'request_id': 'before-caller-scoping'}
    old_run = service.submit(web.conn, **legacy)
    before = web.conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0]

    accepted = tool_data(mcp_tools, first, 'research_request', args)['data']
    run_id = accepted['run_id']
    assert web.conn.execute('SELECT intent FROM runs WHERE id=?', (run_id,)).fetchone()[0] == intent
    assert (accepted['status'], accepted['path']) == ('queued', f'/runs/{run_id}')
    by_key = {'request_id': args['request_id']}
    assert tool_error(mcp_tools, second, 'research_status', by_key)['code'] == 'not_found'
    other = tool_data(mcp_tools, second, 'research_request', args)['data']
    assert other['run_id'] != run_id
    assert tool_data(mcp_tools, second, 'research_status', by_key)['data']['id'] == other['run_id']

    def unavailable():
        raise ProviderTransportError('offline directory')

    monkeypatch.setattr(companies, 'stock_list', unavailable)
    assert tool_error(mcp_tools, first, 'research_request', legacy)['code'] == 'unavailable'
    assert tool_error(mcp_tools, first, 'research_status', {'request_id': legacy['request_id']})['code'] == 'not_found'
    assert tool_data(mcp_tools, first, 'research_status', {'run_id': old_run})['data']['id'] == old_run
    replay = tool_data(mcp_tools, first, 'research_request', args)['data']
    assert (replay['run_id'], replay['status'], replay['path']) == (run_id, 'queued', f'/runs/{run_id}')
    assert replay['created_at'] and replay['gaps'] == []
    for changed in ({'question': '分红'}, {'code': '600519'}, {'parent_report_id': 39}):
        assert tool_error(mcp_tools, first, 'research_request', args | changed)['code'] == 'conflict'
    assert tool_error(mcp_tools, first, 'research_request', args | {'request_id': 'new'})['code'] == 'unavailable'
    for selector in (by_key, {'run_id': run_id}):
        status = tool_data(mcp_tools, first, 'research_status', selector)['data']
        assert status['id'] == run_id and status['path'] == replay['path']
    assert web.conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0] == before + 2


def test_invoke_rechecks_grant_revoked_after_authentication(tmp_path):
    path = tmp_path / 'app.db'
    with closing(db.migrate_database(path)) as conn:
        principal = api_keys.authenticate(conn, api_keys.create(conn, 'tool-caller'))
        api_keys.revoke(conn, principal.key_id)
        with pytest.raises(ToolError, match='撤销') as error:
            invoke(Context(conn, path, principal), 'research_queue', {})
        assert error.value.status == 403


def test_queue_reports_and_batch_tools(web, mcp_tools):
    import json
    from pathlib import Path

    token = api_keys.create(web.conn, 'parity')
    failed = service.submit(web.conn, '600519', 'followup-failure', question='现金流是否一致？', parent_report_id=11)
    web.conn.execute("UPDATE runs SET status='failed' WHERE id=?", (failed,))
    batch = service.create_batch(web.conn, 'parity-batch')
    queue = tool_data(mcp_tools, token, 'research_queue', {})['data']
    assert failed in [row['id'] for row in queue['active'] if row['status'] == 'failed']

    reports = tool_data(mcp_tools, token, 'research_reports', {'code': '600519'})['data']
    ids = [row['id'] for row in reports['reports']]
    assert 11 in ids and ids == sorted(ids, reverse=True) and reports['more'] is False
    assert {row['input_mode'] for row in reports['reports']} == {'blind'}
    assert tool_data(mcp_tools, token, 'research_reports', {'code': '600519', 'page': 2})['data']['reports'] == []
    followups = tool_data(mcp_tools, token, 'research_report', {'report_id': 11})['data']['followups']
    assert (failed, 'failed', f'/runs/{failed}') in {(row['id'], row['status'], row['path']) for row in followups}

    listed = tool_data(mcp_tools, token, 'research_batch_list', {})['data']['batches']
    assert next(row for row in listed if row['batch_id'] == batch)['status'] == 'queued'
    assert tool_error(mcp_tools, token, 'research_batch_request', {'request_id': 'month'})['code'] == 'conflict'
    assert tool_error(mcp_tools, token, 'research_batch', {'batch_id': 999999})['code'] == 'not_found'
    # Replay the captured entry and mark under the annual rule.
    captured = json.loads((Path(__file__).parent / 'data/batch-candidate-matrix.json').read_text())
    row = {k: v for k, v in captured['rows'][0].items() if k not in ('report_id', 'verdict', 'research_status')}
    prices = json.loads((Path(__file__).parent / 'data/screen-prices.json').read_text())
    web.conn.execute("UPDATE batches SET status='tracking',groups=?,entry=?,marks=?,"
                     "frozen_at=created_at WHERE id=?",
                     (json.dumps(groups([row], small=[])), json.dumps(prices['entry']),
                      json.dumps({'latest': prices['mark']}), batch))
    listed = tool_data(mcp_tools, token, 'research_batch_list', {})['data']['batches']
    summary = next(item for item in listed if item['batch_id'] == batch)
    assert (summary['groups']['Q20']['codes'], summary['groups']['S10']['codes']) == ([row['code']], [])
    detail = tool_data(mcp_tools, token, 'research_batch', {'batch_id': batch})['data']
    assert detail['groups']['Q20']['codes'] == [row['code']] and set(detail['returns']['values']) >= {'Q20', 'S10'}
    assert {'Q5', 'SQ3'}.isdisjoint(detail['returns']['values'])
    assert 'batch' not in detail
    full = tool_data(mcp_tools, token, 'research_batch', {'batch_id': batch, 'compact': False})['data']['batch']
    assert full['groups']['Q20']['candidates'][0]['code'] == row['code'] and 'request_id' not in full


def test_batch_admission_replays_through_mcp_but_is_not_a_web_action(web, mcp_tools, annual_clock):
    token = api_keys.create(web.conn, 'batches')
    for day in ('2026-01-02', '2026-05-07'):
        annual_clock[0] = day + 'T15:59:59+00:00'
        error = tool_error(mcp_tools, token, 'research_batch_request', {'request_id': 'month-1'})
        assert error['code'] == 'conflict' and '2026-05-08' in error['message']
    annual_clock[0] = '2026-05-07T16:00:00+00:00'
    first = tool_data(mcp_tools, token, 'research_batch_request', {'request_id': 'month-1'})['data']
    assert (first['status'], first['path']) == ('queued', f"/batches/{first['batch_id']}")
    annual_clock[0] = '2026-12-01T00:00:00+08:00'
    assert tool_data(mcp_tools, token, 'research_batch_request', {'request_id': 'month-1'})['data']['batch_id'] == first['batch_id']
    assert tool_error(mcp_tools, token, 'research_batch_request', {'request_id': 'month-2'})['code'] == 'conflict'
    assert tool_error(mcp_tools, token, 'research_batch_request', {'request_id': ' '})['code'] == 'invalid_arguments'
    for day, reason in [('2026-12-01', '本年度已有未失败批次'), ('2025-12-01', '本年度受理已结束'),
                        ('2025-05-07', '2025-05-08')]:
        annual_clock[0] = day + 'T20:00:00+08:00'
        rejected = tool_error(mcp_tools, token, 'research_batch_request', {'request_id': 'month-2'})
        assert rejected['code'] == 'conflict' and reason in rejected['message']
    origin = {'Origin': web.settings.base_url}
    with TestClient(web.app, base_url=web.settings.base_url, follow_redirects=False) as browser:
        assert browser.post('/auth/dev', headers=origin).status_code == 303
        page = browser.get('/batches')
        assert '年度基线' in page.text and 'action="/batches"' not in page.text
        csrf = page.context['csrf']
        assert browser.post('/batches', headers=origin, data={'csrf': csrf, 'request_id': 'month-1'}).status_code == 405


def test_company_lookup_distinguishes_no_match_from_outage(web, mcp_tools, monkeypatch):
    token = api_keys.create(web.conn, 'lookup')
    company = dict(web.conn.execute('SELECT company_key AS code, name AS zwjc FROM reports WHERE id=11').fetchone())
    monkeypatch.setattr(companies, 'stock_list', lambda: {company['code']: company})
    found = tool_data(mcp_tools, token, 'research_company_lookup', {'q': company['zwjc'][:2]})['data']
    assert found['company'] == {'code': company['code'], 'name': company['zwjc']} and found['choices'] == []
    assert tool_data(mcp_tools, token, 'research_company_lookup', {'q': '不存在'})['data']['gaps']

    def offline():
        raise ProviderTransportError('offline')

    monkeypatch.setattr(companies, 'stock_list', offline)
    assert tool_error(mcp_tools, token, 'research_company_lookup', {'q': '茅台'})['code'] == 'unavailable'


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


def test_independent_research_rejects_context_before_lookup_or_replay(web, mcp_tools, monkeypatch):
    import json

    token = api_keys.create(web.conn, 'independent-caller')
    before = web.conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0]
    args = dict(code='600519', request_id='ind-1', independent=True)

    def no_lookup():
        pytest.fail('replay/validation must not hit cninfo')

    def reject_context():
        for extra in ({'question': '现在能买吗'}, {'holdings_context': True}, {'parent_report_id': 39}):
            assert tool_error(mcp_tools, token, 'research_request', args | extra)['code'] == 'invalid_arguments'

    monkeypatch.setattr(companies, 'stock_list', no_lookup)
    reject_context()
    assert web.conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0] == before
    with monkeypatch.context() as patch:
        patch.setattr(companies, 'stock_list', lambda: {'600519': {'code': '600519', 'zwjc': '贵州茅台'}})
        run_id = tool_data(mcp_tools, token, 'research_request', args)['data']['run_id']
    intent, request = web.conn.execute('SELECT intent, request FROM runs WHERE id=?', (run_id,)).fetchone()
    assert intent == 'blind_second_check' and json.loads(request) == {}
    assert tool_data(mcp_tools, token, 'research_request', args)['data']['run_id'] == run_id
    assert tool_error(mcp_tools, token, 'research_request', args | {'independent': False})['code'] == 'conflict'
    reject_context()
    assert web.conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0] == before + 1


def test_database_failure_returns_service_failure_and_original_request_can_retry(tmp_path, bind_account, mcp_tools):
    with closing(db.migrate_database(tmp_path / 'app.db')) as conn:
        token = api_keys.create(conn, 'tool-caller')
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
        assert tool_error(mcp_tools, token, 'account_submit', incomplete) == {
            'code': 'invalid_arguments', 'message': 'batch.snapshot.market_values: 缺 600519 市值'}
        assert tool_error(mcp_tools, token, 'account_submit', args | {'account_id': 'other'})['code'] == 'conflict'
        assert conn.execute('SELECT count(*) FROM account_batches').fetchone()[0] == 0
        failed = tool_data(mcp_tools, token, 'account_submit', args)['data']
        assert failed['status'] == 'service_failure'
        read = tool_data(mcp_tools, token, 'account_receipt', {'account_id': 'test', 'receipt_id': failed['receipt_id']})
        assert read['data'] == failed
        assert conn.execute("SELECT count(*) FROM account_batches WHERE status='posted'").fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM account_journal').fetchone()[0] == 0
        conn.execute('DROP TRIGGER fail_journal')
        success = tool_data(mcp_tools, token, 'account_submit', args)
        assert success['data']['status'] == 'posted'
        assert tool_data(mcp_tools, token, 'account_submit', args) == success
        assert tool_data(mcp_tools, token, 'account_submit', {'batch': args['batch']}) == success
