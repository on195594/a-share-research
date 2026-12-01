"""Historical diagnostics keep their evidence but never count as formal research."""

import json
from pathlib import Path

import pytest

from a_share_research import db, reading, research, service, validation, worker, zones
from a_share_research.research_tools import active_methods_digest, research_methods

CAPTURED = json.loads((Path(__file__).parent / "data/research-methods.json").read_text())["reports"]
CODE = CAPTURED[0]["code"]


def insert(conn, row, *, run_id, report_id, kind="research", request=None):
    conn.execute("INSERT INTO runs(id,kind,code,status,created_at,request) VALUES (?,?,?,?,?,?)",
                 (run_id, kind, row["code"], "done", row["created_at"], json.dumps(request or row["request"])))
    conn.execute("INSERT INTO reports(id,run_id,code,period,passed,body,created_at) VALUES (?,?,?,?,?,?,?)",
                 (report_id, run_id, row["code"], row["period"], row["passed"], json.dumps(row["body"]), row["created_at"]))


@pytest.fixture
def stored(tmp_path):
    path = tmp_path / "app.db"
    conn = db.migrate_database(path)
    insert(conn, CAPTURED[0], run_id=CAPTURED[0]["run_id"], report_id=CAPTURED[0]["id"])
    yield conn, path
    conn.close()


def consumers(conn, path):
    """What every formal reader sees; each entry must ignore a diagnostic report."""
    return {
        "load_reports": [r["id"] for r in validation.load_reports(str(path))],
        "load_forecasts": [r["report"] for r in validation.load_forecasts(str(path))],
        "load_agenda": [r["id"] for r in validation.load_agenda(str(path))],
        "zones": [r["id"] for r in zones.load_reports(str(path))],
        "latest": [r["id"] for r in reading.latest_reports(conn)],
        "api_reports": [r["id"] for r in reading.api_reports(conn, CODE[:6])],
        "stock_reports": [r["id"] for r in reading.stock_reports(conn, CODE)],
        "prior": (lambda r: r and r["report_id"])(research._prior_report(conn, CODE, 10_000)),
        "context": [c["report_id"] for c in research._research_context(conn, CODE, None)],
        "methods": [m["report_id"] for m in research_methods(conn, "现金流 口径")],
        "methods_digest": active_methods_digest(conn),
    }


def test_diagnostic_changes_no_formal_reader(stored):
    conn, path = stored
    before = consumers(conn, path)
    # A later correction-shaped diagnostic is the worst case: it reads as the newest report and a method source.
    insert(conn, CAPTURED[1], run_id=500, report_id=500, kind="diagnostic")
    conn.commit()
    assert consumers(conn, path) == before
    assert conn.execute("SELECT passed FROM reports WHERE id=500").fetchone()["passed"] == 1  # evidence is kept


def test_same_report_as_formal_research_is_visible(stored):
    # Mutual check: the assertion above fails if readers could not see this report at all.
    conn, path = stored
    before = consumers(conn, path)
    insert(conn, CAPTURED[1], run_id=500, report_id=500)
    conn.commit()
    after = consumers(conn, path)
    assert 500 in after["api_reports"] and 500 in after["stock_reports"] and after["methods"] != before["methods"]
    assert after["methods_digest"] != before["methods_digest"]


def test_diagnostic_is_not_a_base_for_formal_followups_and_stays_readable_by_id(stored):
    conn, _ = stored
    insert(conn, CAPTURED[1], run_id=500, report_id=500, kind="diagnostic")
    with pytest.raises(service.RequestError, match="诊断结果"):
        service.submit(conn, CODE[:6], "follow-up", parent_report_id=500, question="继续")
    assert service.run_view(conn, run_id=500)["kind"] == "diagnostic"
    assert service.report_view(conn, 500)["purpose"] == "diagnostic"
    assert service.report_view(conn, CAPTURED[0]["id"])["purpose"] == "research"


def test_formal_submission_cannot_reuse_a_diagnostic_request(stored):
    conn, _ = stored
    payload = {'question': '核查缺口', 'parent_report_id': None, 'feedback': None}
    conn.execute("INSERT INTO runs(request_id,kind,code,status,created_at,request)"
                 " VALUES ('diag-1','diagnostic',?,'done',?,?)",
                 (CODE[:6], db.now(), json.dumps(payload, ensure_ascii=False, sort_keys=True)))
    with pytest.raises(service.RequestError):
        service.submit(conn, CODE[:6], 'diag-1', question='核查缺口')


def test_worker_never_selects_legacy_diagnostics(stored):
    conn, _ = stored
    conn.execute("INSERT INTO runs(request_id,kind,code,status,created_at) VALUES ('legacy','diagnostic',?,'queued',?)",
                 (CODE, db.now()))
    assert worker.claim_run(conn, "diagnostic") is None
    assert worker.claim_run(conn, "research") is None
    formal = service.submit(conn, CODE[:6], "formal-1", question="现金流")
    assert worker.claim_run(conn, "research")["id"] == formal


