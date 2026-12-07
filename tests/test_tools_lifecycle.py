"""Structural operations/HTTP contracts only; not broker or investment evidence."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import os
import sqlite3
import subprocess
import sys
import threading

import pytest
from fastapi.testclient import TestClient

from a_share_research import api_keys, db
from a_share_research.tools import registry, remote_mcp
from support.mcp import ORIGIN, call_tool, list_tools, rpc, tool_data, tool_error


@pytest.fixture
def database(tmp_path):
    path = tmp_path / 'lifecycle.db'
    with closing(db.migrate_database(path)) as conn:
        token = api_keys.create(conn, 'structural-lifecycle')
    return path, token


def insert_legacy_key(path):
    with closing(db.migrate_database(path)) as conn:
        return conn.execute(
            "INSERT INTO api_keys(name,created_at,role) VALUES (?,?,'research')",
            ('legacy-lifecycle', db.now()),
        ).lastrowid


@pytest.mark.parametrize('revoked_legacy_key', [False, True])
def test_ready_checks_schema_without_writing_or_migrating(database, revoked_legacy_key, mcp_app):
    path, _ = database
    if revoked_legacy_key:
        key_id = insert_legacy_key(path)
        with closing(db.migrate_database(path)) as conn:
            assert api_keys.revoke(conn, key_id)
    before = path.read_bytes()
    with TestClient(mcp_app(path), base_url='http://127.0.0.1:8620') as client:
        response = client.get('/ready')
        assert response.status_code == 200
        assert response.json() == dict(status='ready', mode='account-shadow',
            schema_version=len(db.MIGRATIONS), in_flight=0, database_ready=True)
        assert client.get('/health').json() == {'status': 'ok', 'mode': 'account-shadow'}
    assert path.read_bytes() == before


@pytest.mark.parametrize('damage', [
    'missing', 'version', 'journal-mode', 'active-research-key',
    'api_keys', 'scan_requests', 'oauth_tokens', 'account_nav_refs', 'scheduled_runs',
    'account_books', 'account_batches', 'account_journal', 'account_voids', 'account_observations',
    'account_analysis_history', 'account_position_books', 'account_projection_ids',
    'policy_v0_profiles', 'policy_v0_account_openings', 'policy_versions', 'policy_activations',
    'policy_evaluations', 'capital_recommendations', 'capital_decision_tasks', 'capital_simulations',
    'account_analysis_history.account_id', 'account_analysis_history.cycle_id',
    'policy_evaluations.capture_context', 'policy_evaluations.capture_context_hash',
])
def test_not_ready_never_creates_or_repairs_database(database, damage, mcp_app):
    path, _ = database
    if damage == 'missing':
        path.unlink()
    elif damage == 'active-research-key':
        insert_legacy_key(path)
    else:
        with closing(sqlite3.connect(path)) as conn:
            if damage == 'version':
                conn.execute(f'PRAGMA user_version={len(db.MIGRATIONS)-1}')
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
        assert client.get('/health').json() == {'status': 'ok', 'mode': 'account-shadow'}
    assert (path.read_bytes() if path.exists() else None) == before


def test_errors_release_gate_and_capacity_slots(database, monkeypatch, mcp_app):
    path, token = database
    app = mcp_app(path)
    def fail(ctx, name, arguments):
        raise sqlite3.OperationalError('Injected structural failure')
    monkeypatch.setattr(registry, 'invoke', fail)
    with TestClient(app, base_url=ORIGIN) as client:
        for _ in range(4):
            assert tool_error(client, token, 'research_cards')['code'] == 'unavailable'
            assert client.get('/ready').json()['in_flight'] == 0
            assert list_tools(client, token)
        assert rpc(client, 'invalid', 'tools/list').status_code == 401
        assert client.get('/ready').json()['in_flight'] == 0


def test_mcp_key_has_no_http_lifecycle_control_routes(database, mcp_app):
    path, token = database
    with TestClient(mcp_app(path), base_url=ORIGIN) as client:
        for endpoint in ('/pause', '/resume', '/drain', '/control', '/control/pause', '/control/resume'):
            assert client.post(endpoint, json={}, headers={'Authorization': 'Bearer ' + token, 'Origin': ORIGIN}).status_code == 404
        assert client.get('/ready').status_code == 200


def test_full_gate_admits_reads_and_discovery_but_rejects_writes_and_collectors(database, monkeypatch, mcp_app):
    path, token = database
    app = mcp_app(path)
    writing, release = threading.Barrier(3), threading.Event()
    evidence = registry.TOOLS['account_evidence']

    def slow_write(ctx, args):
        writing.wait(timeout=5)
        assert release.wait(5)
        return evidence.handler(ctx, args)

    monkeypatch.setitem(registry.TOOLS, evidence.name, replace(evidence, handler=slow_write))
    with TestClient(app, base_url=ORIGIN) as client, ThreadPoolExecutor(max_workers=2) as pool:
        writes = [pool.submit(call_tool, client, token, evidence.name, {'content_base64': content})
                  for content in ('YQ==', 'Yg==')]
        try:
            writing.wait(timeout=5)
            assert app.state.gate.status()['in_flight'] == 2
            arguments = {'content_base64': 'Yw=='}
            assert rpc(client, 'invalid', 'tools/call', {'name': evidence.name, 'arguments': arguments}).status_code == 401
            assert list_tools(client, token)
            tool_data(client, token, 'research_cards')
            collecting = replace(registry.TOOLS['research_cards'], collects=True)
            monkeypatch.setitem(registry.TOOLS, collecting.name, collecting)
            for name in (evidence.name, collecting.name):
                assert tool_error(client, token, name)['code'] == 'busy'
        finally:
            release.set()
        assert all(not write.result()['result'].get('isError') for write in writes)
        assert 'cards' in tool_data(client, token, collecting.name)['data']


def test_unhandled_tool_failure_also_releases_gate(database, monkeypatch, caplog, mcp_app):
    path, token = database
    app = mcp_app(path)
    def fail(*args, **kwargs):
        raise RuntimeError('Injected structural unexpected failure')
    monkeypatch.setattr(registry, 'invoke', fail)
    with TestClient(app, base_url=ORIGIN) as client:
        error = tool_error(client, token, 'research_cards')
        assert error['code'] == 'service_failure' and 'structural' not in error['message']
        assert any(r.name == remote_mcp.__name__ and r.exc_info for r in caplog.records)
        assert app.state.gate.status()['in_flight'] == 0
        assert client.get('/ready').status_code == 200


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
    insert_legacy_key(path)
    before = path.read_bytes()
    result = subprocess.run([sys.executable, '-c', 'import a_share_research.web'],
                            env=os.environ | {'DATA_DIR': str(tmp_path), 'PUBLIC_BASE_URL': 'http://localhost',
                                              'DEV_LOGIN': '1', 'SESSION_SECRET': 'local-startup-check-' * 2},
                            capture_output=True, text=True, timeout=15)
    assert result.returncode != 0 and '存在未撤销的 research 凭据' in result.stderr
    assert path.read_bytes() == before
