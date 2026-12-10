"""Structural state transitions only; these invented fixtures are not investment evidence."""
import json
import sqlite3

import pytest
from pydantic import ValidationError

from a_share_research import gate
from a_share_research.account import analysis, cycle_analysis, evidence, ledger
from a_share_research.policy.v0 import db as policy_db
from support.account_analysis import (append, historical_revision, legacy_holding, legacy_rows,
                                      request, seed_legacy_baseline, start_cycle)
from support.policy_replay import local_snapshot


def test_cycle_import_retains_missing_legacy_fields(branch):
    conn, principal, *_ = branch
    before = legacy_rows(conn)
    result = start_cycle(branch)
    assert result['source'] == 'journal_baseline' and result['version'] == 0
    assert result['parent_id'] is None and result['evidence_hashes'] == [branch[3]]
    l3 = result['snapshot']['holding_l3_conditions'][0]
    assert l3['evidence'] is None and l3['thesis_version_id'] is None
    assert l3['condition_scope'] == 'legacy_unclassified'
    assert legacy_rows(conn) == before


def test_append_is_atomic_idempotent_and_keeps_original_and_legacy(branch):
    conn, principal, *_ = branch
    base = start_cycle(branch)
    before = legacy_rows(conn)
    value = request(branch,[dict(kind='l3',id=1,status='watch',as_of='2026-11-11',
        evidence='Structural evidence',evidence_cadence='quarterly'),
        dict(kind='alert',id=1,status='pending',evidence='Structural pending explanation'),
        dict(kind='tier',tier='tier2',status='completed')])
    result = append(branch,value)
    assert result['version'] == 1 and result['parent_id'] == base['revision_id']
    assert result['source'] == 'assistant' and result['actor_key_id'] == principal.key_id
    assert result['evidence_hashes'] == [branch[3]]
    assert append(branch,value) == result
    assert cycle_analysis.current(conn, principal, 'a', 'legacy:1') == result
    assert result['snapshot']['holding_l3_conditions'][0]['status'] == 'watch'
    assert result['snapshot']['holding_alerts'][0]['status'] == 'pending'
    assert result['snapshot']['holding_tier_state'][0]['tier2_status'] == 'completed'
    original = conn.execute('SELECT snapshot FROM account_analysis_history WHERE id=?',(base['revision_id'],)).fetchone()[0]
    assert json.loads(original) == base['snapshot']
    assert legacy_rows(conn) == before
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
    assert cycle_analysis.current(conn, principal, 'a', 'legacy:1') == base
    assert conn.execute("SELECT count(*) FROM account_analysis_history WHERE account_id='a'").fetchone()[0] == 1


def test_alert_resolution_is_terminal_and_preserves_prior_evidence(branch):
    conn, principal, *_ = branch
    start_cycle(branch)
    result = append(branch,request(branch,[dict(kind='alert',id=2,status='resolved',evidence='Structural resolution')]))
    row = result['snapshot']['holding_alerts'][1]
    assert row['status'] == 'resolved' and row['resolution_evidence'] == 'Structural resolution'
    assert row['resolved_at'] and row['evidence'] is None
    with pytest.raises(ledger.LedgerError,match='预警当前状态'):
        append(branch,request(branch,[dict(kind='alert',id=2,status='resolved',evidence='Different resolution')],version=1))


@pytest.mark.parametrize(
    'sql',
    [
        "UPDATE holding_tier_state SET tier1_status='exempted' WHERE holding_id=1",
        "UPDATE holding_tier_state SET exit_path='B' WHERE holding_id=1",
        "UPDATE holding_tier_state SET exemption_framework='E' WHERE holding_id=1",
    ],
)
def test_invalid_stored_tier_status_cannot_be_changed_by_status_update(branch, sql):
    conn, principal, *_ = branch
    conn.execute(sql)
    base = start_cycle(branch)
    with pytest.raises(ledger.LedgerError, match='Tier 当前状态无效'):
        append(branch, request(branch, [dict(kind='tier', tier='tier2', status='completed')]))
    assert cycle_analysis.current(conn, principal, 'a', 'legacy:1') == base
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
    assert cycle_analysis.current(conn, principal, 'a', 'legacy:1') == base
    assert not conn.in_transaction


