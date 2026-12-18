"""Versioned cycle analysis, baseline freezing, and structural transitions."""
from copy import deepcopy
from datetime import datetime
from decimal import Decimal
import json
import sqlite3

import pytest
from pydantic import ValidationError

from a_share_research import api_keys, db, integrity
from a_share_research.account import cycle_store, evidence, ledger, position_store
from a_share_research.policy import registry, service
from support.account_analysis import append, condition, open_alert, request, rewrite, start_cycle
from support.policy import scoped_parameters, seed_baseline
from support.positions import batch, event, seed, submit


@pytest.fixture
def policy_book(tmp_path):
    from support.positions import policy_account_book

    yield from policy_account_book(tmp_path)


@pytest.fixture
def branch(tmp_path):
    conn = db.migrate_database(tmp_path / 'app.db')
    principal = api_keys.authenticate(conn, api_keys.create(conn, 'structural'))
    directory = tmp_path / 'account-evidence'
    sha = evidence.store(directory, b'Structural analysis evidence')
    seeds = [seed(), seed(code='600002', cycle_id='legacy:2')]
    ledger.initialize(conn, principal, 'a', dict(positions={s.code: s.shares for s in seeds}, cash='10000'),
                      datetime.fromisoformat('2026-11-01T00:00:00+08:00'), directory, sha, tolerance=Decimal(0))
    position_store.initialize(conn, principal, 'a', seeds, directory, [sha])
    yield conn, principal, directory, sha
    conn.close()


# --- Policy baseline & cycle lifecycle ---


@pytest.mark.parametrize(('parameters', 'ratio'), [({}, '0.5'), ({'main_entry_ratio': 0.35}, '0.35')])
def test_owner_policy_baseline_freezes_identity_and_stops(policy_book, parameters, ratio):
    conn, principal, _, sha = policy_book
    ledger.bind_account(conn, 'a')
    manifest = registry.register(conn, scoped_parameters(**parameters))
    registry.activate(conn, manifest['identity'], expected_id=0, request_id='first', reason='test')
    inputs = dict(expected_account_version=0, evidence_hashes=[sha], framework='C', framework_confident=True)
    first = service.initialize_cycle_baseline(conn, principal, ' a ', 'legacy:1', inputs)
    assert first['version'] == 0 and first['evidence_hashes'] == [sha]
    baseline = first['snapshot']['policy_baseline']
    assert baseline['policy_identity'] == manifest['identity']
    assert baseline['main_entry_ratio'] == ratio
    assert baseline['framework'] == 'C资源' and baseline['stop_loss_pct'] == ['0.82', '0.75']
    assert service.initialize_cycle_baseline(conn, principal, 'a', 'legacy:1', inputs) == first
    with pytest.raises(ledger.LedgerError, match='不能覆盖'):
        service.initialize_cycle_baseline(conn, principal, 'a', 'legacy:1', inputs | {'framework': 'B'})
    api_keys.revoke(conn, principal.key_id)
    with pytest.raises(registry.PolicyError) as denied:
        service.initialize_cycle_baseline(conn, principal, 'a', 'legacy:1', inputs)
    assert denied.value.status == 403


def test_new_cycle_appends_without_a_policy_baseline(policy_book):
    conn, _, _, _ = policy_book
    change = request(policy_book, [rewrite(retire_l3_ids=[]), open_alert()])
    first = append(policy_book, change)
    assert first['version'] == 1 and first['snapshot']['policy_baseline'] is None
    assert append(policy_book, change) == first
    rows = cycle_store.history(conn, 'a', 'legacy:1')['revisions']
    assert [r['version'] for r in rows] == [0, 1]
    assert not rows[0]['snapshot']['theses'] and rows[1]['snapshot']['active_thesis_version'] == 1
    assert cycle_store.current(conn, 'another', 'legacy:1') is None
    assert cycle_store.history(conn, 'a', 'legacy:1', after_version=0, limit=1)['revisions'] == [first]
    for limit in (-1, 0, 1001, True):
        with pytest.raises(ledger.LedgerError) as exc:
            cycle_store.history(conn, 'a', 'legacy:1', limit=limit)
        assert exc.value.status == 422


