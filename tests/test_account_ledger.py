"""Account ledger, evidence, reconciliation, valuation-time, audit, coverage, and current-account tests."""
from datetime import date, datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest
from pydantic import ValidationError

from a_share_research import api_keys, db, gate
from a_share_research.account import audit, evidence, ledger, position_store
from a_share_research.account.reconciliation import Event, Opening, Snapshot, identity, project, reconcile
from a_share_research.policy import account_view, registry
from a_share_research.tools.registry import Context, ToolError, invoke
from support import positions as pos_support
from support.accounts import batch, buy, submit
from support.continuation import insert_captured_report
from support.delivery import SUCCESS, saved
from support.policy import bind_empty_ledger


# --- Ledger journal, scope, evidence priority & audit ---


def test_masked_broker_scope_round_trips_through_opening_and_binding(book):
    conn, principal, directory, sha = book
    scope = '78***123'
    state = ledger.initialize(conn, principal, 'broker', Opening(positions={}, cash='0'),
                              datetime.fromisoformat('2026-10-01T00:00:00+08:00'), directory, sha,
                              tolerance=Decimal(0), account_scope=scope)
    assert state['account_scope'] == scope
    assert ledger.bind_account(conn, 'broker', scope) == {'account_id': 'broker', 'account_scope': scope}
    assert ledger.bound_account(conn)['account_scope'] == scope


@pytest.mark.parametrize('scope', ['', ' real ', '\t31***349', 123])
def test_invalid_scope_rejected_at_opening_and_binding(book, scope):
    conn, principal, directory, sha = book
    with pytest.raises(ledger.LedgerError) as opening:
        ledger.initialize(conn, principal, 'broker', Opening(positions={}, cash='0'),
                          datetime.fromisoformat('2026-10-01T00:00:00+08:00'), directory, sha,
                          tolerance=Decimal(0), account_scope=scope)
    assert opening.value.status == 422
    with pytest.raises(ledger.LedgerError) as binding:
        ledger.bind_account(conn, 'a', scope)
    assert binding.value.status == 422
    assert not conn.execute("SELECT 1 FROM account_books WHERE account_id='broker' OR is_bound=1").fetchone()


def test_posted_retries_and_cross_batch_duplicates_are_not_new_events(book):
    value = batch(book)
    result = submit(book, value)
    assert result['status'] == 'posted' and result['added'] == 1 and result['version'] == 1
    assert submit(book, value) == result
    assert ledger.receipt(book[0], book[1], 'a', result['receipt_id']) == result
    repeated = submit(book, batch(book, version=1))
    assert repeated['duplicates'] == 1 and repeated['added'] == 0 and repeated['version'] == 1
    assert book[0].execute('SELECT count(*) FROM account_journal').fetchone()[0] == 1


def test_same_broker_change_needs_void_and_preserves_original(book):
    submit(book, batch(book))
    changed = buy(price='1401')
    result = submit(book, batch(book, version=1, events=[changed], cash='59900'))
    assert result['status'] == 'conflict'
    page = ledger.events(book[0], book[1], 'a')
    assert len(page['events']) == 1 and page['events'][0]['active']
    original = book[0].execute('SELECT id,event FROM account_journal').fetchone()
    assert page['events'][0]['id'] == original['id']
    corrected = submit(book, batch(book, version=1, events=[changed], cash='59900', voids=[original['id']]))
    assert corrected['status'] == 'posted' and corrected['voided'] == 1 and corrected['added'] == 1
    assert book[0].execute('SELECT event FROM account_journal WHERE id=?', (original['id'],)).fetchone()[0] == original['event']
    assert book[0].execute('SELECT count(*) FROM account_journal').fetchone()[0] == 2
    history = ledger.events(book[0], book[1], 'a')['events']
    assert [r['active'] for r in history] == [False, True]
    assert len(ledger.events(book[0], book[1], 'a', after_id=original['id'])['events']) == 1


def test_cashflow_partial_sell_and_corporate_action(book):
    events = [buy(), buy(kind='dividend', shares=0, price=0, cash='2500', broker_id='div', occurred_at='2026-10-09T09:00:00'),
              buy(kind='adjustment', shares=100, price=0, broker_id='split', occurred_at='2026-10-10T09:00:00'),
              buy(kind='sell', shares=50, price='700', fees='5', tax='17.5', broker_id='sell', occurred_at='2026-10-11T09:00:00'),
              Event(kind='withdrawal', cash='1000', occurred_at='2026-10-12T09:00:00')]
    result = submit(book, batch(book, events=events, positions={'600519': 150}, cash='96427.5'))
    assert result['status'] == 'posted' and result['added'] == 5


