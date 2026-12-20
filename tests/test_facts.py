"""Tables, series and disclosure pages are stored once and referenced by reports and finished runs."""
from contextlib import closing
import json
import sqlite3

import pytest

from a_share_research import backup, db, facts, integrity, report, service
from a_share_research.material import Material
from a_share_research.model_profile import judgment_identity
from a_share_research.research import publish
from support.continuation import RECORDS, load
from support.reports import MATERIAL


def _references(value):
    return facts._REFERENCE.findall(value)


def _seed_v43(path):
    """Captured production reports and one finished run, stored inline as before v44."""
    snapshot = json.loads(json.dumps(MATERIAL.snapshot()))
    page = snapshot["data"]["pages"]
    snapshot = {"version": 2, "data": snapshot["data"] | {"extra": {
        "gaps": ["缺口"], "sources": {"D1": {"document": {}, "pages": page, "raw_pages": page}}}}}
    with closing(sqlite3.connect(path, isolation_level=None)) as old:
        old.executescript(db.BASELINE_SCHEMA_V32)
        for upgrade in db.POST_BASELINE_MIGRATIONS[:11]:
            upgrade(old)
        old.execute("PRAGMA user_version = 43")
        for record in RECORDS:
            rep = record["report"]
            old.execute("INSERT INTO runs(id,code,status,created_at,intent,material) VALUES (?,?,'done','now','continuation',?)",
                        (record["run"]["id"], rep["code"], json.dumps(snapshot, ensure_ascii=False)))
            old.execute("INSERT INTO reports(id,run_id,code,period,passed,body,created_at) VALUES (?,?,?,?,?,?,'now')",
                        (rep["id"], record["run"]["id"], rep["code"], rep["period"], rep["passed"],
                         json.dumps(rep["body"], ensure_ascii=False)))
        old.execute("INSERT INTO runs(id,code,status,created_at,intent,material) VALUES (9000,'603606','running','now','continuation',?)",
                    (json.dumps(snapshot, ensure_ascii=False),))
        coverage = old.execute("SELECT id, coverage FROM reports ORDER BY id").fetchall()
    return snapshot, coverage


def test_v44_separates_facts_and_restores_every_byte(tmp_path):
    path = tmp_path / "app.db"
    snapshot, coverage = _seed_v43(path)
    inline = json.dumps(snapshot, ensure_ascii=False)
    with closing(db.migrate_database(path)) as conn:
        assert [tuple(r) for r in conn.execute("SELECT id, coverage FROM reports ORDER BY id")] == coverage
        for record in RECORDS:
            stored, material = conn.execute("SELECT r.body, u.material FROM reports r JOIN runs u ON u.id = r.run_id"
                                            " WHERE r.id = ?", (record["report"]["id"],)).fetchone()
            body = record["report"]["body"]
            assert len(_references(stored)) == sum(bool(body.get(k)) for k in ("table", "series"))
            assert json.dumps(facts.unpack_report(conn, json.loads(stored)), ensure_ascii=False) == json.dumps(body, ensure_ascii=False)
            assert json.dumps(facts.load_material(conn, material), ensure_ascii=False) == inline
        # Every finished run held the same evidence; the source repeats the main document's pages.
        assert len(_references(material)) == 5
        assert conn.execute("SELECT material FROM runs WHERE id=9000").fetchone()[0] == inline
        held = {sha for text, in conn.execute("SELECT body FROM reports UNION ALL SELECT material FROM runs WHERE status='done'")
                for sha in _references(text)}
        assert held == {r[0] for r in conn.execute("SELECT sha256 FROM facts")}
        assert facts.inspect(conn) == []
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute("UPDATE facts SET data = x''")


def test_backups_from_before_v44_still_verify(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    _seed_v43(data / "app.db")
    problems, counts = integrity.check(data / "app.db", data / "pdf")
    assert counts["reports"] == len(RECORDS)
    # These captures reference originals that are not test fixtures; nothing else may be wrong.
    assert all("缺少已引用的原件" in p for p in problems)
    assert backup._metadata(data / "app.db")["user_version"] == 43


def test_publishing_shares_facts_between_the_run_and_its_report(tmp_path):
    with closing(db.migrate_database(tmp_path / "app.db")) as conn:
        run = db.create_run(conn, MATERIAL.code, status="running")
        db.save_material(conn, run, MATERIAL.snapshot())
        assert conn.execute("SELECT count(*) FROM facts").fetchone()[0] == 0
        body = {"code": MATERIAL.code, "name": MATERIAL.name, "period": MATERIAL.doc.period, "table": MATERIAL.table}
        publish(conn, run, MATERIAL, MATERIAL.doc.period, True, "值得继续研究", body, judgment=judgment_identity())
        material, stored = conn.execute("SELECT u.material, r.body FROM runs u JOIN reports r ON r.run_id = u.id").fetchone()
        assert set(_references(stored)) < set(_references(material))
        assert Material.from_snapshot(facts.load_material(conn, material)) == MATERIAL
        assert service.report_view(conn, 1)["evidence"]["table"] == MATERIAL.table


def test_a_missing_or_altered_fact_is_an_error_and_never_an_empty_table(tmp_path):
    path = tmp_path / "app.db"
    with closing(db.migrate_database(path)) as conn:
        load(conn)
        text = conn.execute("SELECT body FROM reports WHERE id=39").fetchone()[0]
        with pytest.raises(facts.FactError, match="数据库连接"):
            report.load_report_body(text)
        table, *_ = _references(text)
        conn.execute("DELETE FROM facts WHERE sha256 = ?", (table,))
        with pytest.raises(facts.FactError, match=table):
            service.report_view(conn, 39)
        run, = conn.execute("SELECT run_id FROM reports WHERE id=39").fetchone()
        db.update_run(conn, run, material=json.dumps({"data": {"table": {"$fact": table}}}))
        conn.execute("DROP TRIGGER facts_no_update")
        altered, = conn.execute("SELECT sha256 FROM facts LIMIT 1").fetchone()
        conn.execute("UPDATE facts SET data = x'00' WHERE sha256 = ?", (altered,))
        assert facts.inspect(conn) == [f"事实 {altered}：内容与编号不一致", f"任务 {run}：引用的 1 项事实不存在"]
    problems, _ = integrity.check(path, tmp_path / "pdf")
    assert f"报告 39：引用的事实不存在：{table}" in problems
