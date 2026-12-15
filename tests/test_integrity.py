"""Derivation-time binding, atomic publishing and the read-only integrity check.

Inputs are a real cninfo PDF (工业富联 2026-045 buyback announcement) and the captured
贵州茅台 excerpts; corruption is injected by editing bytes or rows, never by mocking.
"""

from copy import deepcopy
from contextlib import closing
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from a_share_research.report import PriceRun
from a_share_research import api_keys, db, integrity, price, sources
from a_share_research.account import cycle_store
from a_share_research.evidence import material_hash
from a_share_research.material import Material
from a_share_research.model_profile import judgment_identity
from a_share_research.research import publish
from support.backup import PDF, SHA, research_db
from support.continuation import insert_captured_report, BODY, RECORDS
from support.market_replay import PRICE_DATA as PRICES
from support.policy import bind_empty_ledger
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
    assert json.loads(cache.read_text(encoding="utf-8")) == identity | {"pages": pages}

    def cached(**fields) -> dict:
        return identity | {"pages": ["cached"]} | fields

    cache.write_text(json.dumps(cached()), encoding="utf-8")
    assert sources._pages(pdf, SHA, "-layout") == ["cached"]
    for stale in (cached(extractor="pdftotext version 0.1"), cached(pdf_sha256="0" * 64),
                  identity | {"pages": [123]},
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
        [], {"runs_with_material": 1, "calls": 0, "reports": 1, "pdfs": 1,
             "account_evidence": 1, "dangling_parent_reports": [], "orphan_batch_runs": []})

    conn = sqlite3.connect(tmp_path / "app.db", isolation_level=None)
    conn.execute("UPDATE reports SET body = '[]'")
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
        "报告 1：正文不是 JSON 对象",
        "PDF 原件引用无法解析：reports.body: expected JSON object",
        f"PDF {SHA}.pdf：内容与文件名哈希不符",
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


def test_legacy_report_without_material_sha256_passes_while_non_str_fails(tmp_path):
    conn, run_id = research_db(tmp_path)
    publish(conn, run_id, MATERIAL, "2025-12-31", False, None,
            {"code": MATERIAL.code, "name": MATERIAL.name, "period": MATERIAL.doc.period},
            judgment=judgment_identity())
    conn.close()
    problems, _ = integrity.check(tmp_path / "app.db", tmp_path / "pdf")
    assert problems == []

    with sqlite3.connect(tmp_path / "app.db", isolation_level=None) as conn:
        conn.execute("UPDATE reports SET body = json_set(body, '$.material_sha256', 123) WHERE id = 1")
    problems, _ = integrity.check(tmp_path / "app.db", tmp_path / "pdf")
    assert problems == [f"报告 1：引用的材料快照与任务 {run_id} 记录不符"]


def test_pre_cutover_database_is_rejected_read_only(tmp_path):
    path = tmp_path / 'old.db'
    with sqlite3.connect(path) as conn:
        conn.execute('PRAGMA user_version = 31')
    before = path.read_bytes()
    problems, counts = integrity.check(path, tmp_path / 'pdf')
    assert len(problems) == 1 and 'cutover_v32' in problems[0] and counts == {}
    assert path.read_bytes() == before


def test_account_binding_allows_empty_database_and_requires_one_bound_book(tmp_path):
    path = tmp_path / 'app.db'
    pdf_dir = tmp_path / 'pdf'
    error = ['账户账本须且仅须绑定一个账户']
    with closing(db.migrate_database(path)) as conn:
        assert integrity.check(path, pdf_dir)[0] == []
        owner = api_keys.authenticate(conn, api_keys.create(conn, 'binding-test'))
        for account_id in ('a', 'b'):
            bind_empty_ledger(conn, owner, tmp_path, account_id=account_id)
        assert integrity.check(path, pdf_dir)[0] == []
        conn.execute('UPDATE account_books SET is_bound=0')
        assert integrity.check(path, pdf_dir)[0] == error
        # A damaged database without its unique index can contain two bound books.
        conn.execute('DROP INDEX account_books_single_bound')
        conn.execute('UPDATE account_books SET is_bound=1')
        assert integrity.check(path, pdf_dir)[0] == error


