"""Invented ledger transport fixtures only; these are not broker or investment evidence."""
from copy import deepcopy
import json
import sqlite3

import pytest

from a_share_research import db, gate, integrity
from a_share_research.account import cycle_analysis, ledger
from a_share_research.policy import account_input
from a_share_research.policy.v0 import account_store
from support.account_analysis import open_alert, request
from support.policy import observe
from support.positions import batch, event, state, submit


def source(book):
    path,conn,_,_,_=book
    return account_input.read(conn,path.parent,conn.execute('SELECT mode,updated_at,watermark FROM account_source').fetchone())


def test_bound_source_uses_account_scoped_projection_without_old_asset_file(bound_book):
    before=source(bound_book)
    assert set(before)==set(account_input.SOURCE_FIELDS)
    assert before['mode']=='ledger' and before['account_version']==0 and before['asset'] is None
    assert before['last_observation_id']==0 and before['last_analysis_id']==2
    assert before['watermark']['account_id']=='a'
    account_input.validate_source(before)
    assert account_input.watermarks(bound_book[1])==account_input.source_watermarks(before)
    (bound_book[0].parent/'account-snapshot.json').write_text('invalid legacy file must not be opened')
    assert source(bound_book)==before
    with sqlite3.connect(bound_book[0].as_uri()+'?mode=ro',uri=True) as plain:
        row=plain.execute('SELECT mode,updated_at,watermark FROM account_source').fetchone()
        assert account_input.read(plain,bound_book[0].parent,row)==before


def test_asset_observation_changes_watermarks_without_inventing_valuation_time(bound_book):
    before=source(bound_book)
    observed=observe(bound_book)
    after=source(bound_book)
    assert after['account_version']==before['account_version']==0
    assert after['last_observation_id']==observed['observation_id']>before['last_observation_id']
    assert account_input.watermarks(bound_book[1])!=account_input.source_watermarks(before)
    assert account_input.watermarks(bound_book[1])==account_input.source_watermarks(after)
    assert after['asset']['source']=='account_observation'
    assert after['asset']['record_id']==observed['observation_id']
    assert after['asset']['portfolio_value']=='11200' and after['asset']['portfolio_value_as_of'] is None
    assert after['asset']['recorded_at']!='2026-11-01T15:00:00+08:00'
    assert source(bound_book)==after


def test_posted_no_event_snapshot_counts_as_asset_change_at_same_version(bound_book,monkeypatch):
    observe(bound_book)
    before=source(bound_book)
    monkeypatch.setattr(db,'now',lambda:'2099-01-01T00:00:00+08:00')
    _,conn,principal,directory,sha=bound_book
    receipt=ledger.submit(conn,principal,'a',batch((conn,principal,directory,sha),[],shares=100,cash='10000'),directory)
    assert receipt['status']=='posted' and receipt['version']==0
    after=source(bound_book)
    assert after['account_version']==0 and before!=after
    assert account_input.watermarks(conn)!=account_input.source_watermarks(before)
    assert account_input.watermarks(conn)==account_input.source_watermarks(after)
    assert after['asset']['source']=='account_batch' and after['asset']['record_id']==receipt['receipt_id']
    assert after['asset']['portfolio_value_as_of'] is None


def test_scoped_baseline_is_required_even_when_legacy_analysis_exists(bound_book):
    conn=bound_book[1]
    conn.execute('DROP TRIGGER account_analysis_no_delete')
    conn.execute("DELETE FROM account_analysis_history WHERE account_id='a'")
    with pytest.raises(account_input.AccountInputError): source(bound_book)


def reopen(bound_book, framework=None):
    """Close the seed cycle and open a new one, optionally with complete v0 context."""
    _,conn,principal,directory,sha=bound_book
    book=(conn,principal,directory,sha)
    assert submit(book,batch(book,[event('sell')],shares=0,cash='11200'))['status']=='posted'
    buy=event(price='10',broker_id='structural-reopen',occurred_at='2026-11-03T10:00:00+08:00')
    entries=None
    if framework:
        profile=account_store.read(conn,principal,'a')['profile_identity']
        entries={'0':dict(policy_identity=profile,framework=framework,name='Structural reopened')}
    assert submit(book,batch(book,[buy],version=1,shares=100,cash='10200',entries=entries))['status']=='posted'
    return state(book)['projection']['cycles'][-1]['cycle_id']