def test_closed_cycle_keeps_its_history_and_refuses_new_writes(policy_book):
    first = seed_baseline(policy_book)
    assert submit(policy_book, batch(policy_book, [event('sell')], shares=0, cash='11200'))['status'] == 'posted'
    with pytest.raises(ledger.LedgerError):
        append(policy_book, request(policy_book, [open_alert()]))
    assert cycle_store.current(policy_book[0], 'a', 'legacy:1') == first


@pytest.mark.parametrize('cycle,version', [('missing', 0), ('legacy:1', 1)])
def test_baseline_rejects_absent_cycle_or_stale_account_version(policy_book, cycle, version):
    conn, principal, _, sha = policy_book
    first = seed_baseline(policy_book)
    with pytest.raises(ledger.LedgerError):
        cycle_store.initialize_baseline(conn, 'a', cycle, first['snapshot']['policy_baseline'], [sha],
                                        expected_account_version=version, actor_key_id=principal.key_id)
    assert cycle_store.current_all(conn, 'a') == {'legacy:1': first}


# --- Structural state transitions ---


def test_cycle_import_retains_missing_legacy_fields(branch):
    conn, *_ = branch
    before = list(conn.execute('SELECT * FROM account_books'))
    result = start_cycle(branch)
    assert result['source'] == 'cycle_open' and result['version'] == 0
    assert result['evidence_hashes'] == [branch[3]]
    l3 = result['snapshot']['l3_conditions'][0]
    assert l3['evidence'] is None and l3['thesis_version_id'] is None
    assert l3['condition_scope'] == 'legacy_unclassified'
    assert list(conn.execute('SELECT * FROM account_books')) == before


def test_append_is_atomic_idempotent_and_keeps_original_and_legacy(branch):
    conn, principal, *_ = branch
    base = start_cycle(branch)
    before = list(conn.execute('SELECT * FROM account_books'))
    value = request(branch, [dict(kind='l3', id=1, status='watch', as_of='2026-11-11',
                                  evidence='Structural evidence', evidence_cadence='quarterly'),
                             dict(kind='alert', id=1, status='pending', evidence='Structural pending explanation'),
                             dict(kind='tier', tier='tier2', status='completed')])
    result = append(branch, value)
    assert result['version'] == 1 and base['version'] == 0
    assert result['source'] == 'assistant' and result['actor_key_id'] == principal.key_id
    assert result['evidence_hashes'] == [branch[3]]
    assert append(branch, value) == result
    assert cycle_store.current(conn, 'a', 'legacy:1') == result
    assert result['snapshot']['l3_conditions'][0]['status'] == 'watch'
    assert result['snapshot']['alerts'][0]['status'] == 'pending'
    assert result['snapshot']['tier']['tier2_status'] == 'completed'
    original = conn.execute('SELECT snapshot FROM account_analysis_history WHERE account_id=? AND cycle_id=? AND version=?',
                            ('a', 'legacy:1', base['version'])).fetchone()[0]
    assert json.loads(original) == base['snapshot']
    assert list(conn.execute('SELECT * FROM account_books')) == before
    with pytest.raises(ledger.LedgerError, match='版本冲突'):
        append(branch, request(branch, reason='Different request at old version'))
    assert conn.execute("SELECT count(*) FROM account_analysis_history WHERE account_id='a'").fetchone()[0] == 2


@pytest.mark.parametrize('change', [
    dict(kind='l3', id=2, status='watch', as_of='2026-11-11', evidence='Structural retired condition'),
    dict(kind='l3', id=3, status='watch', as_of='2026-11-11', evidence='Structural other holding'),
    dict(kind='alert', id=3, status='pending', evidence='Structural resolved alert'),
    dict(kind='alert', id=2, status='pending', evidence='Structural already pending'),
])
def test_invalid_second_change_rolls_back_entire_batch(branch, change):
    conn, *_ = branch
    base = start_cycle(branch)
    with pytest.raises(ledger.LedgerError):
        append(branch, request(branch, [dict(kind='tier', tier='tier2', status='completed'), change]))
    assert cycle_store.current(conn, 'a', 'legacy:1') == base
    assert conn.execute("SELECT count(*) FROM account_analysis_history WHERE account_id='a'").fetchone()[0] == 1


