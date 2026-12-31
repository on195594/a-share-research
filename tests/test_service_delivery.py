"""Delivery contracts use local SQLite and captured source material, never a paid run."""
import json

import pytest

from a_share_research import db, service
from a_share_research.model_profile import PROFILE, PROFILE_PATH, judgment_identity, run_identity
from support.continuation import load
from support.delivery import FAILURE, SUCCESS, saved


def test_read_only_request_recovery_does_not_duplicate_or_restart(tmp_path):
    conn = db.migrate_database(tmp_path / "app.db")
    run = service.submit(conn, "600519", "lost response", question="现金流")
    before = conn.total_changes
    for identifiers in ({}, {"request_id": "lost response", "run_id": run}):
        with pytest.raises(service.RequestError, match="仅提供一个"):
            service.research_status(conn, **identifiers)
    view = service.research_status(conn, request_id="lost response", compact=False)
    assert view["id"] == run and view["status"] == "queued"
    assert view["budget"]["model_calls_recorded"] == 0
    assert view["budget"]["cost"] is None
    assert view["budget"]["model_call_limit"] == PROFILE.limits.model_calls
    assert conn.total_changes == before
    with pytest.raises(service.RequestError) as exc:
        service.research_status(conn, request_id="not submitted", compact=False)
    assert exc.value.status == 404
    assert service.submit(conn, "600519", "lost response", question="现金流") == run
    with pytest.raises(service.RequestError) as exc:
        service.submit(conn, "600519", "lost response", question="改了问题")
    assert exc.value.status == 409
    conn.close()


def test_compact_success_keeps_citations_and_drops_page_text(tmp_path):
    conn = db.migrate_database(tmp_path / "app.db")
    _, report = saved(conn)
    before = conn.total_changes
    small = service.report_view(conn, report, compact=True)
    assert small["report"]["summary"] == SUCCESS["body"]["summary"]
    assert set(small["evidence"]) == {"market_date", "material_sha256", "source_error", "sources"}
    assert set(small["evidence"]["sources"]["D0"]) == {"document", "pages_available", "state"}
    assert small["evidence"]["sources"]["D0"]["pages_available"]
    assert small["continuation"]["freshness_status"] == "historical_not_live_checked"
    assert small["continuation"]["financial_period"] == SUCCESS["period"]
    assert conn.total_changes == before
    conn.close()


def test_continuation_keeps_old_questions_separate_from_new_evidence(tmp_path):
    conn = db.migrate_database(tmp_path / "app.db")
    _, parent = saved(conn)
    _, child = saved(conn, parent=parent)
    view = service.report_view(conn, child, compact=True)["continuation"]
    assert view["parent_report_id"] == parent
    assert view["previous_checkpoints"] == SUCCESS["body"]["checkpoints"]
    assert view["previous_checkpoints_basis"] == "agenda_to_recheck_not_current_facts"
    assert view["table_changes"]["diff"]["disclosed"] == []
    assert view["table_changes"]["diff"]["revised"] == []  # Same tables do not invent a thesis change.
    assert view["baseline_status"] == "ready"
    conn.close()


@pytest.fixture
def records(tmp_path):
    conn = db.migrate_database(tmp_path / "records.db")
    load(conn)  # Captured production/K2 records, not a synthetic investment report.
    yield conn
    conn.close()


def row(conn, report_id):
    return conn.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()


def test_exception_without_report_retains_material_gaps_and_does_not_restart(records):
    run = row(records, 39)["run_id"]
    # Reconstruct only the material fields this read-only view uses from captured API evidence.
    material = {"data": {"extra": {key: FAILURE[key] for key in ("gaps", "announcement_searches")}}}
    records.execute("DELETE FROM reports WHERE id = 39")
    db.update_run(records, run, status="failed", material=json.dumps(material), error="调用超时")
    before = records.total_changes
    result = service.run_view(records, run_id=run)
    assert result["report_id"] is None and result["status"] == "failed"
    assert result["error"] == "调用超时"
    assert result["diagnostics"]["gaps"] == FAILURE["gaps"]
    assert result["diagnostics"]["gaps_basis"] == "material_snapshot"
    assert result["diagnostics"]["announcement_searches"] == FAILURE["announcement_searches"]
    assert "error 与 diagnostics.gaps" in result["diagnostics"]["next_step"]
    assert "已取证材料" not in result["diagnostics"]["next_step"]
    assert result["diagnostics"]["problems"] == []
    summary = service.research_status(records, run_id=run)
    assert summary["gaps"] == ["调用超时", *FAILURE["gaps"]]
    for view in (result, summary):
        assert not {"material", "report_body", "request", "identity", "material_gaps"} & view.keys()
    assert records.total_changes == before