@pytest.mark.parametrize(('field', 'value', 'problem'), [
    ('policy_baseline', None, '已冻结的周期政策基线被清空'),
    ('policy_identity', 'changed', '冻结字段被修改'),
    ('framework', 'A通用', '冻结字段被修改'),
    ('framework_confident', False, '冻结字段被修改'),
    ('stop_loss_pct', ['0.85', '0.80'], '冻结字段被修改'),
    ('main_entry_ratio', '0.35', '冻结字段被修改'),
    ('seed_reference_cost', '11', '冻结字段被修改'),
    ('seed_stop_loss', ['9', '8'], '冻结字段被修改'),
    ('seed_initial_shares', 200, '冻结字段被修改'),
    ('seed_main_entry_basis', '2000', '冻结字段被修改'),
    ('seed_additions_since_main', '75', '冻结字段被修改'),
    ('dividend_checked_through', None, '分红核对水位回退'),
    ('dividend_checked_through', '2026-11-09', '分红核对水位回退'),
])
def test_integrity_rejects_tampered_cycle_history(bound_book, field, value, problem):
    path, conn, _, _, _ = bound_book
    cycle_store.advance_dividend_watermark(conn, 'a', 'legacy:1', '2026-11-10')
    latest = cycle_store.advance_dividend_watermark(conn, 'a', 'legacy:1', '2026-11-11')
    assert integrity.check(path, path.parent / 'pdf')[0] == []
    snapshot = latest['snapshot']
    if field == 'policy_baseline':
        snapshot[field] = value
    else:
        snapshot['policy_baseline'][field] = value
    conn.execute('DROP TRIGGER account_analysis_no_update')
    conn.execute("UPDATE account_analysis_history SET snapshot=? WHERE account_id='a' AND cycle_id='legacy:1'"
                 " AND version=?", (json.dumps(snapshot), latest['version']))
    issue, = integrity.check(path, path.parent / 'pdf')[0]
    assert issue.startswith(f"账户 a 周期 legacy:1 v{latest['version']}：") and problem in issue


def test_price_reference_and_run_status_commit_together(tmp_path):
    conn = db.migrate_database(tmp_path / "app.db")
    run_id = db.create_run(conn, "600900.SH", **PriceRun().db_fields(), name="长江电力", status="running")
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
    snapshot = MATERIAL.snapshot()
    body = {"code": MATERIAL.code, "name": MATERIAL.name, "period": MATERIAL.doc.period,
            "material_sha256": snapshot["sha256"]}
    publish(conn, run_id, MATERIAL, MATERIAL.doc.period, True, "值得继续研究", body,
            judgment=judgment_identity())
    second = db.create_run(conn, MATERIAL.code, status="running")
    db.save_material(conn, second, snapshot)
    publish(conn, second, MATERIAL, MATERIAL.doc.period, True, "值得继续研究", body,
            judgment=judgment_identity())
    conn.execute("UPDATE reports SET body = 'null' WHERE id = 1")
    conn.execute("UPDATE runs SET identity = '[]' WHERE id = ?", (run_id,))
    conn.close()
    stored(tmp_path / "pdf")
    problems, counts = integrity.check(tmp_path / "app.db", tmp_path / "pdf")
    assert problems == [f"任务 {run_id}：运行身份无法解析",
                        "报告 1：正文不是 JSON 对象",
                        "PDF 原件引用无法解析：reports.body: expected JSON object"]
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
    conn, run = research_db(tmp_path)
    record = next(record for record in RECORDS if record["report"]["id"] == 143)
    report = record["report"]
    assert report["code"] == MATERIAL.code
    digest = MATERIAL.snapshot()["sha256"]
    db.update_run(conn, run, identity=json.dumps(record["run"]["identity"] | {"material_sha256": digest}))
    insert_captured_report(conn, run, report["code"], report["name"], report["period"], report["passed"],
                   report["verdict"], report["body"] | {"material_sha256": digest})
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

    from a_share_research import capital_recommendations as cap_rec, gate, service
    from a_share_research.policy import registry
    from support.policy import scoped_parameters as risk_policy

    directory, conn, principal, sha, _ = backup_source
    manifest = registry.register(conn, risk_policy(max_position_risk_pct=6, max_portfolio_risk_pct=18) | dict(drawdown_halt_amount=15000, slippage_bps=10))
    active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='integrity-policy',
                               reason='integrity test')
    snapshot = cap_rec.Snapshot(
        as_of=datetime.fromisoformat('2026-11-12T15:00:00+08:00'), account_scope='structural-scope',
        cash=Decimal('10000'), total_assets=Decimal('10000'), holdings={},
        candidate_closes={'601899': Decimal('18.20')}, ready_codes=('601899',),
        pool_high_water=Decimal('10000'), pool_drawdown=Decimal('0'),
        identity=manifest['identity'], activation_id=active['id'],
        evidence_refs={'report_ids': [], 'monitor_evaluation_ids': []})
    request_id = cap_rec.task_key('structural-scope', '2026-11-12')
    saved = cap_rec.save(conn, request_id=request_id, created_by=principal.key_id, snapshot=snapshot,
                         proposal=dict(decision='keep', holdings={}, changes=[], keep_reason='现金等待'),
                         ruling=dict(legs=[], reductions={}, cash_after=10000.0, total_stop_risk_pct=0.0),
                         candidate_codes=snapshot.candidate_closes, close_day='2026-11-12')
    conn.execute("INSERT INTO capital_decision_tasks(request_id,scope,close_day,created_by,created_at,status,recommendation_id,calls)"
                 " VALUES(?,'structural-scope','2026-11-12',?,?,'done',?,'[]')", (request_id, principal.key_id, db.now(), saved['id']))
    conn.execute('INSERT INTO capital_simulations(recommendation_id, account_id, state) VALUES (?,?,?)',
                 (saved['id'], 'structural', gate.canonical(dict(result=dict(legs=[], finished=False)))))
    conn.execute("INSERT INTO scheduled_runs(principal_key_id,job,slot,status,created_at,state,result)"
                 " VALUES(?,'monitor','2026-11-12','ready',?,'{}','{\"text\":\"ok\"}')", (principal.key_id, db.now()))
    batch = service.create_batch(conn, 'integrity-batch', created_at='2026-11-02T09:00:00+08:00')
    db.update_batch(conn, batch, groups=json.dumps({'S10': {'codes': [], 'seats': 10}}), coverage='{}')
    conn.close()
    return directory, sha, saved['id'], batch


