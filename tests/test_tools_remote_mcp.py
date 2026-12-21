"""Public MCP contracts over ASGI, with local grants and captured research only."""
import hashlib
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from a_share_research import api_keys, db, oauth_store, reading
from a_share_research.core.market_data import ProviderTransportError
from a_share_research.account import evidence, ledger
from a_share_research.account.reconciliation import Opening
from a_share_research.tools import registry, remote_mcp
from a_share_research.tools.control import Gate
from a_share_research.tools.registry import TOOLS, visible_tools
from support.continuation import load
from jsonschema import Draft202012Validator
from support.mcp import MODERN, ORIGIN, RESOURCE, call_tool, list_tools, rpc, tool_data, tool_error
from support.web import legacy_web_proxy

LEGACY = '2025-11-25'


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.setenv('CACHE_DB_PATH', str(tmp_path / 'cache.db'))
    path = tmp_path / 'app.db'
    with closing(db.migrate_database(path)) as conn:
        tokens = {role: api_keys.create(conn, role, role=role) for role in ('assistant', 'owner')}
    return path, tokens


@pytest.fixture
def remote(database, mcp_app):
    path, tokens = database
    app = mcp_app(path, gate=Gate(limit=1))
    with TestClient(app, base_url=ORIGIN) as client:
        yield client, tokens


def call(client, token, name, arguments=None, *, version=MODERN):
    response = rpc(client, token, 'tools/call', {'name': name, 'arguments': arguments or {}}, version=version)
    assert response.status_code == 200, response.text
    assert response.headers['content-type'].startswith('application/json')
    return response.json()['result']


def assert_unauthorized(response):
    assert response.status_code == 401
    assert response.headers['www-authenticate'] == ('Bearer error="invalid_token", error_description="Authentication required", '
                                                    f'resource_metadata="{ORIGIN}/.well-known/oauth-protected-resource/mcp"')


def test_public_auth_rechecks_each_credential_and_its_audience(remote, database):
    client, tokens = remote
    path, _ = database
    params = {'name': 'research_queue', 'arguments': {}}
    with closing(db.migrate_database(path)) as conn:
        oauth_store.register_client(conn, 'browser', 'Browser', ['https://client.example/callback'])
        grant = oauth_store.create_grant(conn, 'browser')
        expiry = time.time() + 300
        conn.execute('INSERT INTO sessions VALUES (?,?)', (hashlib.sha256(b'browser-cookie').hexdigest(), expiry))
        for token, kind, resource, until in [('access', 'access', RESOURCE, expiry), ('refresh', 'refresh', RESOURCE, expiry),
                                             ('wrong', 'access', ORIGIN + '/other', expiry), ('expired', 'access', RESOURCE, 0)]:
            oauth_store.save_token(conn, token, kind=kind, resource=resource, expires_at=until, grant_id=grant)

        for token in [None, 'refresh', 'wrong', 'expired', tokens['owner']]:
            assert_unauthorized(rpc(client, token, 'tools/call', params))
        assert_unauthorized(rpc(client, tokens['owner'], 'tools/list'))
        assert_unauthorized(rpc(client, None, 'tools/list', headers={'Cookie': 'session=browser-cookie'}))

        legacy_token = 'legacy-web-pat'
        proxy = legacy_web_proxy(conn, legacy_token)
        assert api_keys.web_proxy_principal(conn) is None
        assert rpc(client, legacy_token, 'tools/list').status_code == 200
        assert api_keys.strip_token(conn, proxy.key_id)
        assert_unauthorized(rpc(client, legacy_token, 'tools/list'))
        assert api_keys.web_proxy_principal(conn) == proxy

        for token in [tokens['assistant'], 'access']:
            assert not call(client, token, 'research_queue').get('isError')
        scan_args = {'request_id': 'scan-with-token-rotation'}
        scan = call(client, 'access', 'research_scan_request', scan_args)['structuredContent']['data']
        conn.execute("UPDATE scans SET status='done' WHERE id=?", (scan['scan_id'],))
        assert conn.execute("UPDATE oauth_tokens SET revoked_at=? WHERE token_hash=?",
                            (db.now(), hashlib.sha256(b'access').hexdigest())).rowcount == 1
        assert api_keys.revoke(conn, api_keys.authenticate(conn, tokens['assistant']).key_id)
        for token in ['access', tokens['assistant']]:
            assert_unauthorized(rpc(client, token, 'tools/call', params))

        oauth_store.save_token(conn, 'next-access', kind='access', resource=RESOURCE, expires_at=expiry, grant_id=grant)
        replay = call(client, 'next-access', 'research_scan_request', scan_args)['structuredContent']['data']
        assert (replay['scan_id'], replay['status']) == (scan['scan_id'], 'done')
        assert api_keys.revoke(conn, grant)
        assert_unauthorized(rpc(client, 'next-access', 'tools/list'))