@pytest.mark.parametrize('field', ['shares', 'cash', 'assets'])
def test_reconciliation_conflict_changes_no_projection_or_events(book, field):
    value = batch(book)
    if field == 'shares':
        value.snapshot.positions['600519'] = 101
    if field == 'cash':
        value.snapshot.cash += 1
    if field == 'assets':
        value.snapshot.total_assets += 1
    before = ledger.state(book[0], book[1], 'a')
    assert submit(book, value)['status'] == 'conflict'
    assert ledger.state(book[0], book[1], 'a') == before
    assert book[0].execute('SELECT count(*) FROM account_journal').fetchone()[0] == 0


def test_atomic_insert_failure_rolls_back_receipt_and_projection(book):
    conn = book[0]
    conn.execute("CREATE TRIGGER reject_journal BEFORE INSERT ON account_journal BEGIN SELECT RAISE(ABORT,'write interrupted'); END")
    result = submit(book, batch(book))
    assert result['status'] == 'service_failure'
    assert ledger.receipt(conn, book[1], 'a', result['receipt_id']) == result
    assert conn.execute("SELECT count(*) FROM account_batches WHERE status='posted'").fetchone()[0] == 0
    assert conn.execute('SELECT count(*) FROM account_journal').fetchone()[0] == 0
    assert ledger.state(conn, book[1], 'a')['version'] == 0


def test_missing_evidence_can_be_supplied_and_same_payload_retried(book):
    value = batch(book)
    path = book[2] / book[3]
    content = path.read_bytes()
    path.unlink()
    assert submit(book, value)['status'] == 'missing_material'
    evidence.store(book[2], content)
    assert submit(book, value)['status'] == 'posted'


def test_missing_evidence_preserves_submit_receipt_priority(book):
    conn, principal, directory, sha = book
    value = batch(book)
    posted = submit(book, value)
    assert posted['status'] == 'posted'
    (directory / sha).unlink()

    revoked = api_keys.authenticate(conn, api_keys.create(conn, 'revoked'))
    assert api_keys.revoke(conn, revoked.key_id)
    opened_at = datetime.fromisoformat('2026-10-01T00:00:00+08:00')
    for call in (
        lambda: ledger.submit(conn, revoked, 'a', value, directory),
        lambda: ledger.submit(conn, revoked, 'unopened', value, directory),
        lambda: ledger.initialize(conn, revoked, 'unopened', Opening(positions={}, cash='200000'),
                                  opened_at, directory, sha, tolerance=Decimal('0')),
        lambda: ledger.observe(conn, revoked, 'a', ledger.Observation(observed_at=opened_at, cash='200000'),
                               directory, sha),
        lambda: position_store.initialize(conn, revoked, 'a', [], directory, [sha]),
    ):
        with pytest.raises(ledger.LedgerError) as denied:
            call()
        assert denied.value.status == 403
    with pytest.raises(ledger.LedgerError) as unopened:
        ledger.submit(conn, principal, 'unopened', value, directory)
    assert unopened.value.status == 404
    assert submit(book, value) == posted
    assert conn.execute('SELECT count(*) FROM account_batches').fetchone()[0] == 1

    rejected = submit(book, batch(book, version=0, events=[]))
    assert rejected['status'] == 'missing_material'
    assert rejected['problems'][0]['actual'] == sha
    assert ledger.receipt(conn, principal, 'a', rejected['receipt_id']) == rejected
    assert ledger.state(conn, principal, 'a')['version'] == posted['version']


def test_stale_version_rejected(book):
    other = db.migrate_database(Path(book[0].execute('PRAGMA database_list').fetchone()[2]))
    stale_version = ledger.state(other, book[1], 'a')['version']
    submit(book, batch(book))
    stale = batch(book, version=stale_version, events=[])
    try:
        assert ledger.submit(other, book[1], 'a', stale, book[2])['status'] == 'conflict'
    finally:
        other.close()