TAMPER = {
    # One byte of the frozen ruling: 10000.0 -> 10001.0.
    'ruling': ("DROP TRIGGER capital_recommendations_no_update;"
               "UPDATE capital_recommendations SET ruling = replace(ruling, '10000.0', '10001.0')",
               '资金建议 {rec}：内容与写入时的哈希不符'),
    'batch_groups': ("UPDATE batches SET groups = substr(groups, 2)", '批次 {batch}：快照 JSON 或跟踪组无效'),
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
        [], {'runs_with_material': 1, 'calls': 0, 'reports': 0, 'pdfs': 0,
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


@pytest.mark.parametrize('decision, bad_origin, expected_fragment', [
    ('keep', 'host', '维持建议不应包含裁决归因 origin'),
    ('change', 'bad', '裁决归因 origin 无效'),
    ('change', None, '裁决归因 origin 无效'),
])
def test_capital_ruling_origin_integrity_rejects_keep_or_invalid_values(backup_source, decision, bad_origin, expected_fragment):
    from datetime import datetime
    from decimal import Decimal
    from a_share_research import capital_recommendations as cap_rec, gate
    from a_share_research.policy import registry
    from support.policy import scoped_parameters as risk_policy

    directory, conn, principal, _, _ = backup_source
    manifest = registry.register(conn, risk_policy(max_position_risk_pct=6, max_portfolio_risk_pct=18) | dict(drawdown_halt_amount=15000, slippage_bps=10))
    active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='origin-policy', reason='test')
    snapshot = cap_rec.Snapshot(
        as_of=datetime.fromisoformat('2026-11-12T15:00:00+08:00'), account_scope='origin-scope',
        cash=Decimal('10000'), total_assets=Decimal('10000'), holdings={},
        candidate_closes={}, ready_codes=(), pool_high_water=Decimal('10000'), pool_drawdown=Decimal('0'),
        identity=manifest['identity'], activation_id=active['id'],
        evidence_refs={'report_ids': [], 'monitor_evaluation_ids': []})
    base_prop = (dict(decision='keep', holdings={}, changes=[], keep_reason='等待')
                 if decision == 'keep' else dict(decision='change', holdings={}, changes=[dict(
                     legs=[dict(side='sell', code='600001', shares=100)],
                     funding_source='a', destination='b', reason_vs_keep='c',
                     invalidating_evidence='d', valid_until='2026-12-01')]))
    frozen_snap = cap_rec.SNAPSHOT.dump_python(snapshot, mode='json', exclude_none=True)
    ruling = dict(legs=[], reductions={}, cash_after=10000.0, total_stop_risk_pct=0.0, origin=bad_origin)
    content_hash = gate.digest(dict(snapshot=frozen_snap, proposal=base_prop, ruling=ruling))
    rec_id, = conn.execute("""
        INSERT INTO capital_recommendations(request_id, close_day, created_at, created_by, content_hash, snapshot, proposal, ruling)
        VALUES ('bad-origin', '2026-11-12', ?, ?, ?, ?, ?, ?) RETURNING id
    """, (db.now(), principal.key_id, content_hash, gate.canonical(frozen_snap),
          gate.canonical(base_prop), gate.canonical(ruling))).fetchone()
    conn.close()
    assert integrity.check(directory / 'app.db', directory / 'pdf')[0] == [f'资金建议 {rec_id}：{expected_fragment}']


def test_evidence_directory_and_incomplete_backup_fail_closed(backup_source, tmp_path, monkeypatch, capsys):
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
    with sqlite3.connect(database) as conn:
        conn.execute("DROP TABLE scheduled_runs")
    code, report = run(directory / 'account-evidence')
    assert code == 1 and 'scheduled_runs' in report['problems'][0]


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


def test_linear_calls_verification_matches_db_call_prompt_and_verified_files_catches_tampering(tmp_path):
    conn, run_id = research_db(tmp_path)
    system = "系统前缀提示块" * 20
    p0 = json.dumps({"messages": [{"role": "user", "content": system}], "tools": ["read_disclosure"]}, ensure_ascii=False)
    c0 = db.log_call(conn, run_id, "explore", p0, response="ok-0", seconds=0.1, block=system)
    p1 = json.dumps({"messages": [{"role": "user", "content": system}, {"role": "assistant", "content": "a1"}],
                     "tools": ["read_disclosure"]}, ensure_ascii=False)
    c1 = db.log_call(conn, run_id, "explore", p1, response="ok-1", seconds=0.1, base=(c0, p0))
    p2 = json.dumps({"messages": [{"role": "user", "content": system}, {"role": "assistant", "content": "a1"},
                                  {"role": "assistant", "content": "a2"}], "tools": ["read_disclosure"]}, ensure_ascii=False)
    c2 = db.log_call(conn, run_id, "compose", p2, response="ok-2", seconds=0.1, base=(c1, p1))
    assert [db.call_prompt(conn, cid) for cid in (c0, c1, c2)] == [p0, p1, p2]

    problems, counts = integrity.check(tmp_path / "app.db", tmp_path / "pdf")
    assert problems == [] and counts["calls"] == 3

    # Corrupt chain (cycle) must still be caught cleanly by the linear checker.
    other = db.create_run(conn, MATERIAL.code, status="done")
    bad = db.log_call(conn, other, "explore", p0, response="bad", seconds=0.1)
    conn.execute("UPDATE calls SET prompt_base = ? WHERE id = ?", (bad, bad))
    broken, _ = integrity.check(tmp_path / "app.db", tmp_path / "pdf")
    assert any(f"模型调用 {bad}" in p for p in broken)
    conn.close()

    # verified_files matches full check on valid PDF, and detects size tampering immediately.
    pdf_dir = tmp_path / "pdf"
    pdf_dir.mkdir()
    pdf_path = pdf_dir / (hashlib.sha256(b"%PDF-1.4 sample").hexdigest() + ".pdf")
    pdf_path.write_bytes(b"%PDF-1.4 sample")
    pdf_path.chmod(0o600)
    db_clean = tmp_path / "clean.db"
    db.migrate_database(db_clean).close()
    valid_meta = {f"pdf/{pdf_path.name}": {"sha256": pdf_path.stem, "size": len(b"%PDF-1.4 sample")}}
    assert integrity.check(db_clean, pdf_dir, verified_files=valid_meta)[0] == []
    tampered_meta = {f"pdf/{pdf_path.name}": {"sha256": pdf_path.stem, "size": 999}}
    assert any("大小与已核验清单不符" in p for p in integrity.check(db_clean, pdf_dir, verified_files=tampered_meta)[0])


def test_capital_candidate_evidence_integrity_checks_new_and_legacy_records(backup_source):
    from datetime import datetime
    from decimal import Decimal
    from a_share_research import capital_recommendations as cap_rec, gate
    from a_share_research.policy import registry
    from support.policy import scoped_parameters as risk_policy

    directory, conn, principal, _, _ = backup_source
    manifest = registry.register(conn, risk_policy(max_position_risk_pct=6, max_portfolio_risk_pct=18) | dict(
        drawdown_halt_amount=15000, slippage_bps=10))
    active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='cand-policy', reason='test')
    ev = cap_rec.CandidateEvidence(
        code='601899', name='紫金矿业', ready=True, thresholds=[25.0, 26.0],
        stance_actions=['等价格', '等价格'], confirmation='已独立二检', trial='executable',
    )
    snap = cap_rec.Snapshot(
        as_of=datetime.fromisoformat('2026-11-12T15:00:00+08:00'), account_scope='cand-scope',
        cash=Decimal('10000'), total_assets=Decimal('10000'), holdings={},
        candidate_closes={'601899': Decimal('24.0')}, ready_codes=('601899',),
        pool_high_water=Decimal('10000'), pool_drawdown=Decimal('0'),
        identity=manifest['identity'], activation_id=active['id'],
        evidence_refs={'report_ids': [], 'monitor_evaluation_ids': []},
        candidate_evidence=(ev,),
    )
    saved = cap_rec.save(
        conn, request_id='cand-ok', created_by=principal.key_id, snapshot=snap,
        proposal=dict(decision='keep', holdings={}, changes=[], keep_reason='等待'),
        ruling=dict(legs=[], reductions={}, cash_after=10000.0, total_stop_risk_pct=0.0),
        candidate_codes=snap.candidate_closes, close_day='2026-11-12',
    )
    assert integrity.check(directory / 'app.db', directory / 'pdf')[0] == []

    # One-card '已独立二检' even with valid content_hash -> caught by integrity check.
    conn.execute("DROP TRIGGER capital_recommendations_no_update")
    one_card_snap = dict(saved['snapshot']) | {'candidate_evidence': [dict(
        code='601899', name='紫金矿业', ready=True, thresholds=[25.0],
        stance_actions=['等价格'], confirmation='已独立二检', trial='executable', blocker_code=None,
    )]}
    one_card_hash = gate.digest(dict(snapshot=one_card_snap, proposal=saved['proposal'], ruling=saved['ruling']))
    conn.execute("UPDATE capital_recommendations SET snapshot=?, content_hash=? WHERE id=?",
                 (gate.canonical(one_card_snap), one_card_hash, saved['id']))
    one_card_problems = integrity.check(directory / 'app.db', directory / 'pdf')[0]
    assert len(one_card_problems) == 1 and 'confirmation=已独立二检 须对应 2 张卡的 thresholds 与 stance_actions' in one_card_problems[0]

    # Corrupt candidate_evidence in storage with matching content_hash -> caught by integrity check.
    bad_snap = dict(saved['snapshot']) | {'candidate_evidence': None}
    bad_hash = gate.digest(dict(snapshot=bad_snap, proposal=saved['proposal'], ruling=saved['ruling']))
    conn.execute("UPDATE capital_recommendations SET snapshot=?, content_hash=? WHERE id=?",
                 (gate.canonical(bad_snap), bad_hash, saved['id']))
    conn.close()
    assert integrity.check(directory / 'app.db', directory / 'pdf')[0] == [
        f"资金建议 {saved['id']}：冻结候选证据无效（candidate_evidence 须为列表）"
    ]