def test_catalog_matches_registry_visibility_schemas_and_operation_semantics(remote):
    client, tokens = remote
    token = tokens['assistant']
    registered = [tool.describe() for tool in visible_tools()]
    response = rpc(client, token, 'tools/list')
    assert response.status_code == 200
    catalog = {tool['name']: tool for tool in response.json()['result']['tools']}
    assert set(catalog) == {tool['name'] for tool in registered}
    for tool in registered:
        actual = catalog[tool['name']]
        assert actual['description'] == tool['description']
        assert actual['inputSchema'] == tool['input_schema']
        assert actual['outputSchema'] == remote_mcp.page_url_schema(tool['output_schema'])
        assert actual['annotations']['readOnlyHint'] == (tool['access'] == 'read')
        assert actual['annotations']['idempotentHint'] == tool['idempotent']
        if tool['access'] == 'read' and 'data' in actual['outputSchema']['properties']:
            ref = actual['outputSchema']['properties']['data']['$ref'].removeprefix('#/$defs/')
            data_schema = actual['outputSchema']['$defs'][ref]
            assert data_schema['properties'] and data_schema['additionalProperties'] is True
    assert 'account_evidence_recent' not in catalog
    assert catalog['account_submit']['annotations']['destructiveHint'] is True
    assert catalog['account_evidence']['annotations']['destructiveHint'] is False
    assert catalog['account_evidence']['annotations']['idempotentHint'] is True
    # NotRequired fields stay omitted when absent, extra fields survive, and a forged wrong-typed variant is rejected.
    guide_list = TOOLS['policy_guide'].result.model_validate({'data': {
        'identity': 'policy:test', 'code_commit': 'deadbeef', 'paths': ['SKILL.md'], 'extra_note': 'kept',
    }}).model_dump(mode='json')['data']
    assert 'path' not in guide_list and 'content' not in guide_list and guide_list['extra_note'] == 'kept'
    with pytest.raises(ValidationError):
        # Synthetic malformed variant: queried_at must be str, not int.
        TOOLS['research_queue'].result.model_validate({
            'data': {'active': [], 'queried_at': 1},
        })


def test_legacy_initialize_and_call_share_the_registry_result(remote, database):
    client, tokens = remote
    with closing(db.migrate_database(database[0])) as conn:
        load(conn)
    token = tokens['assistant']
    instructions = rpc(client, token, 'server/discover').json()['result']['instructions']
    skill = Path(__file__).resolve().parents[1] / 'skill/a-share/SKILL.md'
    assert hashlib.sha256(skill.read_bytes()).hexdigest()[:12] in instructions
    for version in ('2025-03-26', '2025-06-18', LEGACY):
        handshake = rpc(client, token, 'initialize', {'protocolVersion': version, 'capabilities': {},
                        'clientInfo': {'name': 'asgi-test', 'version': '1'}}, version=version)
        assert 'mcp-session-id' not in handshake.headers
        negotiated = handshake.json()['result']
        assert negotiated['protocolVersion'] == version and negotiated['instructions'] == instructions
    for version in ('2025-06-18', LEGACY, MODERN):
        result = call(client, token, 'research_report', {'report_id': 39}, version=version)
        assert not result.get('isError')
        assert result['structuredContent']['data']['id'] == 39
        text, = result['content']
        assert text['type'] == 'text' and json.loads(text['text']) == result['structuredContent']