def test_explicit_basis_rejects_other_company_future_and_failed_reports(book):
    conn = book[0]
    for code, passed, created in [('000858', 1, '2026-10-01'), ('600519', 1, '2026-10-09'), ('600519', 0, '2026-10-01')]:
        run = db.create_run(conn, code, status='done')
        insert_captured_report(conn, run, code, 'test structure', '2025-12-31', passed, None, {})
        rid = conn.execute('SELECT id FROM reports WHERE run_id=?', (run,)).fetchone()[0]
        conn.execute('UPDATE reports SET created_at=? WHERE id=?', (created, rid))
        assert submit(book, batch(book, events=[buy(report_id=rid)]))['status'] == 'conflict'
    assert conn.execute('SELECT count(*) FROM account_journal').fetchone()[0] == 0


def test_append_guards_and_observation_never_infer_trades(book):
    submit(book, batch(book))
    for sql in ('DELETE FROM account_journal', 'UPDATE account_batches SET receipt=receipt',
                'UPDATE account_books SET opening=opening'):
        with pytest.raises(sqlite3.IntegrityError):
            book[0].execute(sql)
    observed = ledger.observe(book[0], book[1], 'a', ledger.Observation(observed_at='2026-10-08T16:00:00', total_assets='300000'), book[2], book[3])
    assert observed['trades_recorded'] is False
    assert ledger.state(book[0], book[1], 'a')['version'] == 1


def test_valid_explicit_basis_is_kept_on_event(book):
    conn = book[0]
    run = db.create_run(conn, '600519', status='done')
    insert_captured_report(conn, run, '600519', 'structural', '2025-12-31', True, None, {})
    rid = conn.execute('SELECT id FROM reports WHERE run_id=?', (run,)).fetchone()[0]
    conn.execute("UPDATE reports SET created_at='2026-10-01T09:00:00+08:00' WHERE id=?", (rid,))
    assert submit(book, batch(book, events=[buy(report_id=rid)]))['status'] == 'posted'
    assert json.loads(conn.execute('SELECT event FROM account_journal').fetchone()[0])['report_id'] == rid


@pytest.mark.parametrize('limit', [-1, 0, 1001, True])
def test_events_rejects_invalid_page_limit(book, limit):
    with pytest.raises(ledger.LedgerError) as exc:
        ledger.events(book[0], book[1], 'a', limit=limit)
    assert exc.value.status == 422


# --- Account research coverage ---


def test_research_coverage_uses_only_effective_bound_trades_at_their_execution_time(book, monkeypatch):
    conn, principal, directory, sha = book
    ctx = Context(conn, directory.parent / 'app.db', principal)
    with pytest.raises(ToolError, match='绑定') as error:
        invoke(ctx, 'account_research_coverage', {})
    assert error.value.status == 409

    ledger.bind_account(conn, 'a')
    assert invoke(ctx, 'account_research_coverage', {})['rows'] == []
    with monkeypatch.context() as published:
        published.setattr(db, 'now', lambda: SUCCESS['created_at'])
        _, report_id = saved(conn)
        saved(conn, passed=False)
    ledger.initialize(conn, principal, 'b', Opening(positions={}, cash='200000'),
                      datetime.fromisoformat('2026-10-01T00:00:00+08:00'), directory, sha, tolerance=Decimal('0'))
    assert ledger.submit(conn, principal, 'b', batch(book), directory)['status'] == 'posted'

    # The captured report was published between these two trades on the same day.
    early = buy(occurred_at='2026-10-27T10:00:00+08:00')
    late = buy(kind='sell', broker_id='sale', occurred_at='2026-10-27T14:00:00+08:00', report_id=report_id)
    assert submit(book, batch(book, events=[early, late], cash='200000', positions={}))['status'] == 'posted'
    morning, afternoon = invoke(ctx, 'account_research_coverage', {})['rows']
    assert (morning['event_type'], morning['available_report_id'], morning['stated_report_id']) == ('buy', None, None)
    assert (afternoon['event_type'], afternoon['available_report_id'], afternoon['stated_report_id']) == (
        'sell', report_id, report_id)

    correction = late.model_copy(update={'report_id': None})
    dividend = buy(kind='dividend', shares=0, price=0, cash='2500', broker_id='div',
                   occurred_at='2026-10-28T09:00:00+08:00')
    other = buy(code='000858', broker_id='next', price='120', occurred_at='2026-10-29T10:00:00+08:00')
    corrected = batch(book, version=1, events=[correction, dividend, other], voids=[afternoon['event_id']],
                      cash='190500', positions={'000858': 100})
    assert submit(book, corrected)['status'] == 'posted'
    first, second, third = invoke(ctx, 'account_research_coverage', {})['rows']
    assert first == morning and second['event_id'] != afternoon['event_id']
    assert (second['available_report_id'], second['same_day'], second['stated_report_id']) == (report_id, 1, None)
    assert (third['company_key'], third['available_report_id']) == ('000858', None)