def test_diagnostic_is_hidden_from_home_and_formal_followups(stored):
    conn, _ = stored
    parent = CAPTURED[0]["id"]
    diagnostic = conn.execute("INSERT INTO runs(kind,code,status,created_at,request)"
                              " VALUES ('diagnostic',?,'queued',?,?) RETURNING id",
                              (CODE, db.now(), json.dumps({"parent_report_id": parent}))).fetchone()[0]
    assert reading.active_runs(conn) == []
    assert reading.followups(conn, CODE, parent) == []
    conn.execute("UPDATE runs SET kind='research' WHERE id=?", (diagnostic,))
    assert [r["id"] for r in reading.active_runs(conn)] == [diagnostic]
    assert [r["id"] for r in reading.followups(conn, CODE, parent)] == [diagnostic]


def test_queue_count_excludes_queued_diagnostics_and_counts_running_work(stored):
    conn, _ = stored
    db.create_run(conn, CODE, "price-running", kind="price", status="running")
    diagnostic = conn.execute("INSERT INTO runs(request_id,kind,code,status,created_at)"
                              " VALUES ('diag-queue','diagnostic',?,'queued',?) RETURNING id", (CODE, db.now())).fetchone()[0]
    formal = service.submit(conn, CODE[:6], "owner-queue", question="现金流")
    assert reading.queue_ahead(conn, formal)[0] == 0
    assert reading.queue_ahead(conn, diagnostic)[0] == 1
    assert worker.claim_run(conn, "research")["id"] == formal
    db.update_run(conn, diagnostic, status="running")
    assert reading.queue_ahead(conn, formal)[0] == 1


@pytest.mark.parametrize("status", ["queued", "running"])
def test_queue_count_only_includes_worker_tasks_in_the_same_lane(stored, status):
    conn, _ = stored
    db.create_run(conn, CODE, "research-ahead", status=status)
    db.create_run(conn, CODE, "price-ahead", kind="price", status=status)
    db.create_run(conn, CODE, kind="price", status="running")  # Command-line run.
    price = db.create_run(conn, CODE, "price-target", kind="price")
    research = db.create_run(conn, CODE, "research-target")
    db.create_run(conn, CODE, "price-later", kind="price")
    db.create_run(conn, CODE, "research-later")
    assert reading.queue_ahead(conn, price)[0] == 1
    assert reading.queue_ahead(conn, research)[0] == 1


@pytest.mark.parametrize("kind", ["research", "diagnostic"])
def test_report_labels_diagnostics_and_offers_only_valid_actions(stored, kind):
    from support.templates import render
    conn, _ = stored
    insert(conn, CAPTURED[1], run_id=500, report_id=500, kind=kind)
    saved = dict(reading.report(conn, 500))
    body = json.loads(saved["body"])
    html = render("report.html", report=saved, body=body, purpose=reading.report_run(conn, 500)["kind"],
                  rows={r["id"]: r for r in body["table"]}, fin=[], market=[], price=None,
                  comparison=reading.comparison(conn, saved), followups=[])
    assert ("研究诊断 · 用于核查研究方法" in html) == (kind == "diagnostic")
    assert ('name="parent_report_id"' in html) == (kind == "research")
    assert ('action="/reports/500/feedback"' in html) == (kind == "research")


REAL = json.loads((Path(__file__).parent / "data/valuation-warning-reports-20261105.json").read_text())["reports"]
FORECAST = json.loads((Path(__file__).parent / "data/k7a-forecast-report.json").read_text())["report"]


def scored_readers(conn, path, code):
    return {
        "load_reports": {r["id"] for r in validation.load_reports(str(path))},
        "load_forecasts": {r["report"] for r in validation.load_forecasts(str(path))},
        "load_agenda": {r["id"] for r in validation.load_agenda(str(path))},
        "zones": {r["id"] for r in zones.load_reports(str(path))},
        "prior": (lambda r: r and r["report_id"])(research._prior_report(conn, code, 10_000)),
    }


@pytest.mark.parametrize("kind, counted", [("diagnostic", False), ("research", True)])
def test_plain_research_shaped_run_is_scored_only_when_formal(tmp_path, kind, counted):
    # Not correction-shaped, so only the kind filter stands between it and every score.
    row = REAL[0]
    body = row["body"] | {"prior": {"report_id": 1, "period": "2026-06-30"}, "prior_status": {"risks": [], "checkpoints": []},
                          "table": FORECAST["body"]["table"], "checkpoints": FORECAST["body"]["checkpoints"]}
    conn = db.migrate_database(tmp_path / "app.db")
    insert(conn, {**row, "body": body, "passed": 1, "request": {"question": "现金流", "feedback": None}},
           run_id=700, report_id=700, kind=kind)
    conn.commit()
    seen = scored_readers(conn, tmp_path / "app.db", row["code"])
    conn.close()
    expected = {"load_reports": {700}, "load_forecasts": {700}, "load_agenda": {700}, "zones": {700}, "prior": 700}
    assert seen == (expected if counted else {key: None if key == "prior" else set() for key in expected})
