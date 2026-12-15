"""Shadow journal invariants; structural numbers from test_account, not broker acceptance evidence."""
from datetime import datetime
from decimal import Decimal
from pathlib import Path
import sqlite3

import pytest
from support.continuation import insert_captured_report
from a_share_research import api_keys, db
from a_share_research.account import evidence, ledger, position_store
from a_share_research.account.reconciliation import Event, Opening
from support.accounts import batch, buy, submit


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
    value=batch(book)
    result=submit(book,value)
    assert result['status']=='posted' and result['added']==1 and result['version']==1
    assert submit(book,value)==result
    assert ledger.receipt(book[0],book[1],'a',result['receipt_id'])==result
    repeated=submit(book,batch(book,version=1))
    assert repeated['duplicates']==1 and repeated['added']==0 and repeated['version']==1
    assert book[0].execute('SELECT count(*) FROM account_journal').fetchone()[0]==1


def test_same_broker_change_needs_void_and_preserves_original(book):
    submit(book,batch(book))
    changed=buy(price='1401')
    result=submit(book,batch(book,version=1,events=[changed],cash='59900'))
    assert result['status']=='conflict'
    page=ledger.events(book[0],book[1],'a')
    assert len(page['events'])==1 and page['events'][0]['active']
    original=book[0].execute('SELECT id,event FROM account_journal').fetchone()
    assert page['events'][0]['id']==original['id']
    corrected=submit(book,batch(book,version=1,events=[changed],cash='59900',voids=[original['id']]))
    assert corrected['status']=='posted' and corrected['voided']==1 and corrected['added']==1
    assert book[0].execute('SELECT event FROM account_journal WHERE id=?',(original['id'],)).fetchone()[0]==original['event']
    assert book[0].execute('SELECT count(*) FROM account_journal').fetchone()[0]==2
    history=ledger.events(book[0],book[1],'a')['events']
    assert [r['active'] for r in history]==[False,True]
    assert len(ledger.events(book[0],book[1],'a',after_id=original['id'])['events'])==1


def test_cashflow_partial_sell_and_corporate_action(book):
    events=[buy(),buy(kind='dividend',shares=0,price=0,cash='2500',broker_id='div',occurred_at='2026-10-09T09:00:00'),
            buy(kind='adjustment',shares=100,price=0,broker_id='split',occurred_at='2026-10-10T09:00:00'),
            buy(kind='sell',shares=50,price='700',fees='5',tax='17.5',broker_id='sell',occurred_at='2026-10-11T09:00:00'),
            Event(kind='withdrawal',cash='1000',occurred_at='2026-10-12T09:00:00')]
    result=submit(book,batch(book,events=events,positions={'600519':150},cash='96427.5'))
    assert result['status']=='posted' and result['added']==5


@pytest.mark.parametrize('field', ['shares','cash','assets'])
def test_reconciliation_conflict_changes_no_projection_or_events(book,field):
    value=batch(book)
    if field=='shares':value.snapshot.positions['600519']=101
    if field=='cash':value.snapshot.cash+=1
    if field=='assets':value.snapshot.total_assets+=1
    before=ledger.state(book[0],book[1],'a')
    assert submit(book,value)['status']=='conflict'
    assert ledger.state(book[0],book[1],'a')==before
    assert book[0].execute('SELECT count(*) FROM account_journal').fetchone()[0]==0


def test_atomic_insert_failure_rolls_back_receipt_and_projection(book):
    conn=book[0]
    conn.execute("CREATE TRIGGER reject_journal BEFORE INSERT ON account_journal BEGIN SELECT RAISE(ABORT,'write interrupted'); END")
    result=submit(book,batch(book))
    assert result['status']=='service_failure'
    assert ledger.receipt(conn,book[1],'a',result['receipt_id'])==result
    assert conn.execute("SELECT count(*) FROM account_batches WHERE status='posted'").fetchone()[0]==0
    assert conn.execute('SELECT count(*) FROM account_journal').fetchone()[0]==0
    assert ledger.state(conn,book[1],'a')['version']==0


def test_missing_evidence_can_be_supplied_and_same_payload_retried(book):
    value=batch(book)
    path=book[2]/book[3]
    content=path.read_bytes()
    path.unlink()
    assert submit(book,value)['status']=='missing_material'
    evidence.store(book[2],content)
    assert submit(book,value)['status']=='posted'


def test_journal_and_cost_writes_hash_evidence_before_transaction(book, monkeypatch):
    conn, principal, directory, sha = book
    hash_file = evidence._hash_file
    reads = []

    def track_hash(fd, digest):
        reads.append((digest, conn.in_transaction))
        return hash_file(fd, digest)

    monkeypatch.setattr(evidence, '_hash_file', track_hash)
    opened_at = datetime.fromisoformat('2026-10-01T00:00:00+08:00')
    state = ledger.initialize(conn, principal, 'new', Opening(positions={}, cash='200000'),
                              opened_at, directory, sha, tolerance=Decimal('0'))
    assert state['version'] == 0
    assert position_store.initialize(conn, principal, 'a', [], directory, [sha])['version'] == 0
    observation = ledger.Observation(observed_at=opened_at, cash='200000')
    assert ledger.observe(conn, principal, 'a', observation, directory, sha)['status'] == 'observed'
    assert ledger.submit(conn, principal, 'new', batch(book), directory)['status'] == 'posted'
    assert reads == [(sha, False)] * 4


