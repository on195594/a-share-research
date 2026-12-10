"""Structural state transitions only; these invented fixtures are not investment evidence."""
import json
import sqlite3

import pytest
from pydantic import ValidationError

from a_share_research import integrity
from a_share_research.account import cycle_store, evidence, ledger
from support.account_analysis import append, request, start_cycle


def test_cycle_import_retains_missing_legacy_fields(branch):
    conn, principal, *_ = branch
    before = list(conn.execute('SELECT * FROM account_position_books'))
    result = start_cycle(branch)
    assert result['source'] == 'cycle_open' and result['version'] == 0
    assert result['evidence_hashes'] == [branch[3]]
    l3 = result['snapshot']['l3_conditions'][0]
    assert l3['evidence'] is None and l3['thesis_version_id'] is None
    assert l3['condition_scope'] == 'legacy_unclassified'
    assert list(conn.execute('SELECT * FROM account_position_books')) == before


def test_append_is_atomic_idempotent_and_keeps_original_and_legacy(branch):
    conn, principal, *_ = branch
    base = start_cycle(branch)
    before = list(conn.execute('SELECT * FROM account_position_books'))
    value = request(branch,[dict(kind='l3',id=1,status='watch',as_of='2026-11-11',
        evidence='Structural evidence',evidence_cadence='quarterly'),
        dict(kind='alert',id=1,status='pending',evidence='Structural pending explanation'),
        dict(kind='tier',tier='tier2',status='completed')])
    result = append(branch,value)
    assert result['version'] == 1 and base['version'] == 0
    assert result['source'] == 'assistant' and result['actor_key_id'] == principal.key_id
    assert result['evidence_hashes'] == [branch[3]]
    assert append(branch,value) == result
    assert cycle_store.current(conn, 'a', 'legacy:1') == result
    assert result['snapshot']['l3_conditions'][0]['status'] == 'watch'
    assert result['snapshot']['alerts'][0]['status'] == 'pending'
    assert result['snapshot']['tier']['tier2_status'] == 'completed'
    original = conn.execute('SELECT snapshot FROM account_analysis_history WHERE account_id=? AND cycle_id=? AND version=?',('a','legacy:1',base['version'])).fetchone()[0]
    assert json.loads(original) == base['snapshot']
    assert list(conn.execute('SELECT * FROM account_position_books')) == before
    with pytest.raises(ledger.LedgerError,match='版本冲突'):
        append(branch,request(branch,reason='Different request at old version'))
    assert conn.execute("SELECT count(*) FROM account_analysis_history WHERE account_id='a'").fetchone()[0] == 2


@pytest.mark.parametrize('change',[
    dict(kind='l3',id=2,status='watch',as_of='2026-11-11',evidence='Structural retired condition'),
    dict(kind='l3',id=3,status='watch',as_of='2026-11-11',evidence='Structural other holding'),
    dict(kind='alert',id=3,status='pending',evidence='Structural resolved alert'),
    dict(kind='alert',id=2,status='pending',evidence='Structural already pending'),
])
def test_invalid_second_change_rolls_back_entire_batch(branch,change):
    conn, principal, *_ = branch
    base = start_cycle(branch)
    with pytest.raises(ledger.LedgerError):
        append(branch,request(branch,[dict(kind='tier',tier='tier2',status='completed'),change]))
    assert cycle_store.current(conn, 'a', 'legacy:1') == base
    assert conn.execute("SELECT count(*) FROM account_analysis_history WHERE account_id='a'").fetchone()[0] == 1


def test_alert_resolution_is_terminal_and_preserves_prior_evidence(branch):
    conn, principal, *_ = branch
    start_cycle(branch)
    result = append(branch,request(branch,[dict(kind='alert',id=2,status='resolved',evidence='Structural resolution')]))
    row = result['snapshot']['alerts'][1]
    assert row['status'] == 'resolved' and row['resolution_evidence'] == 'Structural resolution'
    assert row['resolved_at'] and row['evidence'] is None
    with pytest.raises(ledger.LedgerError,match='预警当前状态'):
        append(branch,request(branch,[dict(kind='alert',id=2,status='resolved',evidence='Different resolution')],version=1))


@pytest.mark.parametrize('tier', [{'tier1_status':'exempted'}, {'exit_path':'B'}, {'exemption_framework':'E'}])
def test_invalid_stored_tier_status_cannot_be_changed_by_status_update(branch, tier):
    conn, principal, *_ = branch
    base = start_cycle(branch, tier=tier)
    with pytest.raises(ledger.LedgerError, match='Tier 当前状态'):
        append(branch, request(branch, [dict(kind='tier', tier='tier2', status='completed')]))
    assert cycle_store.current(conn, 'a', 'legacy:1') == base
    with pytest.raises(ValidationError):
        request(branch, [dict(kind='tier', tier='tier1', status='exempted')])


def test_evidence_failure_and_sql_failure_do_not_append_partial_revision(branch):
    conn, principal, directory, _ = branch
    base = start_cycle(branch)
    with pytest.raises(evidence.EvidenceError):
        append(branch,request(branch,evidence_hashes=['0'*64]))
    conn.execute("CREATE TRIGGER fail_analysis BEFORE INSERT ON account_analysis_history BEGIN SELECT RAISE(ABORT,'structural failure'); END")
    with pytest.raises(sqlite3.IntegrityError,match='structural failure'):
        append(branch,request(branch))
    assert cycle_store.current(conn, 'a', 'legacy:1') == base
    assert not conn.in_transaction


@pytest.mark.parametrize('column,value,match', [
    ('version', 3, '版本'), ('request_hash', 'bad', '哈希'), ('snapshot', '{', '快照'),
    ('company_key', '600002', '公司身份'),
])
def test_integrity_detects_corrupt_history(branch, column, value, match):
    conn = branch[0]
    ledger.bind_account(conn, 'a')
    start_cycle(branch)
    append(branch, request(branch))
    assert integrity._check_rows(conn)[0] == []
    conn.execute('DROP TRIGGER account_analysis_no_update')
    conn.execute(f'UPDATE account_analysis_history SET {column}=? WHERE version=1', (value,))
    assert any(match in item for item in integrity._check_rows(conn)[0])