def test_alert_resolution_is_terminal_and_preserves_prior_evidence(branch):
    start_cycle(branch)
    result = append(branch, request(branch, [dict(kind='alert', id=2, status='resolved', evidence='Structural resolution')]))
    row = result['snapshot']['alerts'][1]
    assert row['status'] == 'resolved' and row['resolution_evidence'] == 'Structural resolution'
    assert row['resolved_at'] and row['evidence'] is None
    with pytest.raises(ledger.LedgerError, match='预警当前状态'):
        append(branch, request(branch, [dict(kind='alert', id=2, status='resolved', evidence='Different resolution')], version=1))


@pytest.mark.parametrize('tier', [{'tier1_status': 'exempted'}, {'exit_path': 'B'}, {'exemption_framework': 'E'}])
def test_invalid_stored_tier_status_cannot_be_changed_by_status_update(branch, tier):
    conn, *_ = branch
    base = start_cycle(branch, tier=tier)
    with pytest.raises(ledger.LedgerError, match='Tier 当前状态'):
        append(branch, request(branch, [dict(kind='tier', tier='tier2', status='completed')]))
    assert cycle_store.current(conn, 'a', 'legacy:1') == base
    with pytest.raises(ValidationError):
        request(branch, [dict(kind='tier', tier='tier1', status='exempted')])


