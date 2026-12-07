"""Derivation-time binding, atomic publishing and the read-only integrity check.

Inputs are a real cninfo PDF (工业富联 2026-045 buyback announcement) and the captured
贵州茅台 excerpts; corruption is injected by editing bytes or rows, never by mocking.
"""

from copy import deepcopy
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from a_share_research import db, integrity, price, sources
from a_share_research.evidence import material_hash
from a_share_research.material import Material
from a_share_research.model_profile import judgment_identity
from a_share_research.research import publish
from support.backup import PDF, SHA, research_db
from support.continuation import BODY, RECORDS
from support.market_replay import PRICE_DATA as PRICES
from support.reports import MATERIAL


def stored(tmp_path: Path) -> Path:
    return sources.store_pdf(tmp_path, PDF.read_bytes(), SHA)


def pair(pdf: Path) -> tuple:
    return tuple(sources._pages(pdf, SHA, mode) for mode in ("-layout", "-raw"))


def test_pdf_text_cache_is_reused_and_one_missing_mode_is_rebuilt(tmp_path):
    serial = stored(tmp_path / "serial")
    expected = pair(serial)
    parallel = stored(tmp_path / "second")
    assert pair(parallel) == expected
    for suffix in (".layout.json", ".raw.json"):
        assert parallel.with_suffix(suffix).read_bytes() == serial.with_suffix(suffix).read_bytes()
    stamps = [parallel.with_suffix(s).stat().st_mtime_ns for s in (".layout.json", ".raw.json")]
    assert pair(parallel) == expected
    assert stamps == [parallel.with_suffix(s).stat().st_mtime_ns for s in (".layout.json", ".raw.json")]
    parallel.with_suffix(".raw.json").unlink()
    assert pair(parallel) == expected
    assert parallel.with_suffix(".layout.json").stat().st_mtime_ns == stamps[0]