def test_web_paths_arrive_as_absolute_links_declared_in_the_output_schema(remote, database):
    client, tokens = remote
    with closing(db.migrate_database(database[0])) as conn:
        load(conn)
    token = tokens['assistant']
    catalog = {tool['name']: tool for tool in rpc(client, token, 'tools/list').json()['result']['tools']}
    code = tool_data(client, token, 'research_report', {'report_id': 39})['data']['code'][:6]
    listed = tool_data(client, token, 'research_reports', {'code': code})
    Draft202012Validator(catalog['research_reports']['outputSchema']).validate(listed)
    assert listed['data']['page_url'] == ORIGIN + f'/stock/{code}'
    assert listed['data']['reports'] and all(item['page_url'] == ORIGIN + item['path'] for item in listed['data']['reports'])

    def declared(schema, node):
        while '$ref' in node:
            node = schema['$defs'][node['$ref'].rsplit('/', 1)[1]]
        return node

    def data_props(name):
        schema = catalog[name]['outputSchema']
        return schema, declared(schema, schema['properties']['data'])['properties']

    for name in ('research_reports', 'research_request', 'research_scan_request',
                 'research_batch_request', 'research_batch_annual_request'):
        assert data_props(name)[1]['page_url'] == remote_mcp.PAGE_URL, name
    schema, props = data_props('research_reports')
    assert declared(schema, declared(schema, props['reports'])['items'])['properties']['page_url'] == remote_mcp.PAGE_URL


@pytest.mark.parametrize('version', [LEGACY, MODERN])
def test_invalid_json_never_records_an_account_observation(remote, database, bind_account, version):
    client, tokens = remote
    path, _ = database
    token = tokens['assistant']
    directory = path.parent / 'account-evidence'
    sha = evidence.store(directory, b'Structural account opening')
    with closing(db.migrate_database(path)) as conn:
        ledger.initialize(conn, api_keys.authenticate(conn, token), 'test', Opening(positions={}, cash='100'),
                          datetime(2026, 11, 1), directory, sha, tolerance=Decimal(0))
        bind_account(conn, 'test')
        args = dict(evidence_hash=sha, observation={'observed_at': '2026-11-11T15:00:00+08:00', 'cash': '100'})
        for target, fragment in (
            ('"cash": "100"', '"cash": "5", "cash": "100"'),
            ('"cash": "100"', '"cash": NaN'),
            ('"cash": "100"', '"cash": 1e999'),
            ('"evidence_hash":', '"account_id": "a", "account_id": "b", "evidence_hash":'),
        ):
            def invalid(envelope, target=target, fragment=fragment):
                return json.dumps(envelope).replace(target, fragment)

            response = rpc(client, token, 'tools/call', {'name': 'account_observe', 'arguments': args},
                           version=version, serialize=invalid)
            assert response.status_code == 400 and response.json()['error']['code'] == -32700
        assert conn.execute('SELECT COUNT(*) FROM account_observations').fetchone()[0] == 0
        assert not call(client, token, 'account_observe', args, version=version).get('isError')
        assert conn.execute('SELECT COUNT(*) FROM account_observations').fetchone()[0] == 1


def test_gate_preserves_reads_and_replays_original_write_when_capacity_returns(remote, database):
    client, tokens = remote
    token = tokens['assistant']
    gate = client.app.state.gate
    with closing(db.migrate_database(database[0])) as conn:
        load(conn)
    args = dict(request_id='gate-scan')
    with gate.slot():
        assert 'tools' in rpc(client, token, 'tools/list').json()['result']
        assert not call(client, token, 'research_queue').get('isError')
        busy = call(client, token, 'research_scan_request', args)
        assert busy['isError'] and '重试' in busy['content'][0]['text']
    receipt = call(client, token, 'research_scan_request', args)['structuredContent']['data']
    assert call(client, token, 'research_scan_request', args)['structuredContent']['data']['scan_id'] == receipt['scan_id']


def test_chunked_json_over_limit_is_rejected_and_rest_transport_is_retired(remote, monkeypatch):
    client, tokens = remote
    monkeypatch.setattr(remote_mcp, 'MAX_BODY_SIZE', 256)
    headers = {'Authorization': 'Bearer ' + tokens['assistant'], 'Content-Type': 'application/json'}
    response = client.post('/mcp', headers=headers, content=iter([b'{}', b' ' * 255]))
    assert response.status_code == 413 and response.json()['error']['code'] == -32700
    assert client.get('/tools', headers=headers).status_code == 404
    assert client.post('/tools/research_queue', headers=headers | {'Origin': ORIGIN}, content=b'{}').status_code == 404