def test_capital_origin_semantic_integrity_check_catches_spoofed_host_origin(backup_source):
    from datetime import datetime
    from decimal import Decimal
    from a_share_research import capital_recommendations as cap_rec, gate
    from a_share_research.policy import registry
    from support.policy import scoped_parameters as risk_policy

    directory, conn, principal, _, _ = backup_source
    manifest = registry.register(conn, risk_policy(max_position_risk_pct=6, max_portfolio_risk_pct=18) | dict(
        drawdown_halt_amount=15000, slippage_bps=10))
    active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='orig-policy', reason='test')
    snap = cap_rec.Snapshot(
        as_of=datetime.fromisoformat('2026-11-12T15:00:00+08:00'), account_scope='orig-scope',
        cash=Decimal('10000'), total_assets=Decimal('20000'),
        holdings={'600981': cap_rec.PricedHolding(shares=500, sellable_shares=500, stop_loss_20=Decimal('8'),
                                                  framework='A通用', close=Decimal('10'))},
        candidate_closes={}, ready_codes=(),
        pool_high_water=Decimal('20000'), pool_drawdown=Decimal('0'),
        identity=manifest['identity'], activation_id=active['id'],
        evidence_refs={'report_ids': [], 'monitor_evaluation_ids': []},
    )
    prop = dict(
        decision='change',
        holdings={'600981': dict(reason='减仓')},
        changes=[dict(legs=[dict(side='sell', code='600981', shares=100), dict(side='sell', code='600981', shares=100)],
                      funding_source='600981', destination='现金', reason_vs_keep='降险',
                      invalidating_evidence='回款改善', valid_until='2026-11-20')],
    )
    ruling_in = dict(
        legs=[
            dict(index=0, side='sell', code='600981', requested_shares=100, executed_shares=100, status='executable',
                 reason_code=None, detail='', cash_delta=995.0, cash_after=10995.0, total_assets_after=19995.0,
                 position_stop_risk_pct=4.0, total_stop_risk_pct=4.0),
            dict(index=1, side='sell', code='600981', requested_shares=100, executed_shares=100, status='executable',
                 reason_code=None, detail='', cash_delta=995.0, cash_after=11990.0, total_assets_after=19990.0,
                 position_stop_risk_pct=3.0, total_stop_risk_pct=3.0),
        ],
        reductions={'600981': dict(required_shares=100, executable_shares=500)},
        cash_after=11990.0, total_assets_after=19990.0, total_stop_risk_pct=3.0,
    )
    saved = cap_rec.save(conn, request_id='orig-split', created_by=principal.key_id, snapshot=snap,
                         proposal=prop, ruling=ruling_in, candidate_codes={}, close_day='2026-11-12')
    assert saved['ruling']['origin'] == 'ai'

    # Legacy pre-M2 record lacking 'origin' key remains valid.
    legacy_ruling = {k: v for k, v in saved['ruling'].items() if k != 'origin'}
    legacy_snap = dict(saved['snapshot']) | {'as_of': '2026-11-11T15:00:00+08:00'}
    legacy_hash = gate.digest(dict(snapshot=legacy_snap, proposal=saved['proposal'], ruling=legacy_ruling))
    conn.execute("""INSERT INTO capital_recommendations
        (request_id, close_day, ledger_version, created_at, created_by, content_hash, snapshot, proposal, ruling)
        VALUES ('orig-legacy', '2026-11-11', NULL, ?, ?, ?, ?, ?, ?)""",
        (db.now(), principal.key_id, legacy_hash,
         gate.canonical(legacy_snap), gate.canonical(saved['proposal']), gate.canonical(legacy_ruling)))
    assert integrity.check(directory / 'app.db', directory / 'pdf')[0] == []

    # Spoof origin='host' with matching content_hash -> rejected by integrity semantic validation!
    conn.execute("DROP TRIGGER capital_recommendations_no_update")
    bad_ruling = dict(saved['ruling']) | {'origin': 'host'}
    bad_hash = gate.digest(dict(snapshot=saved['snapshot'], proposal=saved['proposal'], ruling=bad_ruling))
    conn.execute("UPDATE capital_recommendations SET ruling=?, content_hash=? WHERE id=?",
                 (gate.canonical(bad_ruling), bad_hash, saved['id']))
    conn.close()
    problems = integrity.check(directory / 'app.db', directory / 'pdf')[0]
    assert problems == [f"资金建议 {saved['id']}：裁决归因 origin（host）与裁决腿推导结果（ai）不一致"]