def test_evidence_failure_and_sql_failure_do_not_append_partial_revision(branch):
    conn, *_ = branch
    base = start_cycle(branch)
    with pytest.raises(evidence.EvidenceError):
        append(branch, request(branch, evidence_hashes=['0' * 64]))
    conn.execute("CREATE TRIGGER fail_analysis BEFORE INSERT ON account_analysis_history BEGIN SELECT RAISE(ABORT,'structural failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match='structural failure'):
        append(branch, request(branch))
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


# --- Thesis rewrites & alert lifecycle transitions ---


def test_rewrite_preserves_prior_revisions_and_atomically_links_new_conditions(branch):
    conn, *_ = branch
    baseline = start_cycle(branch)
    value = request(branch, [rewrite()])
    result = append(branch, value)
    assert append(branch, value) == result
    assert result['version'] == 1 and baseline['version'] == 0
    snapshot = result['snapshot']
    theses = snapshot['theses']
    assert len(theses) == 2
    assert theses[0]['status'] == 'superseded' and theses[0]['l1'] == 'Structural L1'
    assert theses[1]['status'] == 'active' and theses[1]['version'] == 2
    assert theses[1]['rewrite_reason'] == 'Structural rewrite'
    old, retired, *new = snapshot['l3_conditions']
    assert old['id'] == 1 and old['is_active'] == 0 and old['retired_reason'] == 'Structural rewrite'
    assert old['retired_at'] and old['condition_text'] == 'Structural condition'
    assert retired == baseline['snapshot']['l3_conditions'][1]
    assert len(new) == 2 and len({r['id'] for r in new}) == 2
    for row in new:
        assert row['is_active'] == 1 and row['status'] == 'pending'
        assert row['thesis_version_id'] == theses[1]['id']
        assert row['evidence'] is None and row['as_of'] is None and row['origin_type'] == 'new_monitoring'
    assert cycle_store.history(conn, 'a', 'legacy:1')['revisions'][0] == baseline
    with pytest.raises(ledger.LedgerError, match='版本冲突'):
        append(branch, request(branch, [rewrite(l1='Different structural L1')]))


@pytest.mark.parametrize('ids', [[], [2], [3], [1, 2], [1, 3], [999]])
def test_incomplete_cross_holding_or_retired_replacement_rejected_atomically(branch, ids):
    conn, *_ = branch
    baseline = start_cycle(branch)
    value = request(branch, [open_alert(), rewrite(retire_l3_ids=ids)])
    with pytest.raises(ledger.LedgerError, match='全部活动'):
        append(branch, value)
    assert cycle_store.current(conn, 'a', 'legacy:1') == baseline
    assert len(cycle_store.history(conn, 'a', 'legacy:1')['revisions']) == 1


def test_duplicate_retirement_and_mixed_l3_updates_are_rejected(branch):
    with pytest.raises(ValidationError, match='不能重复'):
        request(branch, [rewrite(retire_l3_ids=[1, 1])])
    with pytest.raises(ValidationError, match='分批'):
        request(branch, [rewrite(), dict(kind='l3', id=1, status='watch', as_of='2026-11-11', evidence='Structural')])


@pytest.mark.parametrize('action', ['reduce', 'exit'])
def test_non_core_conditions_cannot_request_trades(branch, action):
    with pytest.raises(ValidationError, match='non_core'):
        request(branch, [rewrite(new_l3=[condition(scope='non_core', action=action)])])


def test_global_ids_stay_distinct_across_holdings_and_rewrite_generations(branch):
    start_cycle(branch)
    start_cycle(branch, 2)
    first = append(branch, request(branch, [rewrite()]))
    second = append(branch, request(branch, [rewrite(retire_l3_ids=[3]), open_alert()]), holding_id=2)
    first_ids = {r['id'] for r in first['snapshot']['l3_conditions']}
    second_ids = {r['id'] for r in second['snapshot']['l3_conditions']}
    assert first_ids.isdisjoint(second_ids)
    first_thesis_ids = {r['id'] for r in first['snapshot']['theses']}
    second_thesis_ids = {r['id'] for r in second['snapshot']['theses']}
    assert first_thesis_ids.isdisjoint(second_thesis_ids)
    active_ids = [r['id'] for r in first['snapshot']['l3_conditions'] if r['is_active']]
    third = append(branch, request(branch, [rewrite(retire_l3_ids=active_ids), open_alert()], version=1))
    newest_ids = {r['id'] for r in third['snapshot']['l3_conditions'] if r['is_active']}
    assert newest_ids.isdisjoint(first_ids | second_ids)
    a = third['snapshot']['alerts'][-1]
    b = second['snapshot']['alerts'][-1]
    assert a['id'] != b['id'] and a['code'] == '600001' and b['code'] == '600002'


@pytest.mark.parametrize('reason_code,expected_id,expected_status', [('structural-1', 1, 'active'), ('structural-2', 2, 'pending')])
def test_open_reuses_unresolved_reason_and_keeps_pending_status(branch, reason_code, expected_id, expected_status):
    base = start_cycle(branch)
    result = append(branch, request(branch, [open_alert(reason_code)]))
    alerts = result['snapshot']['alerts']
    assert len(alerts) == len(base['snapshot']['alerts'])
    updated = next(r for r in alerts if r['id'] == expected_id)
    assert updated['status'] == expected_status and updated['level'] == 'red'
    assert updated['reason'] == 'Structural alert reason' and updated['review_due'] == '2026-11-12'
    assert updated['opened_at'].startswith('2026-11-01')


def test_liquidity_defer_preserves_original_deadline(branch):
    start_cycle(branch, alerts=[dict(id=1, code='600001', level='yellow', category='unverified',
                                      reason_code='price_stop2_liquidity_defer', review_due='2026-11-11T16:00:00+08:00', reason='defer',
                                      opened_at='2026-11-11', updated_at='2026-11-11')])
    result = append(branch, request(branch, [open_alert('price_stop2_liquidity_defer', review_due='2026-12-01')]))
    row = result['snapshot']['alerts'][0]
    assert row['review_due'] == '2026-11-11T16:00:00+08:00'
    assert row['reason'] == 'Structural alert reason'


def test_open_after_resolution_creates_new_entity_and_retries_are_idempotent(branch):
    base = start_cycle(branch)
    old = deepcopy(base['snapshot']['alerts'][2])
    value = request(branch, [open_alert('structural-3')])
    result = append(branch, value)
    assert append(branch, value) == result
    alerts = result['snapshot']['alerts']
    assert alerts[2] == old
    assert alerts[-1]['id'] != old['id'] and alerts[-1]['status'] == 'active'
    assert alerts[-1]['reason_code'] == old['reason_code'] and len(alerts) == 4


@pytest.mark.parametrize('due', ['2026-02-30', '2026-11-11T16:00:00'])
def test_invalid_dates_or_timezone_free_times_rejected(branch, due):
    with pytest.raises(ValidationError):
        request(branch, [open_alert(review_due=due)])


@pytest.mark.parametrize('due', [None, '2026-11-12', '2026-11-12T16:00:00+08:00'])
def test_valid_deadline_formats_survive_append(branch, due):
    start_cycle(branch)
    result = append(branch, request(branch, [open_alert(review_due=due)]))
    assert result['snapshot']['alerts'][-1]['review_due'] == due