def test_each_tool_call_logs_caller_tool_code_and_field_path(remote, caplog):
    client, tokens = remote
    token = tokens['assistant']
    caplog.set_level(logging.INFO, logger='a_share_research.tools.remote_mcp.calls')
    assert not call(client, token, 'research_queue').get('isError')
    call(client, token, 'research_report', {'report_id': 'wrong-type'})
    rpc(client, token, 'tools/call', {'name': 'missing', 'arguments': {}})
    lines = [json.loads(r.getMessage().removeprefix('mcp_call ')) for r in caplog.records
             if r.name == 'a_share_research.tools.remote_mcp.calls']
    assert [(line['tool'], line['code']) for line in lines] == [
        ('research_queue', 'ok'), ('research_report', 'invalid_arguments'), ('missing', 'unknown_tool')]
    assert len({line['key_id'] for line in lines}) == 1 and lines[0]['bytes'] > 0
    assert 'report_id' in lines[1]['detail'] and token not in caplog.text


def test_tool_errors_keep_field_paths_and_hide_upstream_exceptions(remote, monkeypatch):
    client, tokens = remote
    token = tokens['assistant']
    for name in ['missing', 'research.queue']:
        error = rpc(client, token, 'tools/call', {'name': name, 'arguments': {}}).json()['error']
        assert error['code'] == -32602
    malformed = rpc(client, token, 'tools/call', {'name': 'research_report', 'arguments': ['wrong-shape']}).json()['error']
    assert malformed['code'] == -32602 and 'arguments' in malformed['message']
    invalid = call(client, token, 'research_report', {'report_id': 'wrong-type'})
    assert invalid['isError'] and 'report_id' in invalid['content'][0]['text']
    assert invalid.get('structuredContent') is None
    assert json.loads(invalid['content'][0]['text'])['error']['code'] == 'invalid_arguments'
    absent = call(client, token, 'research_report', {'report_id': 99})
    assert absent['isError'] and '报告' in absent['content'][0]['text']

    def upstream_unavailable(conn):
        raise ProviderTransportError('private upstream URL')

    monkeypatch.setattr(reading, 'active_runs', upstream_unavailable)
    failure = call(client, token, 'research_queue')
    assert failure['isError'] and '重试' in failure['content'][0]['text']
    assert 'private upstream URL' not in json.dumps(failure)


def test_legacy_list_and_protocol_failures_do_not_disclose_internal_errors(remote, monkeypatch, caplog):
    client, tokens = remote

    def unavailable(*args, **kwargs):
        raise RuntimeError('internal failure detail')

    for method, owner, attribute in [('tools/list', registry, 'visible_tools'),
                                     ('ping', remote_mcp.Server, 'get_request_handler')]:
        caplog.clear()
        with monkeypatch.context() as patch:
            patch.setattr(owner, attribute, unavailable)
            error = rpc(client, tokens['assistant'], method, version=LEGACY).json()['error']
        assert error['code'] == -32603 and '重试' in error['message']
        assert 'internal failure detail' not in json.dumps(error)
        assert any(r.name == remote_mcp.__name__ and r.exc_info for r in caplog.records)


def test_exact_http_endpoint_validates_host_and_never_opens_a_stream(remote, monkeypatch):
    client, tokens = remote
    token = tokens['assistant']
    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, 'connect', lambda *a, **kw: pytest.fail('Invalid host/origin must not open SQLite'))
        for header in [{'Host': 'other.example'}, {'Origin': 'https://other.example'}]:
            for method in ['GET', 'POST']:
                assert client.request(method, '/mcp', headers={'Authorization': 'Bearer ' + token} | header).status_code == 421
        assert client.get('/login', headers={'Host': 'other.example'}).status_code == 403
    for method in ('GET', 'DELETE'):
        response = client.request(method, '/mcp', headers={'Authorization': 'Bearer ' + token,
                                  'Accept': 'text/event-stream', 'MCP-Protocol-Version': LEGACY})
        assert response.status_code == 405