# --- Evidence byte storage ---


def test_atomic_deduplicated_private_storage(tmp_path):
    directory = tmp_path / 'private' / 'evidence'
    content = b'evidence storage boundary sample'
    with ThreadPoolExecutor(max_workers=2) as pool:
        hashes = list(pool.map(lambda _: evidence.store(directory, content), range(8)))
    assert set(hashes) == {hashlib_sha256(content)}
    assert list(directory.iterdir()) == [directory / hashes[0]]
    assert directory.stat().st_mode & 0o777 == 0o700
    assert (directory / hashes[0]).stat().st_mode & 0o777 == 0o600
    assert (directory / hashes[0]).read_bytes() == content
    assert evidence.verify(directory, hashes[0]) is True


def hashlib_sha256(content: bytes) -> str:
    import hashlib
    return hashlib.sha256(content).hexdigest()


def test_bad_inputs_are_rejected_without_files(tmp_path):
    directory = tmp_path / 'evidence'
    for content in ('text', b'', b'x' * (evidence.MAX_BYTES + 1)):
        with pytest.raises(evidence.EvidenceError):
            evidence.store(directory, content)
    for sha in ('../escape', 'A' * 64, 'x', '0' * 64):
        with pytest.raises(evidence.EvidenceError):
            evidence.verify(directory, sha)
    assert not directory.exists()


def test_writes_require_present_files_and_checks_rehash_them(tmp_path):
    directory = tmp_path / 'evidence'
    sha = evidence.store(directory, b'original')
    missing = '0' * 64
    assert evidence.problems(directory, [sha, missing, '../x', missing]) == {
        missing: '凭证原件缺失', '../x': '凭证哈希须为64位小写十六进制'}
    with pytest.raises(evidence.EvidenceError, match=missing):
        evidence.require(directory, [sha, missing])
    evidence.require(directory, [sha])
    (directory / sha).write_bytes(b'changed')
    assert evidence.problems(directory, [sha]) == {}
    assert set(evidence.inspect_files(directory, [sha, missing])) == {
        f'账户凭证 {missing}：凭证原件缺失或无法读取', f'账户凭证 {sha}：凭证内容与哈希不符'}
    # Storing the original again does not repair or replace an existing object.
    assert evidence.store(directory, b'original') == sha
    assert (directory / sha).read_bytes() == b'changed'


def test_failed_install_removes_temporary_file(tmp_path, monkeypatch):
    directory = tmp_path / 'evidence'

    def fail(*args, **kwargs):
        raise OSError('controlled failure')

    monkeypatch.setattr(os, 'replace', fail)
    with pytest.raises(evidence.EvidenceError):
        evidence.store(directory, b'input')
    assert not list(directory.iterdir())


# --- Reconciliation & event validation ---


def _reconcile_event(**changes):
    return Event.model_validate(dict(kind='buy', code='600519', occurred_at='2026-10-08T15:30:00+08:00',
                                     shares=100, price='1400.5') | changes)


def test_quantity_cash_and_marked_sell_dividend_adjustment_variants():
    opening = Opening(positions={}, cash='200000')
    events = [_reconcile_event(), _reconcile_event(kind='dividend', shares=0, price=0, cash='2500', occurred_at='2026-10-20T09:00:00+08:00'),
              _reconcile_event(kind='adjustment', shares=100, price=0, occurred_at='2026-10-21T09:00:00+08:00'),
              _reconcile_event(kind='sell', shares=50, price='700', fees='5', tax='17.5', occurred_at='2026-10-22T10:00:00+08:00')]
    result = project(opening, list(reversed(events)))
    assert result.positions == {'600519': 150} and result.cash == Decimal('97427.5')
    snapshot = Snapshot(positions=result.positions, cash=result.cash, market_values={'600519': '105000'}, total_assets='202427.5')
    assert reconcile(result, snapshot, Decimal('0')) == []
    bad = snapshot.model_copy(update={'cash': Decimal('97427.6')})
    assert {d['field'] for d in reconcile(result, bad, Decimal('0'))} == {'cash', 'total_assets'}
    assert reconcile(result, bad, Decimal('0.1')) == []