def test_page_text_cache_is_reused_only_for_the_same_pdf_and_extractor(tmp_path):
    pdf = stored(tmp_path)
    pages = sources._pages(pdf, SHA, "-layout")
    assert "实际回购金额            100,000.52万元" in pages[0]
    cache = pdf.with_suffix(".layout.json")
    identity = {"pdf_sha256": SHA, "extractor": sources.extractor(), "mode": "-layout"}
    assert json.loads(cache.read_text(encoding="utf-8")) == identity | {
        "pages_sha256": sources._pages_hash(pages), "pages": pages}

    def cached(**fields) -> dict:
        return identity | {"pages_sha256": sources._pages_hash(["cached"]), "pages": ["cached"]} | fields

    cache.write_text(json.dumps(cached()), encoding="utf-8")
    assert sources._pages(pdf, SHA, "-layout") == ["cached"]
    one_digit = [pages[0].replace("100,000.52万元", "100,000.53万元"), *pages[1:]]
    for stale in (cached(extractor="pdftotext version 0.1"), cached(pdf_sha256="0" * 64),
                  identity | {"pages_sha256": sources._pages_hash(pages), "pages": one_digit},
                  ["cached"]):  # the unbound list format written before this check existed
        cache.write_text(json.dumps(stale, ensure_ascii=False), encoding="utf-8")
        assert sources._pages(pdf, SHA, "-layout") == pages
    intact = cache.read_bytes()
    for damaged in (intact[:len(intact) // 2], intact[:intact.index("回".encode()) + 1]):  # cut mid-write / mid-character
        cache.write_bytes(damaged)
        assert sources._pages(pdf, SHA, "-layout") == pages


def test_stored_pdf_that_no_longer_matches_is_replaced_not_reused(tmp_path):
    pdf = stored(tmp_path)
    damaged = bytearray(PDF.read_bytes())
    damaged[len(damaged) // 2] ^= 0xFF
    pdf.write_bytes(bytes(damaged))
    assert sources.store_pdf(tmp_path, PDF.read_bytes(), SHA) == pdf
    assert pdf.read_bytes() == PDF.read_bytes()


def test_invalid_final_body_never_finishes_a_run(tmp_path):
    from pydantic import ValidationError

    conn, run_id = research_db(tmp_path)
    with pytest.raises(ValidationError, match="undeclared_program_field"):
        publish(conn, run_id, MATERIAL, MATERIAL.doc.period, True, "需要谨慎",
                {"code": MATERIAL.code, "name": MATERIAL.name, "period": MATERIAL.doc.period,
                 "undeclared_program_field": True}, judgment=judgment_identity())
    assert conn.execute("SELECT count(*) FROM reports").fetchone()[0] == 0
    assert conn.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()[0] == "running"


def test_report_and_run_status_commit_together(tmp_path):
    conn, run_id = research_db(tmp_path)
    conn.execute("CREATE TRIGGER fail_finish BEFORE UPDATE OF status ON runs"
                 " BEGIN SELECT RAISE(ABORT, 'injected failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="injected failure"):
        publish(conn, run_id, MATERIAL, "2025-12-31", True, "值得继续研究", {"code": MATERIAL.code, "name": MATERIAL.name, "period": MATERIAL.doc.period},
                judgment=judgment_identity())
    assert conn.execute("SELECT COUNT(*) FROM reports").fetchone()[0] == 0
    assert conn.execute("SELECT status FROM runs WHERE id = ?", (run_id,)).fetchone()[0] == "running"
    conn.execute("DROP TRIGGER fail_finish")
    publish(conn, run_id, MATERIAL, "2025-12-31", True, "值得继续研究", {"code": MATERIAL.code, "name": MATERIAL.name, "period": MATERIAL.doc.period},
            judgment=judgment_identity())
    assert conn.execute("SELECT status FROM runs WHERE id = ?", (run_id,)).fetchone()[0] == "done"


def test_integrity_check_lists_each_injected_corruption_and_writes_nothing(tmp_path):
    conn, run_id = research_db(tmp_path)
    material_sha = MATERIAL.snapshot()["sha256"]
    publish(conn, run_id, MATERIAL, "2025-12-31", True, "值得继续研究",
            {"code": MATERIAL.code, "name": MATERIAL.name, "period": MATERIAL.doc.period, "material_sha256": material_sha},
            judgment=judgment_identity())
    pdf_dir = tmp_path / "pdf"
    stored(pdf_dir)
    conn.close()
    assert integrity.check(tmp_path / "app.db", pdf_dir) == (
        [], {"runs_with_material": 1, "calls": 0, "reports": 1, "reports_without_hash": 0, "pdfs": 1,
             "account_evidence": 0, "dangling_parent_reports": [], "orphan_batch_runs": []})

    conn = sqlite3.connect(tmp_path / "app.db", isolation_level=None)
    conn.execute("UPDATE reports SET body = replace(body, '600519', '600518')")
    conn.execute("UPDATE runs SET material = replace(material, '销售费用变动', '销售费用变化')")
    second = db.create_run(conn, MATERIAL.code)
    snapshot = MATERIAL.snapshot()
    conn.execute("UPDATE runs SET material = ?, identity = ? WHERE id = ?",
                 (json.dumps(snapshot, ensure_ascii=False), json.dumps({"material_sha256": "0" * 64}), second))
    conn.close()
    pdf = pdf_dir / f"{SHA}.pdf"
    pdf.write_bytes(pdf.read_bytes()[:-1])
    before = (tmp_path / "app.db").read_bytes()

    problems, counts = integrity.check(tmp_path / "app.db", pdf_dir)
    assert problems == [
        f"任务 {run_id}：材料快照内容与其哈希不符",
        f"任务 {second}：运行身份记录的材料哈希与快照不符",
        "报告 1：正文与写入时的哈希不符",
        f"PDF {SHA}.pdf：内容与文件名哈希不符（下次取用时会重新下载覆盖）",
    ]
    assert counts["runs_with_material"] == 2
    assert (tmp_path / "app.db").read_bytes() == before


def test_legacy_diagnostic_metadata_survives_snapshot_reading_and_integrity(tmp_path):
    from copy import deepcopy
    from a_share_research.material import Material, ResearchError

    conn, run_id = research_db(tmp_path)
    snapshot = deepcopy(MATERIAL.snapshot())
    # Compatibility variant of captured evidence, not a captured production diagnostic snapshot.
    snapshot['version'] = 2
    snapshot['data'].setdefault('extra', {}).update({
        'experimental_method': {'text': '历史方法元数据'},
        'evolution_start_sha256': snapshot['sha256'], 'method_catalog': []})
    snapshot['sha256'] = material_hash(snapshot['data'])
    conn.execute("UPDATE runs SET kind='diagnostic',identity=? WHERE id=?",
                 (json.dumps({'evolution': {'phase': 'rejected'}}), run_id))
    db.save_material(conn, run_id, snapshot)
    restored = Material.from_snapshot(json.loads(json.dumps(snapshot)))
    assert restored.extra == snapshot['data']['extra']
    assert restored.snapshot()['sha256'] == snapshot['sha256']
    conn.close()
    assert integrity.check(tmp_path / 'app.db', tmp_path / 'pdf')[0] == []
    # Tampering with an opaque legacy key still invalidates the complete snapshot hash.
    snapshot['data']['extra']['experimental_method']['text'] += '篡改'
    with pytest.raises(ResearchError, match='材料快照哈希不匹配'):
        Material.from_snapshot(snapshot)
    with db.migrate_database(tmp_path / 'app.db') as conn:
        conn.execute('UPDATE runs SET material=? WHERE id=?', (json.dumps(snapshot), run_id))
    assert integrity.check(tmp_path / 'app.db', tmp_path / 'pdf')[0] == [f'任务 {run_id}：材料快照内容与其哈希不符']


def test_report_pointing_at_another_material_snapshot_is_listed(tmp_path):
    conn, run_id = research_db(tmp_path)
    publish(conn, run_id, MATERIAL, "2025-12-31", False, None, {"code": MATERIAL.code, "name": MATERIAL.name, "period": MATERIAL.doc.period, "material_sha256": "f" * 64},
            judgment=judgment_identity())
    conn.close()
    problems, _ = integrity.check(tmp_path / "app.db", tmp_path / "pdf")
    assert problems == [f"报告 1：引用的材料快照与任务 {run_id} 记录不符"]


def test_database_without_the_body_hash_column_is_checked_read_only(tmp_path):
    conn = sqlite3.connect(tmp_path / "old.db")
    conn.executescript(db.SCHEMA.replace(
        ",\n    body_sha256 TEXT  -- sha256 of body as written; NULL for reports saved before it was recorded", ""))
    conn.execute("INSERT INTO runs (id, code, created_at) VALUES (1, '600519.SH', 'now')")
    conn.execute("INSERT INTO reports (run_id, code, period, passed, body, created_at)"
                 " VALUES (1, '600519.SH', '2025-12-31', 1, '{}', 'now')")
    conn.commit()
    conn.close()
    assert integrity.check(tmp_path / "old.db", tmp_path / "none") == (
        [], {"runs_with_material": 0, "calls": 0, "reports": 1, "reports_without_hash": 1, "pdfs": 0,
            "account_evidence": 0})


def test_price_reference_and_run_status_commit_together(tmp_path):
    conn = db.migrate_database(tmp_path / "app.db")
    run_id = db.create_run(conn, "600900.SH", kind="price", name="长江电力", status="running")
    body = price.compute(PRICES["stock"], PRICES["benchmark"]) | {"as_of": "2026-10-20", "expires": "2026-10-27"}
    conn.execute("CREATE TRIGGER fail_finish BEFORE UPDATE OF status ON runs"
                 " BEGIN SELECT RAISE(ABORT, 'injected failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="injected failure"):
        price.publish(conn, run_id, "600900.SH", "长江电力", body)
    assert conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0] == 0
    conn.execute("DROP TRIGGER fail_finish")
    price.publish(conn, run_id, "600900.SH", "长江电力", body)
    assert conn.execute("SELECT status FROM runs WHERE id = ?", (run_id,)).fetchone()[0] == "done"


def test_exploration_progress_keeps_the_identity_hash_in_step(tmp_path):
    # A worker killed mid-exploration leaves the last progress snapshot; that is not corruption.
    conn, run_id = research_db(tmp_path)
    progressed = MATERIAL.snapshot()
    progressed["data"]["market_date"] = "2026-10-21"
    progressed["sha256"] = material_hash(progressed["data"])
    db.save_material(conn, run_id, progressed)
    conn.close()
    assert integrity.check(tmp_path / "app.db", tmp_path / "pdf")[0] == []


def test_wrongly_typed_json_is_listed_and_the_check_carries_on(tmp_path):
    conn, run_id = research_db(tmp_path)
    publish(conn, run_id, MATERIAL, "2025-12-31", True, "值得继续研究", {"code": MATERIAL.code, "name": MATERIAL.name, "period": MATERIAL.doc.period},
            judgment=judgment_identity())
    second = db.create_run(conn, MATERIAL.code, status="running")
    publish(conn, second, MATERIAL, "2025-12-31", True, "值得继续研究", {"code": MATERIAL.code, "name": MATERIAL.name, "period": MATERIAL.doc.period},
            judgment=judgment_identity())
    conn.execute("UPDATE reports SET body = 'null' WHERE id = 1")
    conn.execute("UPDATE runs SET identity = '[]' WHERE id = ?", (run_id,))
    conn.close()
    stored(tmp_path / "pdf")
    problems, counts = integrity.check(tmp_path / "app.db", tmp_path / "pdf")
    assert problems == [f"任务 {run_id}：运行身份无法解析", "报告 1：正文与写入时的哈希不符",
                        "报告 1：正文不是 JSON 对象"]
    assert counts["reports"] == 2 and counts["pdfs"] == 1


def test_material_save_deduplicates_full_snapshot_but_repairs_identity_and_keeps_diagnostics(tmp_path):
    from copy import deepcopy
    conn, run_id = research_db(tmp_path)
    snapshot = deepcopy(MATERIAL.snapshot())
    before = conn.total_changes
    assert db.save_material(conn, run_id, snapshot) == snapshot['sha256']
    assert conn.total_changes == before
    # A matching body cannot hide stale run identity; preserve unrelated metadata while repairing it.
    db.update_run(conn, run_id, identity=json.dumps({'material_sha256': None, 'replay_of': 12}))
    before = conn.total_changes
    db.save_material(conn, run_id, snapshot)
    assert conn.total_changes == before + 2
    identity = json.loads(conn.execute('SELECT identity FROM runs WHERE id=?', (run_id,)).fetchone()[0])
    assert identity == {'material_sha256': snapshot['sha256'], 'replay_of': 12}
    # Diagnostic changes are part of the full snapshot even when financial evidence is unchanged.
    snapshot['data']['extra'] = {'stop_reasons': [{'stage': 'repair', 'reason': 'tool_limit'}]}
    snapshot['sha256'] = material_hash(snapshot['data'])
    before = conn.total_changes
    db.save_material(conn, run_id, snapshot)
    assert conn.total_changes == before + 2
    stored = json.loads(conn.execute('SELECT material FROM runs WHERE id=?', (run_id,)).fetchone()[0])
    assert stored == json.loads(json.dumps(snapshot))
    db.save_material(conn, run_id, snapshot)
    assert conn.total_changes == before + 2
    conn.close()


@pytest.mark.parametrize("column", ["replay_of", "coverage"])
def test_derived_column_mismatch_is_reported_read_only(tmp_path, column):
    conn = db.migrate_database(tmp_path / "app.db")
    record = next(record for record in RECORDS if record["report"]["id"] == 143)
    report = record["report"]
    run = db.create_run(conn, report["code"])
    db.update_run(conn, run, identity=json.dumps(record["run"]["identity"]))
    db.save_report(conn, run, report["code"], report["name"], report["period"], report["passed"],
                   report["verdict"], report["body"])
    assert integrity.check(tmp_path / "app.db", tmp_path / "pdf")[0] == []
    if column == "replay_of":
        conn.execute("UPDATE runs SET replay_of = NULL WHERE id = ?", (run,))
        expected = f"任务 {run}：replay_of 与运行身份 JSON 不一致"
    else:
        conn.execute("UPDATE reports SET coverage = NULL")
        expected = "报告 1：coverage 与正文重算不一致"
    conn.close()
    before = (tmp_path / "app.db").read_bytes()
    assert integrity.check(tmp_path / "app.db", tmp_path / "pdf")[0] == [expected]
    assert (tmp_path / "app.db").read_bytes() == before


def test_coverage_check_reports_all_mismatches_in_one_query(tmp_path):
    from support.continuation import load

    conn = db.migrate_database(tmp_path / "app.db")
    load(conn)
    conn.execute("UPDATE reports SET coverage = NULL")
    statements = []
    conn.set_trace_callback(statements.append)
    problems, _ = integrity._check_rows(conn)
    assert [p for p in problems if "coverage" in p] == [
        f"报告 {r['report']['id']}：coverage 与正文重算不一致"
        for r in sorted(RECORDS, key=lambda r: r['report']['id'])]
    assert len([s for s in statements if "json_each" in s]) == 1
    conn.close()


@pytest.mark.parametrize("mode", ["-layout", "-raw"])
def test_h_share_chinese_survives_and_pre_language_pack_cache_is_rebuilt(tmp_path, mode):
    # Real one-page China Shenhua H-share announcement; Adobe-GB1 needs poppler-data.
    payload = (PDF.parent / "601088-h-share-announcement.pdf").read_bytes()
    sha = hashlib.sha256(payload).hexdigest()
    assert sha == "7f6218e0159310515c3a7fb096b30cbcec82dcabecf4182713aac55fc938046e"
    pdf = sources.store_pdf(tmp_path, payload, sha)
    pages = sources._pages(pdf, sha, mode)
    assert len(pages) == 1 and "中國神華能源股份有限公司" in pages[0]
    cache = pdf.with_suffix(f".{mode.lstrip('-')}.json")
    saved = json.loads(cache.read_text())
    assert "; poppler-data " in saved["extractor"]
    saved["extractor"] = saved["extractor"].split("; poppler-data ")[0]
    cache.write_text(json.dumps(saved, ensure_ascii=False))
    assert sources._pages(pdf, sha, mode) == pages
    assert json.loads(cache.read_text())["extractor"] == sources.extractor()


@pytest.mark.parametrize("failure", ["missing", "empty", "unavailable"])
def test_extractor_requires_poppler_data(monkeypatch, failure):
    import subprocess

    run = subprocess.run

    def query(args, **kwargs):
        if args[0] == "dpkg-query":
            assert args == ["dpkg-query", "-W", "-f=${Version}", "poppler-data"]
            if failure == "missing":
                raise subprocess.CalledProcessError(1, args, stderr="no packages found matching poppler-data")
            if failure == "unavailable":
                raise FileNotFoundError("dpkg-query")
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        return run(args, **kwargs)

    # Inject only a package-query failure; PDF extraction and financial data stay real.
    sources.extractor.cache_clear()
    monkeypatch.setattr(sources.subprocess, "run", query)
    try:
        with pytest.raises(sources.SourceError, match="poppler-data"):
            sources.extractor()
    finally:
        sources.extractor.cache_clear()


def decision_store(backup_source):
    """Invented structural account (conftest) plus one capital decision through the real writers."""
    from datetime import datetime
    from decimal import Decimal

    from a_share_research import batches, capital_recommendations as cap_rec, gate, service
    from a_share_research.policy import registry
    from a_share_research.policy.v0.risk_budget import policy as risk_policy

    directory, conn, principal, sha, _ = backup_source
    manifest = registry.register(conn, risk_policy(6, 18) | dict(drawdown_halt_amount=15000, slippage_bps=10))
    active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='integrity-policy',
                               reason='integrity test')
    snapshot = cap_rec.Snapshot(
        as_of=datetime.fromisoformat('2026-11-12T15:00:00+08:00'), account_scope='structural-scope',
        cash=Decimal('10000'), total_assets=Decimal('10000'), holdings={},
        candidate_closes={'601899': Decimal('18.20')}, ready_codes=('601899',),
        pool_high_water=Decimal('10000'), pool_drawdown=Decimal('0'),
        identity=manifest['identity'], activation_id=active['id'],
        evidence_refs={'report_ids': [], 'monitor_evaluation_ids': []})
    request_id = service.capital_request_id('structural-scope', '2026-11-12')
    saved = cap_rec.save(conn, request_id=request_id, created_by=principal.key_id, snapshot=snapshot,
                         proposal=dict(decision='keep', holdings={}, changes=[], keep_reason='现金等待'),
                         ruling=dict(legs=[], reductions={}, cash_after=10000.0, total_stop_risk_pct=0.0),
                         candidate_codes=snapshot.candidate_closes)
    conn.execute("INSERT INTO capital_decision_tasks(request_id,created_by,created_at,status,recommendation_id,calls)"
                 " VALUES(?,?,?,'done',?,'[]')", (request_id, principal.key_id, db.now(), saved['id']))
    conn.execute('INSERT INTO capital_simulations(recommendation_id, account_id, state) VALUES (?,?,?)',
                 (saved['id'], 'structural', gate.canonical(dict(result=dict(legs=[], finished=False)))))
    conn.execute("INSERT INTO scheduled_runs(principal_key_id,job,slot,status,created_at,state,result)"
                 " VALUES(?,'monitor','2026-11-12','ready',?,'{}','{\"text\":\"ok\"}')", (principal.key_id, db.now()))
    batch = service.create_batch(conn, 'integrity-batch', created_at='2026-11-02T09:00:00+08:00')
    db.update_batch(conn, batch, s10=json.dumps(batches.NEW_RULE), coverage='{}')
    conn.close()
    return directory, sha, saved['id'], batch


TAMPER = {
    # One byte of the frozen ruling: 10000.0 -> 10001.0.
    'ruling': ("DROP TRIGGER capital_recommendations_no_update;"
               "UPDATE capital_recommendations SET ruling = replace(ruling, '10000.0', '10001.0')",
               '资金建议 {rec}：内容与写入时的哈希不符'),
    'batch_s10': ("UPDATE batches SET s10 = substr(s10, 2)", '批次 {batch}：s10 不是合法 JSON'),
    # SQLite evaluates the generated columns on write, so SQL can only store state of the wrong JSON shape.
    'simulation_state': ("UPDATE capital_simulations SET state = '[' || state || ']'",
                         '资金建议 {rec} 的模拟：state 不是 JSON 对象'),
    'evidence_missing': (None, '账户凭证 {sha}：原件缺失'),
    'evidence_altered': (None, '账户凭证 {sha}：凭证内容与哈希不符'),
    'evidence_symlink': (None, '账户凭证 {sha}：原件不可安全打开（符号链接或非常规文件）'),
}


@pytest.mark.parametrize('damage', TAMPER)
def test_decision_tables_batches_and_account_evidence_are_checked_read_only(backup_source, tmp_path, damage):
    directory, sha, rec, batch = decision_store(backup_source)
    database, evidence_dir = directory / 'app.db', directory / 'account-evidence'
    assert integrity.check(database, directory / 'pdf') == (
        [], {'runs_with_material': 1, 'calls': 0, 'reports': 0, 'reports_without_hash': 0, 'pdfs': 0,
             'account_evidence': 1, 'dangling_parent_reports': [], 'orphan_batch_runs': []})
    statement, expected = TAMPER[damage]
    original = evidence_dir / sha
    if statement:
        with sqlite3.connect(database) as conn:
            conn.executescript(statement)
    elif damage == 'evidence_missing':
        original.unlink()
    elif damage == 'evidence_altered':
        content = bytearray(original.read_bytes())
        content[0] ^= 0x01
        original.write_bytes(bytes(content))
    else:
        moved = tmp_path / 'outside'
        original.rename(moved)
        original.symlink_to(moved)
    def files():  # a WAL reader may update the shared-memory index; that is not a write to data
        return {path: (path.read_bytes() if path.is_file() and not path.is_symlink() else None)
                for path in directory.rglob('*') if path.name != 'app.db-shm'}

    before = files()
    problems, counts = integrity.check(database, directory / 'pdf')
    assert problems == [expected.format(rec=rec, batch=batch, sha=sha)]
    assert not any('INVENTED' in problem for problem in problems)  # evidence contents never echoed
    assert files() == before


def test_decision_links_and_task_calls_are_listed(backup_source):
    directory, _, rec, _ = decision_store(backup_source)
    with sqlite3.connect(directory / 'app.db') as conn:
        conn.execute("UPDATE capital_decision_tasks SET calls = '{}'")
        conn.execute("INSERT INTO capital_decision_tasks(request_id,created_by,created_at,status,calls)"
                     " VALUES('capital-orphan',1,'now','done','[]')")
        conn.execute("UPDATE scheduled_runs SET result = '[]'")
        conn.execute("INSERT INTO capital_decision_tasks(request_id,created_by,created_at,status,recommendation_id,calls)"
                     " VALUES('capital-dangling',1,'now','done',999,'[]')")
        # An unhashable reference must be listed, not abort the check.
        conn.executescript("DROP TRIGGER capital_recommendations_no_update;"
                           "UPDATE capital_recommendations SET snapshot = json_set(snapshot, '$.identity', json('[1]'),"
                           " '$.activation_id', json('{}'))")
    assert integrity.check(directory / 'app.db', directory / 'pdf')[0] == [
        'capital_decision_tasks 第 3 行：引用的 capital_recommendations 记录不存在',
        f'资金建议 {rec}：内容与写入时的哈希不符', f'资金建议 {rec}：引用的政策身份不存在',
        f'资金建议 {rec}：引用的政策激活不存在',
        '资金决定任务 1：calls 不是 JSON 数组', '资金决定任务 2：已完成但未关联资金建议',
        '定时任务 1：result 不是 JSON 对象']


def test_evidence_directory_option_and_pre_v8_pre_v25_backup(backup_source, tmp_path, monkeypatch, capsys):
    # Unreferenced evidence with no directory is fine: see test_database_without_the_body_hash_column_is_checked_read_only.
    directory, _, _, _ = decision_store(backup_source)
    database = directory / 'app.db'

    def run(evidence_dir):
        option = ['--evidence-dir', str(evidence_dir)] if evidence_dir else []
        monkeypatch.setattr('sys.argv', ['integrity', '--db', str(database), '--pdf-dir', str(directory / 'pdf'), *option])
        with pytest.raises(SystemExit) as exit:
            integrity.main()
        return exit.value.code, json.loads(capsys.readouterr().out)

    # Without the option a restored copy is checked against its own evidence, not the configured data directory's.
    monkeypatch.setattr(db, 'DATA', tmp_path / 'production')
    assert run(None) == (0, run(directory / 'account-evidence')[1])
    missing = tmp_path / 'no-evidence'
    code, report = run(missing)
    assert code == 1 and len(report['problems']) == 1
    assert report['problems'][0].startswith(f'账户凭证目录 {missing}：')
    # Older backups lack the v8 annual-pool columns and every v25–v29 table, but still reference account evidence.
    with sqlite3.connect(database) as conn:
        conn.executescript(
            "DROP TABLE capital_simulations; DROP TABLE capital_decision_tasks; DROP TABLE capital_recommendations;"
            " DROP TABLE scheduled_runs; DROP TABLE account_evidence_uploads; DROP TABLE account_nav_refs;"
            + "".join(f" ALTER TABLE batches DROP COLUMN {column};"
                      for column in ('s10', 'sq3', 'sl3', 'coverage', 'small_selection')))
    code, report = run(directory / 'account-evidence')
    assert (code, report['problems'], report['counts']['account_evidence']) == (0, [], 1)


@pytest.mark.parametrize('change', ['page', 'raw_page', 'table_value', 'table_order',
                                   'mapping_order', 'document', 'extra', 'remove_extra'])
def test_snapshot_hash_tracks_nested_edits_and_order(change):
    material = Material.from_snapshot(deepcopy(MATERIAL.snapshot()))
    material.extra = {'prior': deepcopy(BODY[39]['prior'])}
    before = deepcopy(material.snapshot())
    if change == 'page':
        material.pages[9] = material.pages[10]
    elif change == 'raw_page':
        material.raw_pages[9] = material.pages[9]
    elif change == 'table_value':
        values = material.table[0]['values']
        values['2025-12-31'] = values['2024-12-31']
    elif change == 'table_order':
        material.table.reverse()
    elif change == 'mapping_order':
        material.pages[9] = material.pages.pop(9)
    elif change == 'document':
        material.doc.url = BODY[39]['document']['url']
    elif change == 'extra':
        material.extra['prior'].pop('question_added')
    else:
        material.extra.clear()
    after = material.snapshot()
    assert before['sha256'] == material_hash(before['data'])
    assert after['sha256'] == material_hash(after['data']) != before['sha256']
    assert after['version'] == (2 if material.extra else 1)
    restored = Material.from_snapshot(json.loads(json.dumps(after)))
    assert restored.snapshot()['sha256'] == after['sha256']
    assert material.snapshot() == after