def test_public_resource_with_explicit_default_port_accepts_canonical_host(database, mcp_app):
    path, tokens = database
    app = mcp_app(path, base_url='https://Stock.Example:443')
    with TestClient(app, base_url='https://stock.example') as client:
        for host in ['Stock.EXAMPLE', 'Stock.EXAMPLE:443']:
            weekly = tool_data(client, tokens['assistant'], 'research_scan_weekly', {},
                               headers={'Host': host, 'Origin': 'https://' + host})
            assert weekly['data']['page_url'] == 'https://stock.example/scans/weekly'
        assert rpc(client, None, 'tools/list').headers['www-authenticate'].endswith(
            'resource_metadata="https://stock.example/.well-known/oauth-protected-resource/mcp"')
        assert rpc(client, tokens['assistant'], 'tools/list', headers={'Host': 'stock.example:444'}).status_code == 421


@pytest.mark.parametrize('resource', [
    '/mcp', 'ftp://stock.example/mcp', 'https://stock.example/', 'https://stock.example/mcp/',
    'https://user:password@stock.example/mcp', 'https://stock.example/mcp?query',
    'https://stock.example/mcp#anchor', 'https://stock.example/mcp?', 'https://stock.example/mcp#',
    'https://stock.example:99999/mcp',
])
def test_resource_requires_absolute_mcp_url_without_userinfo_query_or_fragment(resource):
    with pytest.raises(ValueError):
        remote_mcp.mcp_router(resource, None, None, Gate())


@pytest.fixture
def oauth_access_tokens(database):
    tokens = ('first-access', 'second-access')
    with closing(db.migrate_database(database[0])) as conn:
        oauth_store.register_client(conn, 'browser', 'Browser', ['https://client.example/callback'])
        for token in tokens:
            grant = oauth_store.create_grant(conn, 'browser')
            oauth_store.save_token(conn, token, kind='access', resource=RESOURCE,
                                   expires_at=time.time() + 300, grant_id=grant)
    return tokens


def test_distinct_oauth_grants_do_not_reuse_scan_request(remote, database, oauth_access_tokens):
    client, _ = remote
    first, second = oauth_access_tokens
    args = {'request_id': 'same-request-id'}
    original = call(client, first, 'research_scan_request', args)['structuredContent']['data']['scan_id']
    # Finish the scan to distinguish request replay from sharing the single active scan.
    with closing(db.migrate_database(database[0])) as conn:
        conn.execute("UPDATE scans SET status='done' WHERE id=?", (original,))
    fresh = call(client, second, 'research_scan_request', args)['structuredContent']['data']['scan_id']
    assert fresh != original
    assert call(client, first, 'research_scan_request', args)['structuredContent']['data']['scan_id'] == original


def test_revoked_oauth_client_loses_access_immediately(remote, database, oauth_access_tokens):
    client, _ = remote
    token = oauth_access_tokens[0]
    assert 'tools' in rpc(client, token, 'tools/list').json()['result']
    with closing(db.migrate_database(database[0])) as conn:
        assert oauth_store.revoke_client(conn, 'browser')
    assert_unauthorized(rpc(client, token, 'tools/list'))


def test_preauthenticated_mcp_read_tool_uses_physical_read_only_connection(remote, database, monkeypatch):
    client, tokens = remote
    path, _ = database
    tool = TOOLS['research_queue']

    def attempt_write(ctx, args):
        db.create_run(ctx.connection, '600519')
        return {'data': {}}

    monkeypatch.setitem(TOOLS, tool.name, replace(tool, handler=attempt_write))
    result = call(client, tokens['assistant'], 'research_queue')
    assert result['isError'] is True
    with closing(db.migrate_database(path)) as conn:
        assert conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0] == 0