def test_business_identity_ignores_decimal_spelling_and_normalizes_time():
    assert identity(_reconcile_event(), 'a') == identity(_reconcile_event(price='1400.500', occurred_at='2026-10-08T07:30:00Z'), 'a')
    assert identity(_reconcile_event(), 'a') != identity(_reconcile_event(), 'b')
    assert identity(_reconcile_event(broker_id='123'), 'a') == identity(_reconcile_event(broker_id='123', price='1401'), 'a')


@pytest.mark.parametrize('change', [{'price': True}, {'price': 'NaN'}, {'fees': 'Infinity'}, {'shares': True},
                                    {'shares': 1.5}, {'occurred_at': '2026-10-08'}, {'kind': 'deposit'},
                                    {'kind': 'adjustment', 'price': 1}, {'cash': '100'}])
def test_invalid_boundary_rejected(change):
    with pytest.raises(ValidationError):
        _reconcile_event(**change)


def test_negative_states_and_missing_value_rejected():
    with pytest.raises(ValueError, match='负'):
        project(Opening(positions={}, cash='1'), [_reconcile_event()])
    with pytest.raises(ValueError, match='负'):
        project(Opening(positions={}, cash='200000'), [_reconcile_event(kind='sell')])
    with pytest.raises(ValidationError, match='市值'):
        Snapshot(positions={'600519': 100}, cash=0, market_values={}, total_assets=0)
    with pytest.raises(ValueError, match='容差'):
        reconcile(Opening(positions={}, cash=0), Snapshot(positions={}, cash=0, market_values={}, total_assets=0), Decimal('-1'))


def test_cash_only_events_are_explicit_positive_amounts():
    events = [Event(kind='deposit', occurred_at='2026-10-08T10:00:00', cash='100'),
              Event(kind='withdrawal', occurred_at='2026-10-08T10:01:00', cash='20'),
              Event(kind='fee', occurred_at='2026-10-08T10:02:00', cash='1.5')]
    assert project(Opening(positions={}, cash=0), events).cash == Decimal('78.5')


def test_trade_charges_stay_within_the_statutory_ceiling():
    # Real ledger trades: 601600 buy 1590.00 with fees 2.02; 002050 sell 10860.00 with fees 6.36 and stamp duty 5.43.
    _reconcile_event(code='601600', shares=300, price='5.30', fees='2.02', occurred_at='2026-11-13T10:00:00+08:00')
    _reconcile_event(kind='sell', code='002050', shares=600, price='18.10', fees='6.36', tax='5.43', occurred_at='2026-11-30T10:00:00+08:00')
    # Ceiling of the 1590 buy: 5 minimum commission + 0.159 venue fees + 0.01 rounding = 5.169.
    _reconcile_event(code='601600', shares=300, price='5.30', fees='5.16', occurred_at='2026-11-13T10:00:00+08:00')
    with pytest.raises(ValidationError, match='法定费用上限 5.17 元'):
        # Marked variant: an unrecorded 5,000 withdrawal pushed into the trade's fees.
        _reconcile_event(code='601600', shares=300, price='5.30', fees='5002.02', occurred_at='2026-11-13T10:00:00+08:00')
    with pytest.raises(ValidationError, match='买入不征印花税'):
        _reconcile_event(code='601600', shares=300, price='5.30', fees='2.02', tax='0.8', occurred_at='2026-11-13T10:00:00+08:00')
    # Stamp duty was 1‰ before 2023-08-28: the 10860 sell's ceiling is 44.54 then and 39.11 now.
    charged = dict(kind='sell', code='002050', shares=600, price='18.10', fees='6.36', tax='36')
    _reconcile_event(**charged, occurred_at='2023-08-25T10:00:00+08:00')
    with pytest.raises(ValidationError, match='法定费用上限 39.11 元'):
        _reconcile_event(**charged, occurred_at='2026-11-30T10:00:00+08:00')


