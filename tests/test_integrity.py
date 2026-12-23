"""Derivation-time binding, atomic publishing and the read-only integrity check.

Inputs are a real cninfo PDF (工业富联 2026-045 buyback announcement) and the captured
贵州茅台 excerpts; corruption is injected by editing bytes or rows, never by mocking.
"""

from dataclasses import replace
from datetime import datetime
from decimal import Decimal
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from a_share_research import capital_recommendations as cap_rec, db, gate, integrity, sources
from a_share_research.account import cycle_store
from a_share_research.model_profile import judgment_identity
from a_share_research.research import publish
from support.backup import PDF, SHA, research_db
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


def test_stored_pdf_that_no_longer_matches_is_replaced_not_reused(tmp_path):
    pdf = stored(tmp_path)
    damaged = bytearray(PDF.read_bytes())
    damaged[len(damaged) // 2] ^= 0xFF
    pdf.write_bytes(bytes(damaged))
    assert sources.store_pdf(tmp_path, PDF.read_bytes(), SHA) == pdf
    assert pdf.read_bytes() == PDF.read_bytes()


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
    publish(conn, run_id, MATERIAL, "2025-12-31", True, "值得继续研究",
            {"code": MATERIAL.code, "name": MATERIAL.name, "period": MATERIAL.doc.period},
            judgment=judgment_identity())
    pdf_dir = tmp_path / "pdf"
    stored(pdf_dir)
    conn.close()
    assert integrity.check(tmp_path / "app.db", pdf_dir) == (
        [], {"calls": 0, "reports": 1, "pdfs": 1,
             "account_evidence": 1, "dangling_parent_reports": [], "orphan_batch_runs": []})

    conn = sqlite3.connect(tmp_path / "app.db", isolation_level=None)
    conn.execute("UPDATE reports SET body = '[]'")
    conn.close()
    pdf = pdf_dir / f"{SHA}.pdf"
    pdf.write_bytes(pdf.read_bytes()[:-1])
    before = (tmp_path / "app.db").read_bytes()

    problems, counts = integrity.check(tmp_path / "app.db", pdf_dir)
    assert problems == [
        "报告 1：正文不是 JSON 对象",
        "PDF 原件引用无法解析：reports.body: expected JSON object",
        f"PDF {SHA}.pdf：内容与文件名哈希不符",
    ]
    assert counts["reports"] == 1
    assert (tmp_path / "app.db").read_bytes() == before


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


def decision_inputs(conn):
    from a_share_research.policy import registry
    from support.policy import scoped_parameters

    parameters = scoped_parameters(max_position_risk_pct=9, max_portfolio_risk_pct=20,
                                   drawdown_halt_amount=15000, slippage_bps=10, off_account_strategy_cash=0)
    manifest = registry.register(conn, parameters)
    active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='integrity-policy',
                               reason='integrity test')
    snapshot = cap_rec.Snapshot(
        as_of=datetime.fromisoformat('2026-11-12T15:00:00+08:00'), account_scope='structural-scope',
        cash=Decimal('10000'), total_assets=Decimal('10000'), holdings={},
        candidate_closes={'601899': Decimal('18.20')},
        pool_high_water=Decimal('10000'), pool_drawdown=Decimal('0'),
        identity=manifest['identity'], activation_id=active['id'],
        evidence_refs={'report_ids': [], 'monitor_evaluation_ids': []})
    return snapshot, parameters


def decision_store(backup_source):
    """Structural account plus a keep decision through the real writers."""
    from a_share_research import service

    directory, conn, principal, sha, _ = backup_source
    snapshot, _ = decision_inputs(conn)
    ev = cap_rec.CandidateEvidence(
        code='601899', name='紫金矿业', ready=True, thresholds=[25.0, 26.0],
        stance_actions=['等价格', '等价格'], confirmation='已独立二检', trial='executable',
    )
    request_id = cap_rec.task_key('structural-scope', '2026-11-12')
    saved = cap_rec.save(conn, request_id=request_id, created_by=principal.key_id, snapshot=snapshot,
                         proposal=dict(decision='keep', holdings={}, changes=[], keep_reason='现金等待'),
                         ruling=dict(legs=[], reductions={}, cash_after=10000.0, total_stop_risk_pct=0.0),
                         candidate_codes=snapshot.candidate_closes, close_day='2026-11-12')
    # Give the record the fields decisions froze while two agreeing cards were required to buy.
    trigger, = conn.execute("SELECT sql FROM sqlite_master WHERE name='capital_recommendations_no_update'").fetchone()
    conn.execute('DROP TRIGGER capital_recommendations_no_update')
    conn.execute('''UPDATE capital_recommendations SET snapshot = json_set(snapshot, '$.ready_codes', json('["601899"]'),
                    '$.candidate_evidence', json(?)) WHERE id=?''', (json.dumps([ev.model_dump()]), saved['id']))
    conn.execute(trigger)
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
               '资金建议 {rec}：维持建议的裁决现金与快照不一致'),
    'keep_origin': ("DROP TRIGGER capital_recommendations_no_update;"
                    "UPDATE capital_recommendations SET ruling = json_set(ruling, '$.origin', 'host')",
                    '资金建议 {rec}：维持建议不应包含裁决归因 origin'),
    'null_candidates': ("DROP TRIGGER capital_recommendations_no_update;"
                        "UPDATE capital_recommendations SET snapshot = json_set(snapshot, '$.candidate_evidence', NULL)",
                        '资金建议 {rec}：冻结候选证据无效（candidate_evidence 须为列表）'),
    'batch_groups': ("UPDATE batches SET groups = substr(groups, 2)", '批次 {batch}：快照 JSON 或跟踪组无效'),
    # SQLite evaluates the generated columns on write, so SQL can only store state of the wrong JSON shape.
    'simulation_state': ("UPDATE capital_simulations SET state = '[' || state || ']'",
                         '资金建议 {rec} 的模拟：state 不是 JSON 对象'),
    'evidence_missing': (None, '账户凭证 {sha}：凭证原件缺失或无法读取'),
    'evidence_altered': (None, '账户凭证 {sha}：凭证内容与哈希不符'),
}


