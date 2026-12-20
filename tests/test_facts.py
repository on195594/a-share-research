"""Tables, series and disclosure pages are stored once and referenced by reports and finished runs."""
from contextlib import closing
import json
import sqlite3

import pytest

from a_share_research import db, facts, integrity, report, service
from a_share_research.material import Material
from a_share_research.model_profile import judgment_identity
from a_share_research.research import publish
from support.continuation import RECORDS, load
from support.reports import MATERIAL


def _references(value):
    return facts._REFERENCE.findall(value)


def test_captured_reports_are_stored_by_reference_and_restored_byte_for_byte(tmp_path):
    with closing(db.migrate_database(tmp_path / "app.db")) as conn:
        load(conn)
        for record in RECORDS:
            body = record["report"]["body"]
            stored, = conn.execute("SELECT body FROM reports WHERE id = ?", (record["report"]["id"],)).fetchone()
            assert len(_references(stored)) == sum(bool(body.get(k)) for k in ("table", "series"))
            assert json.dumps(facts.unpack_report(conn, json.loads(stored)), ensure_ascii=False) == json.dumps(body, ensure_ascii=False)
        assert facts.inspect(conn) == []
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute("UPDATE facts SET data = x''")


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