def test_dividend_and_cash_event_errors_name_the_fields_to_drop():
    with pytest.raises(ValidationError, match='dividend 只填 code 与税后到账 cash'):
        _reconcile_event(kind='dividend', shares=0, price=0, cash='90', tax='10')
    with pytest.raises(ValidationError, match='deposit 只填正 cash'):
        Event(kind='deposit', occurred_at='2026-10-08T10:00:00', cash='100', fees='1')


# --- Valuation-time contracts ---


def _snapshot(**changes):
    return dict(positions={}, cash='100', market_values={}, total_assets='100') | changes


def _observation(**changes):
    return dict(observed_at='2026-10-08T16:00:00+08:00', total_assets='100') | changes


def _valued_batch(book, stamp, **changes):
    raw = batch(book, **changes).model_dump(mode='json')
    raw['snapshot']['portfolio_value_as_of'] = stamp
    return ledger.Batch.model_validate(raw)


@pytest.mark.parametrize('kind', ['snapshot', 'observation'])
@pytest.mark.parametrize('stamp', [True, 0, 1791430200.5, '2026-10-08', '2026-10-08T15:30:00',
                                    datetime(2026, 10, 8, 15, 30), date(2026, 10, 8)])
def test_valuation_requires_explicit_full_time_and_timezone(kind, stamp):
    model, data = (Snapshot, _snapshot()) if kind == 'snapshot' else (ledger.Observation, _observation())
    with pytest.raises(ValidationError):
        model.model_validate(data | {'portfolio_value_as_of': stamp})


@pytest.mark.parametrize('kind', ['snapshot', 'observation'])
def test_timestamp_normalizes_timezone_and_absent_value_preserves_legacy_json(kind):
    model, data = (Snapshot, _snapshot()) if kind == 'snapshot' else (ledger.Observation, _observation())
    original = model.model_validate(data).model_dump(mode='json')
    explicit_none = model.model_validate(data | {'portfolio_value_as_of': None}).model_dump(mode='json')
    assert original == explicit_none and 'portfolio_value_as_of' not in original
    assert gate.digest(original) == gate.digest(explicit_none)
    first = model.model_validate(data | {'portfolio_value_as_of': '2026-10-08T07:30:00Z'})
    second = model.model_validate(data | {'portfolio_value_as_of': '2026-10-08T15:30:00+08:00'})
    assert first.model_dump(mode='json') == second.model_dump(mode='json')
    assert first.model_dump(mode='json')['portfolio_value_as_of'] == '2026-10-08T15:30:00+08:00'


@pytest.mark.parametrize('changes', [
    {'total_assets': None, 'cash': '100'},
    {'observed_at': '2026-10-08T15:29:00+08:00'},
    {'observed_at': '2026-10-08T16:00:00'},
])
def test_observation_timestamp_requires_total_and_causal_aware_observation(changes):
    with pytest.raises(ValidationError):
        ledger.Observation.model_validate(_observation(portfolio_value_as_of='2026-10-08T15:30:00+08:00', **changes))


def test_legacy_posted_hash_and_explicit_null_retry_are_unchanged(book):
    value = batch(book)
    original = value.model_dump(mode='json')
    receipt = submit(book, value)
    assert receipt['status'] == 'posted' and receipt['request_hash'] == gate.digest(original)
    original['snapshot']['portfolio_value_as_of'] = None
    assert submit(book, ledger.Batch.model_validate(original)) == receipt
    assert book[0].execute('SELECT count(*) FROM account_batches').fetchone()[0] == 1


def test_valued_snapshot_is_stored_and_repeated_submission_is_idempotent(book):
    value = _valued_batch(book, '2026-10-08T15:30:00+08:00')
    result = submit(book, value)
    assert result['status'] == 'posted' and submit(book, value) == result
    saved_req = book[0].execute('SELECT request FROM account_batches WHERE id=?', (result['receipt_id'],)).fetchone()[0]
    assert json.loads(saved_req)['snapshot']['portfolio_value_as_of'] == '2026-10-08T15:30:00+08:00'
    assert book[0].execute('SELECT count(*) FROM account_journal').fetchone()[0] == 1