@pytest.mark.parametrize('kind,legacy_id',[('cycle',2),('event',20)])
def test_identity_collision_is_corruption_even_while_framework_is_missing(bound_book,tmp_path,kind,legacy_id):
    path,conn=bound_book[:2]
    cycle_id=reopen(bound_book)
    assert integrity.check(path,tmp_path/'pdf')[0]==[]
    identity=cycle_id if kind=='cycle' else cycle_id.removeprefix('event:')
    conn.execute('DROP TRIGGER account_projection_ids_no_update')
    # Explicitly tampered mapping: the new identity takes a number owned by saved legacy history.
    assert conn.execute('UPDATE account_projection_ids SET legacy_id=? WHERE kind=? AND identity=?',
                        (legacy_id,kind,identity)).rowcount==1
    for read_corrupt in (lambda:account_store.project(conn,'a'),lambda:account_store.read(conn,bound_book[2],'a')):
        with pytest.raises(ledger.LedgerError,match='编号与保存的旧.*冲突') as caught: read_corrupt()
        assert not isinstance(caught.value,account_store.PolicyProjectionGap)
    assert any('冲突' in item for item in account_store.inspect(conn))
    assert any('冲突' in item for item in integrity.check(path,tmp_path/'pdf')[0])
    for strict in (True,False):
        row=conn.execute('SELECT mode,updated_at,watermark FROM account_source').fetchone()
        with pytest.raises(account_input.AccountInputError):
            account_input.read(conn,path.parent,row,require_v0_projection=strict)


def test_new_cycle_branch_without_its_baseline_is_corruption_not_uninitialised(bound_book):
    path,conn,principal,directory,sha=bound_book
    book=(conn,principal,directory,sha)
    cycle_id=reopen(bound_book,'A通用')
    base=cycle_analysis.initialize(conn,principal,'a',cycle_id,cycle_analysis.Initialize(
        expected_account_version=2,evidence_hashes=[sha]),directory)
    cycle_analysis.update(conn,principal,'a',cycle_id,request(book,[open_alert()]),directory)
    source(bound_book)
    conn.execute('DROP TRIGGER account_analysis_no_delete')
    conn.execute('PRAGMA foreign_keys=OFF')  # Version 1 references the baseline being removed.
    assert conn.execute("DELETE FROM account_analysis_history WHERE account_id='a' AND holding_id=? AND version=0",
                        (base['holding_id'],)).rowcount==1
    row=conn.execute('SELECT mode,updated_at,watermark FROM account_source').fetchone()
    for strict in (True,False):
        with pytest.raises(account_input.AccountInputError) as caught:
            account_input.read(conn,path.parent,row,require_v0_projection=strict)
        assert not isinstance(caught.value,account_input.AnalysisBaselineGap)


def test_missing_or_altered_actual_evidence_fails_closed(bound_book):
    observe(bound_book)
    (bound_book[3]/bound_book[4]).write_bytes(b'explicit malformed evidence variant')
    with pytest.raises(account_input.AccountInputError): source(bound_book)


def test_v0_gap_is_raised_only_after_ledger_and_evidence_verify(bound_book):
    path,conn,principal,directory,sha=bound_book
    book=(conn,principal,directory,sha)
    assert ledger.submit(conn,principal,'a',batch(book,[event('sell')],shares=0,cash='11200'),directory)['status']=='posted'
    reopen=event(price='10',broker_id='structural-reopen',occurred_at='2026-11-03T10:00:00+08:00')
    assert ledger.submit(conn,principal,'a',batch(book,[reopen],version=1,shares=100,cash='10200'),directory)['status']=='posted'
    row=conn.execute('SELECT mode,updated_at,watermark FROM account_source').fetchone()
    with pytest.raises(account_store.PolicyProjectionGap): source(bound_book)
    lenient,gaps=account_input.read(conn,path.parent,row,require_v0_projection=False)
    account_input.validate_source(lenient)
    assert lenient['account_version']==2 and len(gaps)==1 and '600001' in gaps[0]
    (directory/sha).write_bytes(b'explicit malformed evidence variant')
    for strict in (True,False):
        with pytest.raises(account_input.AccountInputError):
            account_input.read(conn,path.parent,row,require_v0_projection=strict)