@pytest.mark.parametrize('column,value,match', [
    ('parent_id', None, '前序关系'),
    ('request_hash', 'bad', '哈希'),
    ('evidence_hashes', '[]', '证据'),
    ('source', 'unknown', '未知来源'),
])
def test_integrity_detects_corrupt_history(branch, column, value, match):
    conn, principal, *_ = branch
    start_cycle(branch)
    result = append(branch, request(branch))
    assert analysis.inspect(conn) == []
    conn.execute('DROP TRIGGER account_analysis_no_update')
    conn.execute(f'UPDATE account_analysis_history SET {column}=? WHERE id=?', (value, result['revision_id']))
    assert any(match in item for item in analysis.inspect(conn))


def _historical_rebase(branch):
    conn, principal, _, sha = branch
    bases = [seed_legacy_baseline(conn, principal, hid) for hid in (1, 2)]
    choices = [dict(holding_id=base['holding_id'], expected_version=0,
                    legacy_hash=gate.digest(base['snapshot']), select='legacy') for base in bases]
    rebase = dict(choices=choices, evidence_hashes=[sha], reason='Structural mirror reconciliation')
    revisions = []
    for base in bases:
        holding = legacy_holding(conn, base['holding_id'])
        envelope = dict(rebase=rebase, rebase_hash=gate.digest(rebase), legacy_snapshot=base['snapshot'])
        revisions.append(analysis.insert_revision(conn, holding, 1, base['revision_id'], 'legacy_rebase',
                         principal, envelope, [sha], base['snapshot'], account_id='', cycle_id=''))
    return revisions


def _seed_all_legacy(branch):
    conn, principal, *_ = branch
    for (identity,) in conn.execute('SELECT id FROM holdings').fetchall():
        seed_legacy_baseline(conn, principal, identity)


def _projected_session(tmp_path):
    return policy_db.read_only_db_session(tmp_path / 'app.db', analysis=True)


def _projected_rows(conn, prefix=''):
    return {table: [tuple(r) for r in conn.execute(f'SELECT * FROM {prefix}{table} ORDER BY 1')]
            for table in analysis.TABLES}


def test_integrity_detects_tampered_rebase_even_if_envelope_hash_is_recomputed(branch):
    conn, *_ = branch
    first, _ = _historical_rebase(branch)
    assert analysis.inspect(conn) == []
    assert analysis.baseline(conn, 1) == first['snapshot']
    row = conn.execute('SELECT request FROM account_analysis_history WHERE id=?', (first['revision_id'],)).fetchone()
    envelope = json.loads(row[0])
    envelope['legacy_snapshot']['holding_l3_conditions'][0]['evidence'] = 'Structural corruption'
    conn.execute('DROP TRIGGER account_analysis_no_update')
    conn.execute('UPDATE account_analysis_history SET request=?,request_hash=? WHERE id=?',
                 (gate.canonical(envelope), gate.digest(envelope), first['revision_id']))
    assert any('基线协调' in problem for problem in analysis.inspect(conn))
    with pytest.raises(ledger.LedgerError, match='基线记录损坏'):
        analysis.baseline(conn, 1)


def test_incomplete_multi_holding_receipt_is_detected(branch):
    conn, *_ = branch
    _, second = _historical_rebase(branch)
    conn.execute('DROP TRIGGER account_analysis_no_delete')
    conn.execute('DELETE FROM account_analysis_history WHERE id=?', (second['revision_id'],))
    assert any('缺少持仓周期回执' in item for item in analysis.inspect(conn))


def test_legacy_rebase_without_optional_hashes_passes_baseline_and_inspect(branch):
    conn, principal, _, sha = branch
    base = seed_legacy_baseline(conn, principal, 1)
    rebase = dict(choices=[dict(holding_id=1, expected_version=0, select='legacy')],
                  evidence_hashes=[sha], reason='Reconcile without optional hashes')
    envelope = dict(rebase=rebase, legacy_snapshot=base['snapshot'])
    holding = legacy_holding(conn, 1)
    rev = analysis.insert_revision(conn, holding, 1, base['revision_id'], 'legacy_rebase',
                                   principal, envelope, [sha], base['snapshot'], account_id='', cycle_id='')
    assert analysis.baseline(conn, 1) == base['snapshot']
    assert analysis.inspect(conn) == []

    bad_envelope = envelope | {'rebase_hash': '0' * 64}
    conn.execute('DROP TRIGGER account_analysis_no_update')
    conn.execute('UPDATE account_analysis_history SET request=?,request_hash=? WHERE id=?',
                 (gate.canonical(bad_envelope), gate.digest(bad_envelope), rev['revision_id']))
    assert any('基线协调' in item for item in analysis.inspect(conn))


