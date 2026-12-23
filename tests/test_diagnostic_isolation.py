"""Historical diagnostics keep their evidence but never count as formal research."""

import json
from pathlib import Path

import pytest

from a_share_research import db, reading, research, service, worker
from a_share_research.research_tools import method_catalog, research_methods
from support import offline_scoring

offline = offline_scoring.load()

CAPTURED = json.loads((Path(__file__).parent / "data/research-methods.json").read_text())["reports"]
CODE = CAPTURED[0]["code"]


def insert(conn, row, *, run_id, report_id, kind="research", request=None):
    payload = row["request"] if request is None else request
    conn.execute("INSERT INTO runs(id,kind,code,status,created_at,intent,request) VALUES (?,?,?,?,?,?,?)",
                 (run_id, kind, row["code"], "done", row["created_at"], kind if kind == "diagnostic" else "feedback" if (payload or {}).get("feedback") else "user_question",
                  json.dumps(payload)))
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
        "load_reports": [r["id"] for r in offline.load_reports(str(path))],
        "load_forecasts": [r["report"] for r in offline.load_forecasts(str(path))],
        "load_agenda": [r["id"] for r in offline.load_agenda(str(path))],
        "zones": [r["id"] for r in offline.load_zone_reports(str(path))],
        "latest": [r["id"] for r in reading.latest_reports(conn)],
        "stock_reports": [r["id"] for r in reading.stock_reports(conn, CODE)],
        "prior": (lambda r: r and r["report_id"])(research._prior_report(conn, CODE, 10_000)),
        "context": [c["report_id"] for c in research._research_context(conn, CODE, None)],
        "methods": [m["report_id"] for m in research_methods(conn, "现金流 口径")],
        "method_catalog": method_catalog(conn),
    }


def test_diagnostic_changes_no_formal_reader(stored):
    conn, path = stored
    before = consumers(conn, path)
    # A later correction-shaped diagnostic is the worst case: it reads as the newest report and a method source.
    insert(conn, CAPTURED[1], run_id=500, report_id=500, kind="diagnostic")
    conn.commit()
    assert consumers(conn, path) == before
    assert conn.execute("SELECT passed FROM reports WHERE id=500").fetchone()["passed"] == 1  # evidence is kept


def _legacy_run(conn, code, kind, request_id=None, *, status="queued", request=None):
    return conn.execute(
        "INSERT INTO runs(kind,intent,code,request_id,status,created_at,request) VALUES (?,?,?,?,?,?,?)",
        (kind, kind, code, request_id, status, db.now(), json.dumps({} if request is None else request)),
    ).lastrowid


def test_diagnostic_is_not_a_base_for_formal_followups_and_stays_readable_by_id(stored):
    conn, _ = stored
    insert(conn, CAPTURED[1], run_id=500, report_id=500, kind="diagnostic")
    with pytest.raises(service.RequestError, match="诊断结果"):
        service.submit(conn, CODE[:6], "follow-up", parent_report_id=500, question="继续")
    with pytest.raises(service.RequestError, match="该类任务已下线") as error:
        service.run_view(conn, run_id=500)
    assert error.value.status == 410
    assert service.report_view(conn, 500)["purpose"] == "diagnostic"
    assert service.report_view(conn, CAPTURED[0]["id"])["purpose"] == "research"


def test_formal_submission_cannot_reuse_a_diagnostic_request(stored):
    conn, _ = stored
    payload = {'question': '核查缺口', 'parent_report_id': None, 'feedback': None}
    _legacy_run(conn, CODE[:6], "diagnostic", "diag-1", status="done", request=payload)
    with pytest.raises(service.RequestError):
        service.submit(conn, CODE[:6], 'diag-1', question='核查缺口')


def test_worker_never_selects_legacy_diagnostics(stored):
    conn, _ = stored
    _legacy_run(conn, CODE, "diagnostic", "legacy")
    _legacy_run(conn, CODE, "price", "legacy-price")
    assert worker.claim_run(conn, "diagnostic") is None
    assert worker.claim_run(conn, "price") is None
    assert worker.claim_run(conn, "research") is None
    formal = service.submit(conn, CODE[:6], "formal-1", question="现金流")
    assert worker.claim_run(conn, "research")["id"] == formal


REAL = json.loads((Path(__file__).parent / "data/valuation-warning-reports-20261105.json").read_text())["reports"]
FORECAST = json.loads((Path(__file__).parent / "data/k7a-forecast-report.json").read_text())["report"]


def scored_readers(conn, path, code):
    return {
        "load_reports": {r["id"] for r in offline.load_reports(str(path))},
        "load_forecasts": {r["report"] for r in offline.load_forecasts(str(path))},
        "load_agenda": {r["id"] for r in offline.load_agenda(str(path))},
        "zones": {r["id"] for r in offline.load_zone_reports(str(path))},
        "prior": (lambda r: r and r["report_id"])(research._prior_report(conn, code, 10_000)),
    }


@pytest.mark.parametrize("kind, counted", [("diagnostic", False), ("research", True)])
def test_plain_research_shaped_run_is_scored_only_when_formal(tmp_path, kind, counted):
    # Not correction-shaped, so only the kind filter stands between it and every score.
    row = REAL[0]
    body = row["body"] | {"prior": {"report_id": 1, "period": "2026-06-30"}, "prior_status": [],
                          "table": FORECAST["body"]["table"], "checkpoints": FORECAST["body"]["checkpoints"]}
    conn = db.migrate_database(tmp_path / "app.db")
    insert(conn, {**row, "body": body, "passed": 1, "request": {"question": "现金流", "feedback": None}},
           run_id=700, report_id=700, kind=kind)
    conn.commit()
    seen = scored_readers(conn, tmp_path / "app.db", row["code"])
    conn.close()
    expected = {"load_reports": {700}, "load_forecasts": {700}, "load_agenda": {700}, "zones": {700}, "prior": 700}
    assert seen == (expected if counted else {key: None if key == "prior" else set() for key in expected})