@pytest.mark.parametrize('damage', TAMPER)
def test_decision_tables_batches_and_account_evidence_are_checked_read_only(backup_source, tmp_path, damage):
    directory, sha, rec, batch = decision_store(backup_source)
    database, evidence_dir = directory / 'app.db', directory / 'account-evidence'
    assert integrity.check(database, directory / 'pdf') == (
        [], {'calls': 0, 'reports': 0, 'pdfs': 0,
             'account_evidence': 1, 'dangling_parent_reports': [], 'orphan_batch_runs': []})
    statement, expected = TAMPER[damage]
    original = evidence_dir / sha
    if statement:
        with sqlite3.connect(database) as conn:
            conn.executescript(statement)
    elif damage == 'evidence_missing':
        original.unlink()
    else:
        content = bytearray(original.read_bytes())
        content[0] ^= 0x01
        original.write_bytes(bytes(content))
    def files():  # a WAL reader may update the shared-memory index; that is not a write to data
        return {path: (path.read_bytes() if path.is_file() and not path.is_symlink() else None)
                for path in directory.rglob('*') if path.name != 'app.db-shm'}

    before = files()
    problems, counts = integrity.check(database, directory / 'pdf')
    assert problems == [expected.format(rec=rec, batch=batch, sha=sha)]
    assert not any('INVENTED' in problem for problem in problems)  # evidence contents never echoed
    assert files() == before


def test_independent_confirmation_requires_two_frozen_cards(backup_source):
    directory, _, rec, _ = decision_store(backup_source)
    with sqlite3.connect(directory / 'app.db') as conn:
        conn.execute("DROP TRIGGER capital_recommendations_no_update")
        conn.execute("""UPDATE capital_recommendations SET snapshot = json_remove(snapshot,
                        '$.candidate_evidence[0].thresholds[1]', '$.candidate_evidence[0].stance_actions[1]')""")
    problem, = integrity.check(directory / 'app.db', directory / 'pdf')[0]
    assert problem.startswith(f'资金建议 {rec}：冻结候选证据无效')
    assert 'confirmation=已独立二检 须对应 2 张卡的 thresholds 与 stance_actions' in problem


@pytest.mark.parametrize('path, value, expected', [
    ('$.origin', 'bad', '裁决归因 origin 无效'),
    ('$.origin', None, '裁决归因 origin 无效'),
    ('$.origin', 'host', '裁决归因 origin（host）与裁决腿推导结果（ai）不一致'),
    ('$.reductions.600981', 'bad', '裁决腿或参考减仓无效，无法校验 origin'),
    ('$.reductions.600981', '', '裁决腿或参考减仓无效，无法校验 origin'),
])
def test_split_sale_origin_integrity(backup_source, path, value, expected):
    from a_share_research import capital_material
    from a_share_research.policy.portfolio_scenario import Leg

    directory, conn, principal, _, _ = backup_source
    snapshot, parameters = decision_inputs(conn)
    holding = cap_rec.PricedHolding(500, 500, Decimal('8'), 'A', Decimal('10'))
    snapshot = replace(snapshot, cash=Decimal('5000'), holdings={'600981': holding})
    legs = [dict(side='sell', code='600981', shares=100) for _ in range(2)]
    proposal = dict(decision='change', holdings={'600981': dict(reason='减仓')},
                    changes=[dict(legs=legs, funding_source='600981', destination='现金', reason_vs_keep='降险',
                                  invalidating_evidence='回款改善', valid_until='2026-11-20')])
    ruling = capital_material.rule(snapshot, parameters, [Leg(**leg) for leg in legs])
    assert ruling['reductions']['600981']['required_shares'] == 100
    assert [leg['executed_shares'] for leg in ruling['legs']] == [100, 100]
    saved = cap_rec.save(conn, request_id='orig-split', created_by=principal.key_id, snapshot=snapshot,
                         proposal=proposal, ruling=ruling, candidate_codes=snapshot.candidate_closes, close_day='2026-11-12')
    assert saved['ruling']['origin'] == 'ai'

    # Legacy attribution is absent, not null. Check both generations together.
    conn.execute("""INSERT INTO capital_recommendations
        (request_id, close_day, created_at, created_by, snapshot, proposal, ruling)
        SELECT 'orig-legacy', '2026-11-11', created_at, created_by,
               json_set(snapshot, '$.as_of', '2026-11-11T15:00:00+08:00'), proposal, json_remove(ruling, '$.origin')
        FROM capital_recommendations WHERE id=?""", (saved['id'],))
    assert integrity.check(directory / 'app.db', directory / 'pdf')[0] == []

    conn.execute("DROP TRIGGER capital_recommendations_no_update")
    conn.execute("UPDATE capital_recommendations SET ruling = json_set(ruling, ?, ?) WHERE id=?",
                 (path, value, saved['id']))
    assert integrity.check(directory / 'app.db', directory / 'pdf')[0] == [f"资金建议 {saved['id']}：{expected}"]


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
    assert report['problems'][0].endswith('：凭证原件缺失或无法读取')
    with sqlite3.connect(database) as conn:
        conn.execute("DROP TABLE scheduled_runs")
    code, report = run(directory / 'account-evidence')
    assert code == 1 and 'scheduled_runs' in report['problems'][0]