def test_large_json_request_offloads_parse_to_threadpool(remote, monkeypatch):
    client, tokens = remote
    offloaded = []
    real_threadpool = remote_mcp.run_in_threadpool

    async def spy(func, *args, **kwargs):
        if func is remote_mcp.parse_object:
            offloaded.append(len(args[0]))
        return await real_threadpool(func, *args, **kwargs)

    monkeypatch.setattr(remote_mcp, 'run_in_threadpool', spy)
    assert rpc(client, tokens['assistant'], 'tools/list').status_code == 200
    assert offloaded == []

    big_valid = call(client, tokens['assistant'], 'research_search', {'query': 'a' * 70000})
    assert big_valid.get('isError') is True
    assert len(offloaded) == 1 and offloaded[0] > 64 * 1024

    big_bad = client.post(
        '/mcp',
        content=b'{"jsonrpc": "2.0", "id": 1, "method": "tools/list", "pad": "' + b'x' * 70000,
        headers={'Authorization': f'Bearer {tokens["assistant"]}', 'Accept': 'application/json',
                 'Content-Type': 'application/json', 'Mcp-Protocol-Version': MODERN},
    )
    assert big_bad.status_code == 400
    assert len(offloaded) == 2 and offloaded[1] > 64 * 1024


def _insert_legacy_key(path):
    with closing(db.migrate_database(path)) as conn:
        return conn.execute(
            "INSERT INTO api_keys(name,created_at,role) VALUES (?,?,'research')",
            ('legacy-lifecycle', db.now()),
        ).lastrowid


@pytest.fixture
def lifecycle_db(tmp_path):
    path = tmp_path / 'lifecycle.db'
    with closing(db.migrate_database(path)) as conn:
        token = api_keys.create(conn, 'structural-lifecycle')
    return path, token


@pytest.mark.parametrize('revoked_legacy_key', [False, True])
def test_ready_checks_schema_without_writing_or_migrating(lifecycle_db, revoked_legacy_key, mcp_app):
    path, _ = lifecycle_db
    if revoked_legacy_key:
        key_id = _insert_legacy_key(path)
        with closing(db.migrate_database(path)) as conn:
            assert api_keys.revoke(conn, key_id)
    before = path.read_bytes()
    with TestClient(mcp_app(path), base_url='http://127.0.0.1:8620') as client:
        response = client.get('/ready')
        assert response.status_code == 200
        assert response.json() == dict(status='ready',
            schema_version=db.SCHEMA_VERSION, in_flight=0, database_ready=True)
        assert client.get('/health').json() == {'status': 'ok'}
    assert path.read_bytes() == before


@pytest.mark.parametrize('damage', [
    'missing', 'version', 'journal-mode', 'active-research-key',
    'account_books.account_scope', 'policy_versions',
])
def test_not_ready_never_creates_or_repairs_database(lifecycle_db, damage, mcp_app):
    path, _ = lifecycle_db
    if damage == 'missing':
        path.unlink()
    elif damage == 'active-research-key':
        _insert_legacy_key(path)
    else:
        with closing(sqlite3.connect(path)) as conn:
            if damage == 'version':
                conn.execute(f'PRAGMA user_version={db.SCHEMA_VERSION - 1}')
            elif damage == 'journal-mode':
                assert conn.execute('PRAGMA journal_mode=DELETE').fetchone() == ('delete',)
            elif '.' in damage:
                table, column = damage.split('.')
                conn.execute(f'ALTER TABLE {table} RENAME COLUMN {column} TO missing_{column}')
            else:
                conn.execute(f'DROP TABLE {damage}')
    before = path.read_bytes() if path.exists() else None
    with TestClient(mcp_app(path), base_url='http://127.0.0.1:8620') as client:
        response = client.get('/ready')
        assert response.status_code == 503
        assert response.json()['status'] == 'not-ready'
        assert response.json()['database_ready'] is False
        assert client.get('/health').json() == {'status': 'ok'}
    assert (path.read_bytes() if path.exists() else None) == before


