"""Transport/authorization tests use explicitly structural account inputs, not broker evidence."""
import base64
import hashlib
import sqlite3
from contextlib import closing
from datetime import datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from a_share_research import api_keys, db
from a_share_research.account import evidence, ledger
from a_share_research.account.reconciliation import Opening
from support.mcp import ORIGIN, tool_data, tool_error


@pytest.fixture
def mcp(mcp_app):
    return lambda path: TestClient(mcp_app(path), base_url=ORIGIN)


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
def test_paging_arguments_are_rejected_at_the_tool_boundary(tmp_path, mcp, tool, arguments):
    """Ledger and cycle history paging trust their typed callers; the tool models own the bounds."""
    path = tmp_path / 'app.db'
    conn = db.migrate_database(path)
    token = api_keys.create(conn, 'test')
    conn.close()
    with mcp(path) as client:
        assert tool_error(client, token, tool, arguments)['code'] == 'invalid_arguments'


def test_upload_returns_the_content_hash_and_repeats_are_idempotent(tmp_path, mcp):
    path = tmp_path / 'app.db'
    with closing(db.migrate_database(path)) as conn, mcp(path) as client:
        token = api_keys.create(conn, 'uploads')
        payload = {'content_base64': 'YQ=='}
        invalid = tool_error(client, token, 'account_evidence', payload | {'filename': 'a.png'})
        assert invalid['code'] == 'invalid_arguments' and invalid['message'].startswith('filename:')
        first = tool_data(client, token, 'account_evidence', payload)['data']
        assert first == {'sha256': hashlib.sha256(b'a').hexdigest()}
        assert tool_data(client, token, 'account_evidence', payload)['data'] == first
        assert list((tmp_path / 'account-evidence').iterdir()) == [tmp_path / 'account-evidence' / first['sha256']]


def test_account_observation_is_idempotent_and_rejects_mismatched_account_id(tmp_path, bind_account, mcp):
    path = tmp_path / 'app.db'
    conn = db.migrate_database(path)
    token = api_keys.create(conn, 'observation')
    conn.close()
    payload = {'content_base64': base64.b64encode(b'Structural transport evidence, no financial assertions').decode()}
    with mcp(path) as client:
        sha = tool_data(client, token, 'account_evidence', payload)['data']['sha256']
        assert evidence.verify(tmp_path / 'account-evidence', sha)
        with db.migrate_database(path) as conn:
            principal = api_keys.authenticate(conn, token)
            ledger.initialize(conn, principal, 'test', Opening(positions={}, cash='100'), datetime(2026, 11, 1),
                              tmp_path / 'account-evidence', sha, tolerance=Decimal(0))
            bind_account(conn, 'test')
        args = dict(evidence_hash=sha,
                    observation={'observed_at':'2026-11-11T15:00:00+08:00','cash':'100'})
        result = tool_data(client, token, 'account_observe', args)
        assert result['data']['trades_recorded'] is False
        assert tool_data(client, token, 'account_observe', args | {'account_id': 'test'}) == result
        wrong = tool_error(client, token, 'account_observe', args | {'account_id': 'other'})
        assert wrong['code'] == 'conflict' and 'account_id' in wrong['message']
    conn = db.migrate_database(path)
    assert conn.execute('SELECT count(*) FROM account_journal').fetchone()[0] == 0
    conn.close()


def test_account_state_requires_a_unique_binding_even_with_explicit_id(tmp_path, bind_account, mcp):
    path = tmp_path / 'app.db'
    conn = db.migrate_database(path)
    token = api_keys.create(conn, 'binding')
    principal = api_keys.authenticate(conn, token)
    directory = tmp_path / 'account-evidence'
    sha = evidence.store(directory, b'Structural account opening')
    ledger.initialize(conn, principal, 'test', Opening(positions={}, cash='100'), datetime(2026, 11, 1),
                      directory, sha, tolerance=Decimal(0))
    with mcp(path) as client:
        unbound = tool_error(client, token, 'account_state', {'account_id': 'test'})
        assert unbound['code'] == 'conflict' and '绑定' in unbound['message']
        bind_account(conn, 'test')
        assert tool_data(client, token, 'account_state') == tool_data(client, token, 'account_state', {'account_id': 'test'})
        # Only one account may be bound, including when a second valid account exists.
        ledger.initialize(conn, principal, 'other', Opening(positions={}, cash='0'), datetime(2026, 11, 1),
                          directory, sha, tolerance=Decimal(0))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE account_books SET is_bound=1 WHERE account_id='other'")
    conn.close()


def test_database_failure_returns_service_failure_and_original_request_can_retry(tmp_path, bind_account, mcp):
    path = tmp_path / 'app.db'
    conn = db.migrate_database(path)
    token = api_keys.create(conn, 'test')
    principal = api_keys.authenticate(conn, token)
    sha = evidence.store(tmp_path / 'account-evidence', b'Structural database rollback evidence')
    ledger.initialize(conn, principal, 'test', Opening(positions={},cash='100'), datetime(2026,11,1),
                      tmp_path / 'account-evidence', sha, tolerance=Decimal(0))
    bind_account(conn, 'test')
    conn.execute("CREATE TRIGGER fail_journal BEFORE INSERT ON account_journal BEGIN SELECT RAISE(ABORT,'test'); END")
    args = dict(account_id='test', batch=dict(expected_version=0,evidence_hashes=[sha],
                events=[dict(kind='deposit',cash='5',occurred_at='2026-11-11T15:00:00+08:00')],
                snapshot=dict(positions={},cash='105',market_values={},total_assets='105')))
    with mcp(path) as client:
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
    conn.close()