def test_corrected_observation_time_appends_and_keeps_original_request(book):
    conn, principal, directory, sha = book

    def save(stamp):
        return ledger.observe(conn, principal, 'a', ledger.Observation.model_validate(
            _observation(portfolio_value_as_of=stamp)), directory, sha)

    first = save('2026-10-08T15:30:00+08:00')
    original = conn.execute('SELECT observation FROM account_observations WHERE id=?', (first['observation_id'],)).fetchone()[0]
    assert save('2026-10-08T07:30:00Z') == first
    corrected = save('2026-10-08T15:35:00+08:00')
    assert corrected['observation_id'] != first['observation_id']
    assert corrected['request_hash'] != first['request_hash']
    assert conn.execute('SELECT observation FROM account_observations WHERE id=?', (first['observation_id'],)).fetchone()[0] == original
    assert conn.execute('SELECT count(*) FROM account_journal').fetchone()[0] == 0


def test_future_observation_never_persists(book):
    conn, principal, directory, sha = book
    value = ledger.Observation.model_validate(_observation(
        observed_at='2099-01-01T16:00:00+08:00', portfolio_value_as_of='2099-01-01T15:00:00+08:00'))
    with pytest.raises(ledger.LedgerError):
        ledger.observe(conn, principal, 'a', value, directory, sha)
    assert conn.execute('SELECT count(*) FROM account_observations').fetchone()[0] == 0
    assert conn.execute('SELECT count(*) FROM account_journal').fetchone()[0] == 0


@pytest.mark.parametrize('case', ['future', 'before-opening', 'before-new-event', 'before-retained-event'])
def test_impossible_snapshot_time_returns_conflict_without_financial_write(book, case):
    if case == 'before-retained-event':
        assert submit(book, batch(book))['status'] == 'posted'
        value = _valued_batch(book, '2026-10-08T15:29:00+08:00', version=1, events=[])
    elif case == 'before-opening':
        value = _valued_batch(book, '2026-09-30T15:30:00+08:00', events=[], positions={}, cash='200000')
    else:
        value = _valued_batch(book, '2099-01-01T15:30:00+08:00' if case == 'future' else '2026-10-08T15:29:00+08:00')
    before = ledger.state(book[0], book[1], 'a')
    events = book[0].execute('SELECT id,event FROM account_journal ORDER BY id').fetchall()
    result = submit(book, value)
    assert result['status'] == 'conflict'
    assert ledger.receipt(book[0], book[1], 'a', result['receipt_id']) == result
    assert ledger.state(book[0], book[1], 'a') == before
    assert book[0].execute('SELECT id,event FROM account_journal ORDER BY id').fetchall() == events


def test_same_second_fractional_time_is_not_future_or_lost_from_record(book, monkeypatch):
    now = datetime.fromisoformat('2026-11-11T16:00:00.999999+08:00')

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr(ledger, 'datetime', Clock)
    monkeypatch.setattr(db, 'now', lambda: '2026-11-11T16:00:00+08:00')
    stamp = '2026-11-11T16:00:00.500000+08:00'
    value = _valued_batch(book, stamp, events=[], positions={}, cash='200000')
    result = submit(book, value)
    assert result['status'] == 'posted'
    recorded = book[0].execute('SELECT created_at FROM account_batches WHERE id=?', (result['receipt_id'],)).fetchone()[0]
    assert datetime.fromisoformat(recorded) >= datetime.fromisoformat(stamp)
    observed = ledger.observe(book[0], book[1], 'a', ledger.Observation.model_validate(_observation(
        observed_at=now.isoformat(), portfolio_value_as_of=stamp)), book[2], book[3])
    recorded = book[0].execute('SELECT created_at FROM account_observations WHERE id=?', (observed['observation_id'],)).fetchone()[0]
    assert datetime.fromisoformat(recorded) >= datetime.fromisoformat(stamp)


# --- Audit integrity ---


@pytest.fixture
def posted(request):
    account = request.getfixturevalue("book")
    submit(account, batch(account))
    return account


def _corrupt(conn, sql):
    for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'account_%'").fetchall():
        conn.execute('DROP TRIGGER ' + row[0])
    conn.execute('PRAGMA foreign_keys=OFF')
    conn.execute(sql)


def test_clean_conflicts_duplicates_and_corrections(posted):
    conn = posted[0]
    assert audit.inspect(conn) == []
    submit(posted, batch(posted, version=1))
    submit(posted, batch(posted, version=0))
    assert audit.inspect(conn) == []
    event_id = conn.execute('SELECT id FROM account_journal').fetchone()[0]
    submit(posted, batch(posted, version=1, events=[buy(price='1401')], cash='59900', voids=[event_id]))
    assert audit.inspect(conn) == []