def test_cash_projection_corruption_cannot_be_hidden_by_cost_projection(bound_book):
    conn=bound_book[1]
    projection=json.loads(conn.execute('SELECT projection FROM account_books').fetchone()[0])
    projection['cash']='99999'
    conn.execute('UPDATE account_books SET projection=?',(gate.canonical(projection),))
    with pytest.raises(account_input.AccountInputError,match='资金投影'): source(bound_book)


@pytest.mark.parametrize('variant',['missing-account','wrong-mode','missing-binding','unknown-binding-field','boolean-version','duplicate-key'])
def test_source_binding_never_guesses_account(bound_book,variant):
    conn=bound_book[1]
    row=list(conn.execute('SELECT mode,updated_at,watermark FROM account_source').fetchone())
    binding=json.loads(row[2])
    if variant=='missing-account': binding['account_id']='missing'
    elif variant=='wrong-mode': row[0]='mirror'
    elif variant=='missing-binding': binding.pop('account_id')
    elif variant=='unknown-binding-field': binding['guess']=True
    elif variant=='boolean-version': binding['schema_version']=True
    row[2]=gate.canonical(binding)
    if variant=='duplicate-key': row[2]=row[2].replace('"schema_version":1','"schema_version":1,"schema_version":1')
    with pytest.raises(account_input.AccountInputError): account_input.read(conn,bound_book[0].parent,row)


@pytest.mark.parametrize('variant',['extra','watermark-id','mixed-keys','legacy-hash','version','asset-time','asset-scope','asset-amount','asset-evidence'])
def test_saved_source_validation_is_strict_and_offline(bound_book,variant):
    observe(bound_book)
    saved=deepcopy(source(bound_book))
    legacy={
        'mode': saved['mode'],
        'source_sha256': 'a' * 64,
        'updated_at': saved['updated_at'],
        'watermark': deepcopy(saved['watermark']),
        'state_sha256': 'b' * 64,
        'account_version': saved['account_version'],
        'asset': deepcopy(saved['asset']),
    }
    account_input.validate_source(legacy)
    if variant=='extra': saved['unrecognized']=True
    elif variant=='watermark-id': saved['last_observation_id']=True
    elif variant=='mixed-keys': saved['source_sha256']='a'*64
    elif variant=='legacy-hash':
        saved=legacy
        saved['state_sha256']='invalid'
    elif variant=='version': saved['account_version']=True
    elif variant=='asset-time': saved['asset']['portfolio_value_as_of']='2026-11-01'
    elif variant=='asset-scope': saved['asset']['account_scope']='different'
    elif variant=='asset-amount': saved['asset']['portfolio_value']='NaN'
    elif variant=='asset-evidence': saved['asset']['evidence_hashes']=[]
    with pytest.raises(account_input.AccountInputError): account_input.validate_source(saved)


def test_corrupt_observation_payload_or_missing_evidence_fails_closed(bound_book, tmp_path):
    observe(bound_book)
    path, conn = bound_book[:2]
    conn.execute('DROP TRIGGER account_observations_no_update')
    conn.execute("UPDATE account_observations SET observation='{\"observed_at\":\"invalid\"}'")
    with pytest.raises(account_input.AccountInputError):
        source(bound_book)


