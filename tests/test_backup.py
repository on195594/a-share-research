"""Captured research records plus invented account/storage fixtures; never production data."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
import stat

import pytest

from a_share_research import backup, db, sources
from a_share_research.account import evidence, ledger
from support.backup import PDF, SHA, database_rows
from support.reports import MATERIAL, report


def create(source, tmp_path):
    target = tmp_path / 'bundle'
    manifest = backup.create(source[0] / 'app.db', target)
    return target, manifest


def test_backup_restore_preserve_every_row_sequences_and_private_permissions(backup_source, tmp_path):
    source = backup_source
    database = source[0] / 'app.db'
    before = database_rows(database)
    bundle, manifest = create(source, tmp_path)
    assert manifest['format'] == 'ashare-backup-v1'
    assert manifest['required']['account_evidence'] == [source[3]]
    assert json.loads((bundle / 'manifest.json').read_text()) == manifest
    assert manifest['user_version'] == before['__user_version__']
    assert database_rows(bundle / 'app.db') == before
    original_bundle = {str(p.relative_to(bundle)): p.read_bytes() for p in bundle.rglob('*') if p.is_file()}
    assert backup.verify(bundle)
    assert {str(p.relative_to(bundle)): p.read_bytes() for p in bundle.rglob('*') if p.is_file()} == original_bundle
    restored = tmp_path / 'restored'
    assert backup.restore(bundle, restored)
    assert {str(p.relative_to(bundle)): p.read_bytes() for p in bundle.rglob('*') if p.is_file()} == original_bundle
    assert database_rows(restored / 'app.db') == before == database_rows(database)
    assert evidence.verify(restored / 'account-evidence', source[3]) is True
    assert (restored / 'account-evidence' / source[3]).read_bytes() == (source[0] / 'account-evidence' / source[3]).read_bytes()
    for root in (bundle, restored):
        assert stat.S_IMODE(root.stat().st_mode) == 0o700
        for path in root.rglob('*'):
            assert stat.S_IMODE(path.stat().st_mode) == (0o700 if path.is_dir() else 0o600)
    for name, metadata in manifest['files'].items():
        content = (bundle / name).read_bytes()
        assert metadata == dict(sha256=hashlib.sha256(content).hexdigest(), size=len(content))


@pytest.mark.parametrize('damage', ['missing', 'tampered'])
def test_committed_account_evidence_must_exist_and_match_hash(backup_source, tmp_path, damage):
    source = backup_source
    path = source[0] / 'account-evidence' / source[3]
    if damage == 'missing':
        path.unlink()
    else:
        path.write_bytes(b'Tampered invented evidence')
    target = tmp_path / 'bundle'
    with pytest.raises(backup.BackupError):
        backup.create(source[0] / 'app.db', target)
    assert not target.exists()


def test_failed_request_with_unknown_evidence_does_not_block_backup(backup_source, tmp_path):
    source = backup_source
    directory, conn, principal, _, _ = source
    rejected = ledger.submit(conn, principal, 'structural', ledger.Batch(expected_version=0,
        events=[], evidence_hashes=['0' * 64], snapshot=dict(positions={}, cash='10000', market_values={}, total_assets='10000')),
        directory / 'account-evidence')
    assert rejected['status'] == 'missing_material'
    bundle, manifest = create(source, tmp_path)
    assert '0' * 64 not in manifest['required']['account_evidence']
    assert backup.verify(bundle)
    assert database_rows(bundle / 'app.db') == database_rows(directory / 'app.db')


@pytest.mark.parametrize('operation', ['create', 'restore'])
def test_existing_destination_is_never_overwritten(backup_source, tmp_path, operation):
    source = backup_source
    target = tmp_path / 'existing'
    target.mkdir()
    marker = target / 'keep'
    marker.write_bytes(b'Existing unrelated data')
    if operation == 'create':
        action = lambda: backup.create(source[0] / 'app.db', target)
    else:
        bundle, _ = create(source, tmp_path)
        action = lambda: backup.restore(bundle, target)
    with pytest.raises(backup.BackupError):
        action()
    assert marker.read_bytes() == b'Existing unrelated data'
    assert list(target.iterdir()) == [marker]


@pytest.mark.parametrize('damage', ['extra', 'missing', 'tampered', 'symlink', 'traversal'])
def test_verify_rejects_unsafe_or_incomplete_bundle_without_restore_output(backup_source, tmp_path, damage):
    source = backup_source
    bundle, manifest = create(source, tmp_path)
    name = 'account-evidence/' + source[3]
    if damage == 'extra':
        (bundle / 'unlisted').write_bytes(b'Unexpected bytes')
    elif damage == 'missing':
        (bundle / name).unlink()
    elif damage == 'tampered':
        (bundle / name).write_bytes(b'Changed evidence')
    elif damage == 'symlink':
        (bundle / name).unlink()
        (bundle / name).symlink_to(source[0] / name)
    else:
        manifest['files']['../outside'] = manifest['files'][name]
        (bundle / 'manifest.json').write_text(json.dumps(manifest))
    with pytest.raises(backup.BackupError):
        backup.verify(bundle)
    restored = tmp_path / 'restored'
    with pytest.raises(backup.BackupError):
        backup.restore(bundle, restored)
    assert not restored.exists()


def test_manifest_cannot_omit_required_evidence_even_when_file_list_is_consistent(backup_source, tmp_path):
    source = backup_source
    bundle, manifest = create(source, tmp_path)
    name = 'account-evidence/' + source[3]
    (bundle / name).unlink()
    del manifest['files'][name]
    manifest['required']['account_evidence'] = []
    (bundle / 'manifest.json').write_text(json.dumps(manifest))
    with pytest.raises(backup.BackupError):
        backup.verify(bundle)


def test_source_symlink_evidence_is_not_followed(backup_source, tmp_path):
    source = backup_source
    name = source[0] / 'account-evidence' / source[3]
    elsewhere = tmp_path / 'original-evidence'
    name.rename(elsewhere)
    name.symlink_to(elsewhere)
    with pytest.raises(backup.BackupError):
        backup.create(source[0] / 'app.db', tmp_path / 'bundle')
    assert not (tmp_path / 'bundle').exists()


def attach_storage_pdf(source):
    """Real 工业富联 PDF bytes with a storage-only report record, never linked to the 茅台 research."""
    from a_share_research import model_profile
    directory, conn, *_ = source
    pdf_dir = directory / 'pdf'
    pdf_dir.mkdir(mode=0o700, exist_ok=True)
    path = pdf_dir / (SHA + '.pdf')
    path.write_bytes(PDF.read_bytes())
    path.chmod(0o600)
    run = db.create_run(conn, '601138.SH', status='done')
    db.save_report(conn, run, '601138.SH', '工业富联', '2026-09-30', True, None, {
        'schema_version': 3,
        'code': '601138.SH',
        'name': '工业富联',
        'period': '2026-09-30',
        'judgment': model_profile.judgment_identity(),
        'document': {'code': '601138.SH', 'title': '真实回购公告PDF；结构存储边界用例，不是研究结论', 'sha256': SHA},
    })
    return path


def test_required_real_pdf_bytes_roundtrip_and_cache_is_excluded(backup_source, tmp_path):
    source = backup_source
    pdf = attach_storage_pdf(source)
    pdf.with_suffix('.layout.json').write_text('{"storage_fixture":"disposable extraction cache"}')
    bundle, manifest = create(source, tmp_path)
    assert manifest['required']['pdf'] == [SHA]
    assert (bundle / 'pdf' / pdf.name).read_bytes() == PDF.read_bytes()
    assert not (bundle / 'pdf' / pdf.with_suffix('.layout.json').name).exists()
    restored = tmp_path / 'restored'
    backup.restore(bundle, restored)
    assert (restored / 'pdf' / pdf.name).read_bytes() == PDF.read_bytes()
    # A bundle shares the original's storage; replacing the live file leaves it whole, and a restored copy is separate.
    assert (bundle / 'pdf' / pdf.name).samefile(pdf)
    assert not (restored / 'pdf' / pdf.name).samefile(pdf)
    sources._write_atomic(pdf, b'replaced')
    assert backup.verify(bundle)['ok']


@pytest.mark.parametrize('damage', ['missing', 'tampered'])
def test_required_pdf_missing_or_corrupt_refuses_bundle(backup_source, tmp_path, damage):
    source = backup_source
    path = attach_storage_pdf(source)
    if damage == 'missing':
        path.unlink()
    else:
        path.write_bytes(b'Corrupt storage boundary bytes, not a PDF')
    with pytest.raises(backup.BackupError):
        backup.create(source[0] / 'app.db', tmp_path / 'bundle')
    assert not (tmp_path / 'bundle').exists()


def test_source_commit_after_snapshot_does_not_change_backup_rows_or_required_references(backup_source, tmp_path, monkeypatch):
    source = backup_source
    directory, conn, principal, original_sha, _ = source
    before = database_rows(directory / 'app.db')
    copy = backup._copy
    committed = []
    def concurrent_copy(path, target=None):
        if Path(path).name == 'app.db' and not committed:
            sha = evidence.store(directory / 'account-evidence', b'Invented concurrent deposit evidence')
            result = ledger.submit(conn, principal, 'structural', ledger.Batch(expected_version=0,
                evidence_hashes=[sha], events=[dict(kind='deposit', cash='10', occurred_at='2026-11-02T10:00:00+08:00')],
                snapshot=dict(positions={}, cash='10010', market_values={}, total_assets='10010')), directory / 'account-evidence')
            assert result['status'] == 'posted'
            committed.append(sha)
        return copy(path, target)
    monkeypatch.setattr(backup, '_copy', concurrent_copy)
    bundle, manifest = create(source, tmp_path)
    assert committed
    assert database_rows(bundle / 'app.db') == before
    assert database_rows(directory / 'app.db') != before
    assert manifest['required']['account_evidence'] == [original_sha]
    assert backup.verify(bundle)['ok']


def test_restore_copy_failure_cleans_only_its_new_destination(backup_source, tmp_path, monkeypatch):
    source = backup_source
    bundle, _ = create(source, tmp_path)
    original = {str(p.relative_to(bundle)): p.read_bytes() for p in bundle.rglob('*') if p.is_file()}
    target = tmp_path / 'restored'
    copy = backup._copy
    def failed_copy(path, output=None):
        if output is not None and Path(output).name == source[3]:
            raise backup.BackupError('Injected structural copy failure')
        return copy(path, output)
    monkeypatch.setattr(backup, '_copy', failed_copy)
    with pytest.raises(backup.BackupError, match='Injected'):
        backup.restore(bundle, target)
    assert not target.exists()
    assert {str(p.relative_to(bundle)): p.read_bytes() for p in bundle.rglob('*') if p.is_file()} == original


def test_verify_checks_domain_integrity_even_when_database_file_hash_is_recomputed(backup_source, tmp_path):
    from datetime import datetime
    from decimal import Decimal
    from a_share_research import capital_recommendations as cap_rec
    from a_share_research.policy import registry
    from support.policy import scoped_parameters as risk_policy

    source = backup_source
    _, src_conn, principal, _, _ = source
    manifest = registry.register(src_conn, risk_policy(max_position_risk_pct=6, max_portfolio_risk_pct=18)
                                 | dict(drawdown_halt_amount=15000, slippage_bps=10))
    active = registry.activate(src_conn, manifest['identity'], expected_id=0, request_id='backup-domain-policy',
                               reason='backup domain integrity test')
    snapshot = cap_rec.Snapshot(
        as_of=datetime.fromisoformat('2026-11-12T15:00:00+08:00'), account_scope='backup-domain-scope',
        cash=Decimal('10000'), total_assets=Decimal('10000'), holdings={},
        candidate_closes={'601899': Decimal('18.20')}, ready_codes=('601899',),
        pool_high_water=Decimal('10000'), pool_drawdown=Decimal('0'),
        identity=manifest['identity'], activation_id=active['id'],
        evidence_refs={'report_ids': [], 'monitor_evaluation_ids': []})
    cap_rec.save(src_conn, request_id=cap_rec.task_key('backup-domain-scope', '2026-11-12'),
                 created_by=principal.key_id, snapshot=snapshot,
                 proposal=dict(decision='keep', holdings={}, changes=[], keep_reason='现金等待'),
                 ruling=dict(legs=[], reductions={}, cash_after=10000.0, total_stop_risk_pct=0.0),
                 candidate_codes=snapshot.candidate_closes, close_day='2026-11-12')

    bundle, manifest_doc = create(source, tmp_path)
    database = bundle / 'app.db'
    with sqlite3.connect(database) as conn:
        conn.executescript(
            "DROP TRIGGER capital_recommendations_no_update;"
            "UPDATE capital_recommendations SET ruling = replace(ruling, '10000.0', '10001.0')"
        )
    content = database.read_bytes()
    manifest_doc['files']['app.db'] = dict(sha256=hashlib.sha256(content).hexdigest(), size=len(content))
    (bundle / 'manifest.json').write_text(json.dumps(manifest_doc))
    with pytest.raises(backup.BackupError, match='完整性'):
        backup.verify(bundle)


def test_wal_mode_bundle_is_rejected_without_creating_or_modifying_files(backup_source, tmp_path):
    source = backup_source
    bundle, manifest = create(source, tmp_path)
    database = bundle / 'app.db'
    conn = sqlite3.connect(database)
    try:
        assert conn.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
    finally:
        conn.close()
    content = database.read_bytes()
    manifest['files']['app.db'] = dict(sha256=hashlib.sha256(content).hexdigest(), size=len(content))
    (bundle / 'manifest.json').write_text(json.dumps(manifest))
    before = {str(p.relative_to(bundle)): p.read_bytes() for p in bundle.rglob('*') if p.is_file()}
    with pytest.raises(backup.BackupError):
        backup.verify(bundle)
    assert {str(p.relative_to(bundle)): p.read_bytes() for p in bundle.rglob('*') if p.is_file()} == before


def _put_ref(conn, table, column, value, *, raw=False):
    conn.execute(f'INSERT INTO {table} ({column}) VALUES (?)', (value if raw else json.dumps(value),))


@pytest.fixture
def ref_conn():
    conn = sqlite3.connect(':memory:')
    # Exercise reference extraction independently of unrelated column and foreign-key validation.
    for table, fields in {
        'runs': 'material TEXT', 'reports': 'body TEXT', 'account_books': 'opening_evidence TEXT, cost_evidence TEXT',
        'account_observations': 'evidence TEXT',
        'account_batches': 'status TEXT, request TEXT',
        'account_analysis_history': 'evidence_hashes TEXT',
    }.items():
        conn.execute(f'CREATE TABLE {table} ({fields})')
    yield conn
    conn.close()


def test_empty_reference_tables(ref_conn):
    assert backup.required(ref_conn)=={'account_evidence': [], 'pdf': []}


def test_backup_restores_observation_evidence_and_requires_its_reference(backup_source, tmp_path):
    source = backup_source
    directory, conn, principal, opening_sha, _ = source
    evidence_dir = directory / 'account-evidence'
    sha = evidence.store(evidence_dir, PDF.read_bytes())
    observation = ledger.Observation(observed_at='2026-11-02T15:00:00+08:00', cash='10000')
    assert ledger.observe(conn, principal, 'structural', observation, evidence_dir, sha)['status'] == 'observed'
    bundle = tmp_path / 'bundle'
    manifest = backup.create(directory / 'app.db', bundle)
    (evidence_dir / sha).unlink()
    with pytest.raises(backup.BackupError, match='缺少.*account_evidence'):
        backup.create(directory / 'app.db', tmp_path / 'incomplete')
    assert manifest['required']['account_evidence'] == sorted([opening_sha, sha])

    restored = tmp_path / 'restored'
    backup.restore(bundle, restored)
    assert evidence.verify(restored / 'account-evidence', sha) is True
    assert (restored / 'account-evidence' / sha).read_bytes() == PDF.read_bytes()
    manifest['required']['account_evidence'] = [opening_sha]
    (bundle / 'manifest.json').write_text(json.dumps(manifest))
    with pytest.raises(backup.BackupError, match='证据引用与清单不一致'):
        backup.verify(bundle)
    manifest['required']['account_evidence'] = sorted([opening_sha, sha])
    del manifest['files']['account-evidence/' + sha]
    (bundle / 'account-evidence' / sha).unlink()
    (bundle / 'manifest.json').write_text(json.dumps(manifest))
    with pytest.raises(backup.BackupError, match='缺少.*account_evidence'):
        backup.verify(bundle)


@pytest.mark.parametrize('row_factory', [None, sqlite3.Row], ids=['tuple', 'Row'])
def test_all_committed_account_reference_locations_and_failed_batch_exclusion(ref_conn, row_factory):
    ref_conn.row_factory = row_factory
    for index,(table,column,is_list) in enumerate((
        ('account_books','opening_evidence',False),
        ('account_observations','evidence',False),
        ('account_analysis_history','evidence_hashes',True),
    ),start=1):
        sha=str(index)*64
        _put_ref(ref_conn,table,column,[sha,sha] if is_list else sha,raw=not is_list)
    ref_conn.execute('UPDATE account_books SET cost_evidence=?',(json.dumps(['4'*64]),))
    ref_conn.executemany('INSERT INTO account_batches VALUES (?,?)',[
        ('posted',json.dumps({'evidence_hashes':['5'*64,'1'*64]})),
        ('rejected','{invalid JSON'),
        ('pending',json.dumps({'evidence_hashes':['../missing']})),
    ])
    assert backup.required(ref_conn)=={'account_evidence':[str(i)*64 for i in range(1,6)],'pdf':[]}


def test_captured_material_and_report_without_pdf_hash_do_not_guess(ref_conn):
    _put_ref(ref_conn,'runs','material',MATERIAL.snapshot())
    _put_ref(ref_conn,'reports','body',report(document=MATERIAL.doc.info()))
    assert backup.required(ref_conn)['pdf']==[]


def test_legacy_missing_pdf_hash_and_uncollected_material_are_skipped(ref_conn):
    snapshot=deepcopy(MATERIAL.snapshot())
    del snapshot['data']['doc']['sha256']
    snapshot['data']['extra']={'catalog':{'D9':{'sha256':'a'*64}}}
    _put_ref(ref_conn,'runs','material',snapshot)
    _put_ref(ref_conn,'runs','material',None,raw=True)
    _put_ref(ref_conn,'reports','body',{'document':{'title':'legacy'},'sources':{'D1':{'document':{}}}})
    assert backup.required(ref_conn)['pdf']==[]


@pytest.mark.parametrize("page", [None, 2])
def test_backup_rejects_memo_references_without_a_held_page(ref_conn, page):
    cite = {"source": "D2", "quote": "归母净利润"}
    if page is not None:
        cite["page"] = page
    _put_ref(ref_conn, "reports", "body", {
        "schema_version": 3, "sources": {"D2": {"document": {"sha256": "f"*64}, "pages": [1]}},
        "evidence_index": [{"section": "body", "text": "已核查", "cites": [cite]}],
    })
    with pytest.raises(ValueError, match="页码|missing disclosure"):
        backup.required(ref_conn)


def test_explicit_pdf_hash_variants_cover_all_actual_document_paths(ref_conn):
    # Only reports.body PDF hashes are required; runs.material snapshots are ignored.
    snapshot=deepcopy(MATERIAL.snapshot())
    snapshot['data']['doc']['sha256']='a'*64
    snapshot['data']['extra']={'sources':{'D1':{'document':dict(MATERIAL.doc.info(),sha256='b'*64),'pages':{'9':'excerpt'}}}}
    _put_ref(ref_conn,'runs','material',snapshot)
    _put_ref(ref_conn,'reports','body',report(document=dict(MATERIAL.doc.info(),sha256='e'*64),
        sources={'D2':{'document':dict(MATERIAL.doc.info(),sha256='f'*64),'pages':[9]}},
        sha256='0'*64))
    assert backup.required(ref_conn)=={'account_evidence':[],'pdf':[c*64 for c in 'ef']}


@pytest.mark.parametrize('value',['not a hash','../outside','A'*64,None,123])
@pytest.mark.parametrize('primary',[True,False])
def test_nonempty_illegal_pdf_hash_fails_closed(ref_conn,value,primary):
    source={'document':{'sha256':value}}
    _put_ref(ref_conn,'reports','body',source if primary else {'sources':{'D1':source}})
    with pytest.raises(ValueError,match='SHA256'):
        backup.required(ref_conn)


@pytest.mark.parametrize('table,column,value',[
    ('account_books','opening_evidence','../outside'),
    ('account_analysis_history','evidence_hashes','{}'),
    ('account_observations','evidence','not a hash'),
    ('reports','body','null'),
    ('reports','body','{"unused":NaN}'),
    ('reports','body','{"sources":{"D1":[]}}'),
    ('reports','body','{"sources":[]}'),
])
def test_corrupt_committed_references_are_rejected(ref_conn,table,column,value):
    _put_ref(ref_conn,table,column,value,raw=True)
    with pytest.raises(ValueError):
        backup.required(ref_conn)


def test_corrupt_cost_opening_evidence_is_rejected(ref_conn):
    ref_conn.execute('INSERT INTO account_books VALUES (?,?)', (SHA, '{broken'))
    with pytest.raises(ValueError, match='account_books.cost_evidence'):
        backup.required(ref_conn)


@pytest.mark.parametrize('body',[
    {'document':None,'sources':None},
    {'sources':{'D1':{}}},
    {'sources':{'D1':{'document':None}}},
])
def test_unrecorded_document_identity_keeps_existing_source_registry_contract(ref_conn,body):
    from a_share_research.evidence import source_registry
    source_registry(body.get('document'),sources=body.get('sources'))
    _put_ref(ref_conn,'reports','body',body)
    assert backup.required(ref_conn)['pdf']==[]


@pytest.mark.parametrize('payload',['{broken','{}','{"evidence_hashes":["bad"]}'])
def test_posted_batch_cannot_hide_invalid_evidence(ref_conn,payload):
    ref_conn.execute('INSERT INTO account_batches VALUES (?,?)',('posted',payload))
    with pytest.raises(ValueError):
        backup.required(ref_conn)


def test_prestop_staged_originals_merges_delta_and_passes_untrusted_verify(backup_source, tmp_path):
    source = backup_source
    directory, conn, principal, sha, _ = source
    pdf = attach_storage_pdf(source)
    staging = tmp_path / 'staging'
    staged_files = backup.stage_originals(directory, staging)
    assert f'pdf/{pdf.name}' in staged_files
    assert f'account-evidence/{sha}' in staged_files

    # Add a new original AFTER pre-stop staging (delta during shutdown drain window).
    delta_bytes = b'Invented post-staging deposit evidence'
    delta_sha = evidence.store(directory / 'account-evidence', delta_bytes)
    result = ledger.submit(
        conn, principal, 'structural',
        ledger.Batch(expected_version=0, evidence_hashes=[delta_sha],
                     events=[dict(kind='deposit', cash='50', occurred_at='2026-11-03T10:00:00+08:00')],
                     snapshot=dict(positions={}, cash='10050', market_values={}, total_assets='10050')),
        directory / 'account-evidence',
    )
    assert result['status'] == 'posted'

    bundle = tmp_path / 'bundle'
    manifest = backup.create(directory / 'app.db', bundle, staged_dir=staging, staged_files=staged_files)
    assert f'account-evidence/{delta_sha}' in manifest['files']
    assert f'pdf/{pdf.name}' in manifest['files']
    assert backup.verify(bundle)['ok'] is True


def test_sessions_directory_is_excluded_from_backup_and_ignored_by_integrity(backup_source, tmp_path):
    from a_share_research import integrity

    directory = backup_source[0]
    sessions = directory / 'sessions'
    sessions.mkdir(mode=0o700)
    transcript = sessions / 'run-1-author.jsonl'
    transcript.write_text('{"type":"session","version":3,"id":"abc"}\n', encoding='utf-8')
    transcript.chmod(0o600)

    bundle, manifest = create(backup_source, tmp_path)
    assert not (bundle / 'sessions').exists()
    assert not any(key.startswith('sessions/') for key in manifest['files'])
    assert backup.verify(bundle)['ok'] is True
    problems, _ = integrity.check(directory / 'app.db', directory / 'pdf')
    assert problems == []