def test_baseline_projection_preserves_columns_rows_indexes_and_monitor_input(branch, tmp_path):
    conn, *_ = branch
    _seed_all_legacy(branch)
    normal = local_snapshot(tmp_path / 'app.db')
    with _projected_session(tmp_path) as projected:
        assert _projected_rows(projected) == _projected_rows(conn)
        for table in analysis.TABLES:
            assert [tuple(r) for r in projected.execute(f'PRAGMA table_xinfo({table})')] == [
                tuple(r) for r in conn.execute(f'PRAGMA table_xinfo({table})')]
        indexes = list(projected.execute('PRAGMA index_list(holding_thesis_versions)'))
        assert any(r[1] == 'idx_thesis_one_active_per_holding' and r[2] and r[4] for r in indexes)
        assert projected.in_transaction
    assert local_snapshot(tmp_path / 'app.db', analysis=True) == normal


def test_latest_shadow_visible_with_legacy_unchanged_and_all_connections_readonly(branch, tmp_path):
    conn, principal, directory, *_ = branch
    _seed_all_legacy(branch)
    before = _projected_rows(conn)
    historical_revision(branch, 1, request(branch))
    with _projected_session(tmp_path) as projected:
        assert projected.execute('SELECT status FROM holding_l3_conditions WHERE id=1').fetchone()[0] == 'watch'
        assert projected.execute('SELECT status FROM main.holding_l3_conditions WHERE id=1').fetchone()[0] == 'pending'
        for statement in ('DELETE FROM holdings', 'DELETE FROM main.holding_l3_conditions',
                          'DELETE FROM temp.holding_l3_conditions', 'CREATE TEMP TABLE bypass(id)'):
            with pytest.raises(sqlite3.OperationalError):
                projected.execute(statement)
    assert _projected_rows(conn) == before
    with policy_db.read_only_db_session(tmp_path / 'app.db') as normal:
        assert normal.execute('SELECT status FROM holding_l3_conditions WHERE id=1').fetchone()[0] == 'pending'
        assert normal.execute('SELECT count(*) FROM sqlite_temp_master').fetchone()[0] == 0


@pytest.mark.parametrize('change,match', [
    ('missing', '缺少'), ('drift', '基线已变化'), ('company', '公司身份'), ('malformed', '不完整'),
])
def test_invalid_shadow_refuses_to_return_connection(branch, tmp_path, change, match):
    conn, principal, *_ = branch
    if change == 'missing':
        seed_legacy_baseline(conn, principal, 1)
    else:
        _seed_all_legacy(branch)
        if change == 'drift':
            conn.execute("UPDATE holding_l3_conditions SET evidence='Changed structural mirror' WHERE id=1")
        elif change == 'company':
            conn.execute("UPDATE holdings SET code='600003' WHERE id=1")
        else:
            rev = historical_revision(branch, 1, request(branch))
            conn.execute('DROP TRIGGER account_analysis_no_update')
            conn.execute("UPDATE account_analysis_history SET snapshot='{}' WHERE id=?", (rev['revision_id'],))
    with pytest.raises(sqlite3.OperationalError, match=match):
        with _projected_session(tmp_path):
            pytest.fail('invalid projection must not yield a connection')


def test_closed_holdings_keep_legacy_even_if_shadow_history_exists(branch, tmp_path):
    conn, principal, directory, *_ = branch
    _seed_all_legacy(branch)
    historical_revision(branch, 1, request(branch))
    conn.execute("UPDATE holdings SET exit_date='2026-11-11' WHERE id=1")
    with _projected_session(tmp_path) as projected:
        assert _projected_rows(projected) == _projected_rows(conn)