@pytest.mark.parametrize(('exc_factory', 'expected_code', 'check_logs'), [
    (lambda: sqlite3.OperationalError('Injected structural failure'), 'unavailable', False),
    (lambda: RuntimeError('Injected structural unexpected failure'), 'service_failure', True),
])
def test_errors_release_gate_and_capacity_slots(database, monkeypatch, caplog, mcp_app,
                                               exc_factory, expected_code, check_logs):
    path, tokens = database
    token = tokens['assistant']
    app = mcp_app(path)

    def fail(ctx, name, arguments):
        raise exc_factory()

    monkeypatch.setattr(registry, 'invoke', fail)
    with TestClient(app, base_url=ORIGIN) as client:
        for _ in range(4 if not check_logs else 1):
            error = tool_error(client, token, 'research_queue')
            assert error['code'] == expected_code and 'structural' not in error['message']
            assert app.state.gate.status()['in_flight'] == 0
            assert client.get('/ready').json()['in_flight'] == 0
            assert list_tools(client, token)
        if check_logs:
            assert any(r.name == remote_mcp.__name__ and r.exc_info for r in caplog.records)
        else:
            assert rpc(client, 'invalid', 'tools/list').status_code == 401
            assert client.get('/ready').json()['in_flight'] == 0


def test_mcp_key_has_no_http_lifecycle_control_routes(database, mcp_app):
    path, tokens = database
    token = tokens['assistant']
    with TestClient(mcp_app(path), base_url=ORIGIN) as client:
        for endpoint in ('/pause', '/resume', '/drain', '/control', '/control/pause', '/control/resume'):
            assert client.post(endpoint, json={}, headers={'Authorization': 'Bearer ' + token, 'Origin': ORIGIN}).status_code == 404
        assert client.get('/ready').status_code == 200


def test_full_gate_admits_reads_and_discovery_but_rejects_writes_and_collectors(database, monkeypatch, mcp_app):
    path, tokens = database
    token = tokens['assistant']
    app = mcp_app(path)
    writing, release = threading.Barrier(3), threading.Event()
    evidence_tool = registry.TOOLS['account_evidence']

    def slow_write(ctx, args):
        writing.wait(timeout=5)
        assert release.wait(5)
        return evidence_tool.handler(ctx, args)

    monkeypatch.setitem(registry.TOOLS, evidence_tool.name, replace(evidence_tool, handler=slow_write))
    with TestClient(app, base_url=ORIGIN) as client, ThreadPoolExecutor(max_workers=2) as pool:
        writes = [pool.submit(call_tool, client, token, evidence_tool.name, {'content_base64': content})
                  for content in ('YQ==', 'Yg==')]
        try:
            writing.wait(timeout=5)
            assert app.state.gate.status()['in_flight'] == 2
            arguments = {'content_base64': 'Yw=='}
            assert rpc(client, 'invalid', 'tools/call', {'name': evidence_tool.name, 'arguments': arguments}).status_code == 401
            assert list_tools(client, token)
            tool_data(client, token, 'research_queue')
            collecting = replace(registry.TOOLS['research_queue'], collects=True)
            monkeypatch.setitem(registry.TOOLS, collecting.name, collecting)
            for name in (evidence_tool.name, collecting.name):
                assert tool_error(client, token, name)['code'] == 'busy'
        finally:
            release.set()
        assert all(not write.result()['result'].get('isError') for write in writes)
        assert 'active' in tool_data(client, token, collecting.name)['data']


def test_default_web_probe_before_first_migration(tmp_path):
    missing = tmp_path / 'missing'
    result = subprocess.run([sys.executable, '-c', """
from fastapi.testclient import TestClient
from a_share_research.web import app
with TestClient(app, base_url="http://127.0.0.1:8620") as client:
    assert client.get("/health").status_code == 200
    response = client.get("/ready")
    assert response.status_code == 503 and response.json()["status"] == "not-ready"
"""], env=os.environ | {'DATA_DIR': str(missing), 'PUBLIC_BASE_URL': 'http://localhost',
                       'DEV_LOGIN': '1', 'SESSION_SECRET': 'local-startup-check-' * 2},
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert not missing.exists()


def test_web_startup_rejects_active_research_key(tmp_path):
    path = tmp_path / 'app.db'
    _insert_legacy_key(path)
    before = path.read_bytes()
    result = subprocess.run([sys.executable, '-c', 'import a_share_research.web'],
                            env=os.environ | {'DATA_DIR': str(tmp_path), 'PUBLIC_BASE_URL': 'http://localhost',
                                              'DEV_LOGIN': '1', 'SESSION_SECRET': 'local-startup-check-' * 2},
                            capture_output=True, text=True, timeout=15)
    assert result.returncode != 0 and '存在未撤销的 research 凭据' in result.stderr
    assert path.read_bytes() == before