@pytest.mark.parametrize('observation_amount,conflict',[('11200.00',False),('12000',True)])
def test_same_second_cross_source_assets_do_not_guess_order(bound_book,monkeypatch,observation_amount,conflict):
    monkeypatch.setattr(db,'now',lambda:'2026-11-11T12:00:00+08:00')
    observe(bound_book,observation_amount)
    _,conn,principal,directory,sha=bound_book
    receipt=ledger.submit(conn,principal,'a',batch((conn,principal,directory,sha),[],shares=100,cash='10000'),directory)
    assert receipt['status']=='posted'
    if conflict:
        with pytest.raises(account_input.AccountInputError,match='不能猜测先后'): source(bound_book)
    else:
        assert source(bound_book)['asset']['source']=='account_batch'


def test_same_source_same_second_uses_append_id(bound_book,monkeypatch):
    monkeypatch.setattr(db,'now',lambda:'2026-11-11T12:00:00+08:00')
    observe(bound_book,'11200')
    latest=observe(bound_book,'12300')
    selected=source(bound_book)['asset']
    assert selected['record_id']==latest['observation_id'] and selected['portfolio_value']=='12300'


def test_posted_snapshot_must_reconcile_with_its_receipt(bound_book):
    _,conn,principal,directory,sha=bound_book
    receipt=ledger.submit(conn,principal,'a',batch((conn,principal,directory,sha),[],shares=100,cash='10000'),directory)
    receipt['after']['cash']='9999'
    conn.execute('DROP TRIGGER account_batches_no_update')
    conn.execute('UPDATE account_batches SET receipt=? WHERE id=?',(gate.canonical(receipt),receipt['receipt_id']))
    with pytest.raises(account_input.AccountInputError,match='未与回执资金股数对平'): source(bound_book)


def test_scoped_analysis_append_changes_source_without_account_version(bound_book):
    before=source(bound_book)
    _,conn,principal,directory,sha=bound_book
    change=request((conn,principal,directory,sha),[open_alert()])
    cycle_analysis.update(conn,principal,'a','legacy:1',change,directory)
    after=source(bound_book)
    assert after['account_version']==before['account_version']==0
    assert after['last_analysis_id']>before['last_analysis_id']
    assert account_input.watermarks(conn)!=account_input.source_watermarks(before)
    assert account_input.watermarks(conn)==account_input.source_watermarks(after)


@pytest.mark.parametrize('kind',['observation','batch'])
def test_explicit_valuation_time_survives_verified_source_read(bound_book,kind):
    _,conn,principal,directory,sha=bound_book
    stamp='2026-11-01T15:00:00+08:00'
    if kind=='observation':
        ledger.observe(conn,principal,'a',ledger.Observation(observed_at='2026-11-01T16:00:00+08:00',
            total_assets='11200',portfolio_value_as_of=stamp),directory,sha)
    else:
        value=batch((conn,principal,directory,sha),[],shares=100,cash='10000').model_dump(mode='json')
        value['snapshot']['portfolio_value_as_of']=stamp
        assert ledger.submit(conn,principal,'a',ledger.Batch.model_validate(value),directory)['status']=='posted'
    selected=source(bound_book)
    assert selected['asset']['portfolio_value_as_of']==stamp
    assert selected['asset']['source']=='account_'+kind
    account_input.validate_source(selected)


def test_asset_cannot_claim_valuation_after_recording(bound_book):
    observe(bound_book)
    saved=source(bound_book)
    saved['asset']['portfolio_value_as_of']='2099-01-01T15:00:00+08:00'
    with pytest.raises(account_input.AccountInputError,match='晚于记录'):account_input.validate_source(saved)


def test_watermarks_match_read_across_mixed_timezone_offsets(bound_book, monkeypatch):
    conn = bound_book[1]
    monkeypatch.setattr(db, 'now', lambda: '2026-11-01T10:00:00+00:00')
    later = observe(bound_book, '11200')
    monkeypatch.setattr(db, 'now', lambda: '2026-11-01T12:00:00+08:00')
    observe(bound_book, '12300')
    saved = source(bound_book)
    assert saved['asset']['record_id'] == later['observation_id']
    assert saved['asset']['portfolio_value'] == '11200'
    assert account_input.watermarks(conn) == account_input.source_watermarks(saved)