@pytest.mark.parametrize('corrupt', [False, True], ids=['missing', 'corrupt'])
def test_unavailable_evidence_preserves_submit_receipt_priority(book, corrupt):
    conn, principal, directory, sha = book
    value = batch(book)
    posted = submit(book, value)
    assert posted['status'] == 'posted'
    if corrupt:
        (directory / sha).write_bytes(b'changed')
    else:
        (directory / sha).unlink()

    revoked = api_keys.authenticate(conn, api_keys.create(conn, 'revoked'))
    assert api_keys.revoke(conn, revoked.key_id)
    opened_at = datetime.fromisoformat('2026-10-01T00:00:00+08:00')
    for call in (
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


def test_submit_records_tampering_between_precheck_and_write_lock(book, monkeypatch):
    conn, principal, directory, sha = book
    precheck_all = evidence.precheck_all

    def tamper_after_precheck(directory, hashes):
        checked = precheck_all(directory, hashes)
        assert isinstance(checked[sha], evidence.FileIdentity) and not conn.in_transaction
        (directory / sha).write_bytes(b'changed after precheck')
        return checked

    monkeypatch.setattr(evidence, 'precheck_all', tamper_after_precheck)
    rejected = submit(book, batch(book))
    assert rejected['status'] == 'missing_material'
    assert rejected['problems'] == [{'field': 'evidence_hashes', 'actual': sha, 'expected': '凭证内容与哈希不符'}]
    assert ledger.receipt(conn, principal, 'a', rejected['receipt_id']) == rejected
    assert conn.execute('SELECT count(*) FROM account_journal').fetchone()[0] == 0
    assert ledger.state(conn, principal, 'a')['version'] == 0


def test_stale_version_rejected(book):
    other=db.migrate_database(Path(book[0].execute('PRAGMA database_list').fetchone()[2]))
    stale_version=ledger.state(other,book[1],'a')['version']
    submit(book,batch(book))
    stale=batch(book,version=stale_version,events=[])
    try:
        assert ledger.submit(other,book[1],'a',stale,book[2])['status']=='conflict'
    finally:
        other.close()


def test_explicit_basis_rejects_other_company_future_and_failed_reports(book):
    conn=book[0]
    for code,passed,created in [('000858',1,'2026-10-01'),('600519',1,'2026-10-09'),('600519',0,'2026-10-01')]:
        run=db.create_run(conn,code,status='done')
        insert_captured_report(conn,run,code,'test structure','2025-12-31',passed,None,{})
        rid=conn.execute('SELECT id FROM reports WHERE run_id=?',(run,)).fetchone()[0]
        conn.execute('UPDATE reports SET created_at=? WHERE id=?',(created,rid))
        assert submit(book,batch(book,events=[buy(report_id=rid)]))['status']=='conflict'
    assert conn.execute('SELECT count(*) FROM account_journal').fetchone()[0]==0


def test_revoked_grant_cannot_append_a_batch(book):
    conn, principal, _, _ = book
    value = batch(book)
    assert api_keys.revoke(conn, principal.key_id)
    with pytest.raises(ledger.LedgerError) as error:
        ledger.submit(conn, principal, 'a', value, book[2])
    assert error.value.status == 403
    assert conn.execute('SELECT COUNT(*) FROM account_batches').fetchone()[0] == 0


def test_append_guards_and_observation_never_infer_trades(book):
    submit(book,batch(book))
    for sql in ('DELETE FROM account_journal','UPDATE account_batches SET receipt=receipt',
                'UPDATE account_books SET opening=opening'):
        with pytest.raises(sqlite3.IntegrityError):book[0].execute(sql)
    observed=ledger.observe(book[0],book[1],'a',ledger.Observation(observed_at='2026-10-08T16:00:00',total_assets='300000'),book[2],book[3])
    assert observed['trades_recorded'] is False
    assert ledger.state(book[0],book[1],'a')['version']==1


def test_valid_explicit_basis_is_kept_on_event(book):
    conn=book[0]
    run=db.create_run(conn,'600519',status='done')
    insert_captured_report(conn,run,'600519','structural','2025-12-31',True,None,{})
    rid=conn.execute('SELECT id FROM reports WHERE run_id=?',(run,)).fetchone()[0]
    conn.execute("UPDATE reports SET created_at='2026-10-01T09:00:00+08:00' WHERE id=?",(rid,))
    assert submit(book,batch(book,events=[buy(report_id=rid)]))['status']=='posted'
    import json
    assert json.loads(conn.execute('SELECT event FROM account_journal').fetchone()[0])['report_id']==rid


@pytest.mark.parametrize('limit', [-1, 0, 1001, True])
def test_events_rejects_invalid_page_limit(book, limit):
    with pytest.raises(ledger.LedgerError) as exc:
        ledger.events(book[0], book[1], 'a', limit=limit)
    assert exc.value.status == 422