@pytest.mark.parametrize('sql,expected', [
    ("UPDATE account_journal SET business_id='wrong'", '业务身份'),
    ("UPDATE account_journal SET account_id='missing'", '归属'),
    ("UPDATE account_journal SET company_key='000001'", '公司/时间'),
    ("UPDATE account_batches SET request_hash='wrong'", '哈希'),
    ("UPDATE account_batches SET receipt=json_set(receipt,'$.status','conflict')", '状态'),
    ("UPDATE account_batches SET status='conflict'", '未入账'),
    ("UPDATE account_books SET projection=json_set(projection,'$.cash','0')", '投影'),
    ("UPDATE account_books SET version=99", '版本'),
    ("UPDATE account_journal SET event='{}'", '非法'),
])
def test_tampering_is_reported(posted, sql, expected):
    _corrupt(posted[0], sql)
    assert any(expected in p for p in audit.inspect(posted[0]))


def test_duplicate_active_business_id(posted):
    conn = posted[0]
    conn.execute('INSERT INTO account_journal(account_id,batch_id,business_id,company_key,occurred_at,event) '
                 'SELECT account_id,batch_id,business_id,company_key,occurred_at,event FROM account_journal')
    assert any('重复' in p for p in audit.inspect(conn))


def test_legacy_database():
    conn = sqlite3.connect(':memory:')
    with pytest.raises(sqlite3.OperationalError, match='account_books'):
        audit.inspect(conn)
    conn.close()


# --- Current account view & MCP tool ---


def test_bound_account_reads_only_selected_ledger_and_is_read_only(bound_book):
    _, conn, principal, _, _ = bound_book
    before = list(conn.iterdump())
    result = account_view.current(conn, principal)
    assert result['codes'] == ['600001']
    assert result['source']['account_id'] == 'a'
    assert list(conn.iterdump()) == before


def test_unbound_account_and_corrupt_projection_are_rejected(bound_book):
    _, conn, principal, _, _ = bound_book
    conn.execute("UPDATE account_books SET projection=?", (json.dumps({'positions': {}, 'cash': '10000'}),))
    with pytest.raises(registry.PolicyError, match='无法核对'):
        account_view.current(conn, principal)
    conn.execute("UPDATE account_books SET is_bound=0")
    with pytest.raises(registry.PolicyError, match='已核对'):
        account_view.current(conn, principal)


def test_closed_ledger_does_not_resurrect_active_legacy_row(bound_book):
    _, conn, principal, directory, sha = bound_book
    ledger_book = (conn, principal, directory, sha)
    assert pos_support.submit(ledger_book, pos_support.batch(ledger_book, [pos_support.event('sell')], shares=0, cash='11200'))['status'] == 'posted'
    assert account_view.current(conn, principal)['codes'] == []


def test_unconvertible_ledger_code_is_explicit_failure(tmp_path):
    path = tmp_path / 'app.db'
    with db.migrate_database(path) as conn:
        principal = api_keys.authenticate(conn, api_keys.create(conn, 'empty'))
        bind_empty_ledger(conn, principal, tmp_path)
        conn.execute(
            "UPDATE account_books SET projection=? WHERE account_id='a'",
            (json.dumps({'positions': {'not-an-a-share': 100}, 'cash': '10000'}),),
        )
        with pytest.raises(registry.PolicyError, match='无法核对'):
            account_view.current(conn, principal)


def test_current_account_rejects_revoked_key(bound_book):
    path, conn, principal, _, _ = bound_book
    context = Context(conn, path, principal)
    assert invoke(context, 'account_current', {})['data']['codes'] == ['600001']
    assert api_keys.revoke(conn, principal.key_id)
    with pytest.raises(ToolError) as denied:
        invoke(context, 'account_current', {})
    assert denied.value.status == 403


def test_verified_empty_ledger_is_distinct_from_missing_source(tmp_path):
    path = tmp_path / 'app.db'
    with db.migrate_database(path) as conn:
        principal = api_keys.authenticate(conn, api_keys.create(conn, 'empty'))
        bind_empty_ledger(conn, principal, tmp_path)
        assert account_view.current(conn, principal)['codes'] == []
        conn.execute('UPDATE account_books SET is_bound=0')
        with pytest.raises(registry.PolicyError, match='已核对'):
            account_view.current(conn, principal)
