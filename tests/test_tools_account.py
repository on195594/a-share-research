"""Transport/authorization tests use explicitly structural account inputs, not broker evidence."""
import base64
import sqlite3
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from a_share_research import api_keys, db
from a_share_research.account import evidence, ledger
from a_share_research.account.reconciliation import Opening
from support.mcp import ORIGIN, tool_data, tool_error


@pytest.fixture
def mcp(mcp_app):
    return lambda path: TestClient(mcp_app(path), base_url=ORIGIN)


@pytest.mark.parametrize('damage', ['missing', 'unsafe'])
def test_recent_evidence_distinguishes_invalid_limit_from_storage_failure(tmp_path, damage, mcp):
    path = tmp_path / 'app.db'
    conn = db.migrate_database(path)
    token = api_keys.create(conn, 'test')
    conn.close()
    directory = tmp_path / 'account-evidence'
    with mcp(path) as client:
        upload = tool_data(client, token, 'account_evidence', {'content_base64': 'YQ=='})
        target = directory / upload['data']['sha256']
        if damage == 'missing':
            target.unlink()
        else:
            target.chmod(0o644)
        assert tool_error(client, token, 'account_evidence_recent', {'limit': 0})['code'] == 'invalid_arguments'
        unavailable = tool_error(client, token, 'account_evidence_recent', {'limit': 1})
        assert unavailable['code'] == 'unavailable' and '核对证据目录' in unavailable['message']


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


def test_recent_uses_latest_upload_metadata_and_excludes_internal_evidence(tmp_path, mcp):
    path = tmp_path / 'app.db'
    directory = tmp_path / 'account-evidence'
    index_capture = (Path(__file__).parent / 'data/account-nav-h00906.json').read_bytes()
    evidence.store(directory, index_capture)
    with closing(db.migrate_database(path)) as conn, mcp(path) as client:
        token = api_keys.create(conn, 'uploads')
        key_id = api_keys.authenticate(conn, token).key_id
        payload = {'content_base64': 'YQ==', 'filename': 'original.png', 'label': '第一张'}
        invalid = tool_error(client, token, 'account_evidence', payload | {'label': '长' * 81})
        assert invalid['code'] == 'invalid_arguments' and invalid['message'].startswith('label:')
        original = tool_data(client, token, 'account_evidence', payload)['data']
        sha = original['sha256']
        other = evidence.store(directory, b'original')
        evidence.record_upload(conn, other, key_id, filename='/tmp/\n')
        latest = payload | {'filename': 'C:\\fakepath\\sub/交割\t单.png', 'label': '成交明细'}
        assert tool_data(client, token, 'account_evidence', latest)['data'] == original

        rows = conn.execute('SELECT key_id, label, uploaded_at FROM account_evidence_uploads WHERE sha256=? ORDER BY id',
                            (sha,)).fetchall()
        assert [(row['key_id'], row['label']) for row in rows] == [(key_id, '第一张'), (key_id, '成交明细')]
        recent = tool_data(client, token, 'account_evidence_recent')['data']
        first, second = recent['evidence']
        assert datetime.fromisoformat(first['uploaded_at']).utcoffset() is not None
        assert first == dict(sha256=sha, uploaded_at=rows[-1]['uploaded_at'], filename='交割单.png',
                             label='成交明细', size_bytes=1)
        assert (second['sha256'], second['filename'], second['label']) == (other, None, None)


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


def test_paging_reads_are_reached_only_through_bounded_tool_arguments():
    # 8db7c83 left the page bounds to AccountEvents and CycleAnalysisHistory alone: SQLite reads LIMIT -1 as no limit,
    # so a new caller that skips those models (say a web route passing query-string ints) must add the bounds too.
    import ast
    import a_share_research

    package = Path(a_share_research.__file__).parent
    readers = {('ledger', 'events'), ('cycle_store', 'history')}
    found = set()
    for path in package.rglob('*.py'):
        own = {path.stem}
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and (node.value.id, node.attr) in readers:
                found.add(path.relative_to(package).as_posix())
            elif isinstance(node, ast.ImportFrom) and node.module and any(
                    node.module.endswith(module) and alias.name == name for module, name in readers for alias in node.names):
                found.add(path.relative_to(package).as_posix())
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and any(
                    (stem, node.id) in readers for stem in own):
                found.add(path.relative_to(package).as_posix())
    assert found == {'tools/registry.py'}