def test_frozen_budget_and_models_survive_a_failed_run(tmp_path, monkeypatch):
    import hashlib

    conn = db.migrate_database(tmp_path / "app.db")
    run, report_id = saved(conn, passed=False)
    monkeypatch.delenv("GIT_COMMIT", raising=False)
    assert run_identity(12)["code_commit"] is None
    monkeypatch.setenv("GIT_COMMIT", "c" * 40)
    identity = run_identity(12)
    db.update_run(conn, run, identity=json.dumps(identity))
    # A recorded call with one non-public field, followed by a legacy call without identity.
    db.log_call(conn, run, "review", identity={"code_commit": identity["code_commit"], "private": True})
    db.log_call(conn, run, "review")
    full = service.report_view(conn, report_id)
    compact = service.report_view(conn, report_id, compact=True)
    assert full["model_calls"] == [{"code_commit": identity["code_commit"]}, None]
    assert not {"identity", "model_calls"} & compact.keys()
    assert compact["budget"]["model_calls_recorded"] == 2
    assert full["identity"]["profile_sha256"] == hashlib.sha256(PROFILE_PATH.read_bytes()).hexdigest()
    assert full["identity"]["code_commit"] == "c" * 40
    profile = json.loads(PROFILE_PATH.read_bytes())
    for stage, role in (("author", "author"), ("review", "reviewer")):
        assert full["identity"][role] == profile["roles"][profile["role_for"][stage]]
    # A report published from an earlier run must keep that run's original profile.
    archived = identity | {"profile_sha256": "b" * 64}
    judgment = judgment_identity(archived)
    assert judgment == {key: archived[key] for key in ("contract", "profile_sha256", "author", "reviewer")}
    assert service.run_view(conn, run_id=run)["budget"]["model_call_limit"] == 12
    conn.close()


def test_retry_run_preserves_independent_intent(tmp_path):
    conn = db.migrate_database(tmp_path / "retry-independent.db")
    ordinary = service.submit(conn, "600519", "ordinary-blind")
    ordinary_req = json.loads(conn.execute("SELECT request FROM runs WHERE id=?", (ordinary,)).fetchone()[0])
    assert "independent" not in ordinary_req

    ready_run = service.submit(conn, "600519", "ready:600519:2026-09-30", independent=True)
    ready_req = json.loads(conn.execute("SELECT request FROM runs WHERE id=?", (ready_run,)).fetchone()[0])
    assert ready_req == ordinary_req == {}

    db.update_run(conn, ready_run, status="failed")
    retried = service.retry_run(conn, ready_run)
    assert service.retry_run(conn, ready_run) == retried
    retried_req = json.loads(conn.execute("SELECT request FROM runs WHERE id=?", (retried,)).fetchone()[0])
    assert {r[0] for r in conn.execute("SELECT intent FROM runs WHERE id IN (?,?)", (retried, ready_run))} == {"blind_second_check"}
    assert retried_req == ready_req
    conn.close()


def test_ordinary_submit_still_rejects_a_reused_request_id_with_different_content(tmp_path):
    conn = db.migrate_database(tmp_path / "submit-conflict.db")
    service.submit(conn, "600519", "same-id")
    with pytest.raises(service.RequestError, match="请求编号已用于不同内容") as error:
        service.submit(conn, "600519", "same-id", independent=True)
    assert error.value.status == 409
    with pytest.raises(service.RequestError, match="请求编号已用于不同内容"):
        service.submit(conn, "600519", "same-id", question="分红")
    conn.close()


@pytest.mark.parametrize("extra", [{"parent_report_id": 11}, {"holdings_context": True}])
def test_independent_submit_rejects_prior_or_holdings_inputs(tmp_path, extra):
    conn = db.migrate_database(tmp_path / "independent-guard.db")
    load(conn)
    with pytest.raises(service.RequestError, match="独立盲研不能同时指定") as error:
        service.submit(conn, "600519", "ready:600519:guard", independent=True, **extra)
    assert error.value.status == 400
    assert conn.execute("SELECT count(*) FROM runs WHERE request_id='ready:600519:guard'").fetchone()[0] == 0
    conn.close()
