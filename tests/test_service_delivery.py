"""Delivery contracts use local SQLite and captured source material, never a paid run."""
import json

import pytest

from a_share_research.report import BlindSecondCheckRun, UserQuestionRun
from a_share_research import db, reading, service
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


def test_failed_result_exposes_problems_not_unreviewed_conclusions(tmp_path):
    conn = db.migrate_database(tmp_path / "app.db")
    run, report = saved(conn, passed=False)
    # Inject a real summary into a failed record to verify that unreviewed prose cannot leak.
    failed_body = json.loads(row(conn, report)["body"])
    failed_body["summary"] = SUCCESS["body"]["summary"]
    conn.execute("UPDATE reports SET body = ? WHERE id = ?", (json.dumps(failed_body), report))
    before = conn.total_changes
    view = service.report_view(conn, report, compact=True)
    assert view["passed"] is False
    assert "summary" not in view["report"]
    assert view["continuation"]["current_checkpoints"] == []
    assert view["diagnostics"]["status"] == "review_failed"
    assert view["diagnostics"]["problems"] == FAILURE["problems"]
    assert view["diagnostics"]["gaps"]
    assert service.run_view(conn, run_id=run)["diagnostics"] == view["diagnostics"]
    assert service.research_status(conn, request_id="request-None-False")["status"] == "failed"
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


@pytest.mark.parametrize(("request_id", "kind"), [
    ("scan-1-600519", "research"), ("batch-7-600519.SH", "research"), ("web-retry:18", "research"),
    ("ready:600519:2026-09-30", "research"),
    ("old-price", "price"), ("old-diagnostic", "diagnostic"),
])
def test_caller_can_use_a_request_id_already_owned_by_a_system_run(records, request_id, kind):
    if kind == "research":
        system_run = db.create_run(records, row(records, 11)["code"], request_id, **UserQuestionRun().db_fields())
    else:
        system_run = records.execute(
            "INSERT INTO runs(kind, intent, code, request_id, status, created_at, request) VALUES (?, ?, ?, ?, 'queued', ?, '{}')",
            (kind, kind, row(records, 11)["code"], request_id, db.now()),
        ).lastrowid
    with pytest.raises(service.RequestError) as error:
        service.research_status(records, requester="web-owner", request_id=request_id)
    assert error.value.status == 404
    run = service.request_feedback(records, "web-owner", 11, request_id, "summary", "请核对摘要依据。")["run_id"]
    assert run != system_run
    assert service.research_status(records, requester="web-owner", request_id=request_id)["id"] == run


def test_compact_comparison_matches_shared_owner_on_real_records(records):
    before = records.total_changes
    for child, parent in [(9, 8), (12, 11), (39, 37)]:
        compact = service.report_view(records, child, compact=True)
        full = service.report_view(records, child)
        assert len(json.dumps(compact)) < len(json.dumps(full))
        actual = compact["continuation"]
        expected = reading.comparison(records, row(records, child))
        assert actual["parent_report_id"] == parent
        assert actual["table_changes"] == {k: expected[k] for k in ("diff", "excluded", "missing")}
        old = row(records, parent)
        old_body = json.loads(old["body"])
        assert actual["baseline_status"] == "ready"
        assert actual["baseline"]["generated_at"] == old["created_at"]
        assert actual["baseline"]["market_date"] == old_body.get("market_date")
        assert actual["baseline"]["document"] == old_body.get("document")
        assert actual["baseline"]["announcement_searches"] == old_body.get("announcement_searches", [])
        assert actual["baseline"]["financial_period"] == max([old["period"], *service._table_periods(old_body)])
    assert records.total_changes == before


@pytest.mark.parametrize("damage", ["different_unit", "null_table"])
def test_compact_legacy_and_incompatible_rows_are_excluded_not_compared(records, damage):
    old_body = json.loads(row(records, 37)["body"])
    body = json.loads(row(records, 39)["body"])
    common = next(r for r in body["table"] if r["id"].startswith("T.")
                  and any(o["id"] == r["id"] for o in old_body["table"]))
    if damage == "different_unit":
        common["unit"] = "不同单位"
    else:
        body["table"] = None
    records.execute("UPDATE reports SET body = ? WHERE id = 39", (json.dumps(body),))
    before = records.total_changes
    actual = service.report_view(records, 39, compact=True)["continuation"]["table_changes"]
    if damage == "different_unit":
        assert common["label"] in actual["excluded"]
    else:
        assert "reason" in actual and "diff" not in actual
    assert records.total_changes == before


@pytest.mark.parametrize("state", ["ready", "failed", "not_ready", "missing", "not_same_code", "conflict"])
def test_baseline_state_is_explicit_even_without_checkpoints(records, state):
    old = row(records, 37)
    body = json.loads(old["body"])
    body.pop("checkpoints", None)
    records.execute("UPDATE reports SET body = ? WHERE id = 37", (json.dumps(body),))
    if state == "failed":
        records.execute("UPDATE reports SET passed = 0 WHERE id = 37")
        records.execute("UPDATE runs SET status = 'failed' WHERE id = ?", (old["run_id"],))
    elif state == "not_ready":
        records.execute("UPDATE runs SET status = 'running' WHERE id = ?", (old["run_id"],))
    elif state == "missing":
        records.execute("DELETE FROM reports WHERE id = 37")
    elif state == "not_same_code":
        records.execute("UPDATE reports SET code = '600519.SH' WHERE id = 37")
    elif state == "conflict":
        new = row(records, 39)
        body = json.loads(new["body"])
        body["parent_report_id"] = 12
        records.execute("UPDATE reports SET body = ? WHERE id = 39", (json.dumps(body),))
        records.execute("UPDATE runs SET request = ? WHERE id = ?",
                        (json.dumps({"parent_report_id": 37}), new["run_id"]))
    before = records.total_changes
    view = service.report_view(records, 39, compact=True)["continuation"]
    assert view["baseline_status"] == state
    assert view["previous_checkpoints"] == []
    if state != "ready":
        assert "diff" not in view["table_changes"] and view["table_changes"]["reason"]
    assert records.total_changes == before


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
    assert "material" not in result and "report_body" not in result
    assert records.total_changes == before


def test_legacy_json_null_request_and_material_are_readable(records):
    run = row(records, 39)["run_id"]
    db.update_run(records, run, request="null", material="null")
    before = records.total_changes
    assert service.report_view(records, 39)["question"] == ""
    assert service.report_view(records, 39, compact=True)["question"] == ""
    assert service.run_view(records, run_id=run)["diagnostics"]["gaps"]
    assert records.total_changes == before


def test_explicit_feedback_retry_and_read_only_recovery_coexist(records):
    # Captured report 12/run 18 carries the original feedback; use the same failed
    # lifecycle transition as the upstream retry tests, without running a worker.
    records.execute("UPDATE reports SET passed = 0 WHERE id = 12")
    records.execute("UPDATE runs SET status = 'failed' WHERE id = 18")
    original = service.feedback_retry_payload(records.execute("SELECT * FROM runs WHERE id = 18").fetchone())
    retried = service.retry_feedback(records, 18)
    assert service.retry_feedback(records, 18) == retried
    before = records.total_changes
    view = service.research_status(records, run_id=retried, compact=False)
    assert view["id"] == retried and view["status"] == "queued"
    assert view["budget"]["automatic_paid_restart"] is False
    assert records.total_changes == before
    saved_request = json.loads(records.execute("SELECT request FROM runs WHERE id = ?", (retried,)).fetchone()[0])
    assert saved_request["feedback"] == original["feedback"]
    assert saved_request["parent_report_id"] == original["parent_report_id"]
    assert service.report_view(records, 12, compact=True)["passed"] is False
    assert records.total_changes == before


def test_run_budget_records_observed_calls_without_claiming_cost(records):
    run = row(records, 39)["run_id"]
    db.log_call(records, run, "review", "local diagnostic fixture")
    before = records.total_changes
    observed = service.run_budget(records, run)
    assert observed["scope"] == "run" and observed["run_id"] == run
    assert observed["model_calls_recorded"] == 1 and observed["cost"] is None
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
    db.log_call(conn, run, "review", "review", identity={"code_commit": identity["code_commit"], "private": True})
    db.log_call(conn, run, "review", "review")
    full = service.report_view(conn, report_id)
    compact = service.report_view(conn, report_id, compact=True)
    assert full["model_calls"] == [{"code_commit": identity["code_commit"]}, None]
    assert not {"identity", "model_calls"} & compact.keys()
    assert compact["budget"]["model_calls_recorded"] == 2
    assert full["identity"]["profile_sha256"] == hashlib.sha256(PROFILE_PATH.read_bytes()).hexdigest()
    assert full["identity"]["code_commit"] == "c" * 40
    profile = json.loads(PROFILE_PATH.read_bytes())
    for stage, role in (("explore", "author"), ("review", "reviewer")):
        assert full["identity"][role] == profile["roles"][profile["role_for"][stage]]
    # A report published from an earlier run must keep that run's original profile.
    archived = identity | {"profile_sha256": "b" * 64}
    judgment = judgment_identity(archived)
    assert judgment == {key: archived[key] for key in ("contract", "profile_sha256", "author", "reviewer")}
    assert service.run_view(conn, run_id=run)["budget"]["model_call_limit"] == 12
    conn.close()


def test_compact_existing_fields_keep_their_captured_values(records):
    # Retained wire fields keep their original values across contract changes.
    legacy = ("verdict", "summary", "valuation", "valuation_calc", "stance", "stance_calc",
              "answer", "open_questions", "prior", "prior_status", "risks", "business", "financial",
              "methods", "checkpoints")
    for row in records.execute("SELECT id, body FROM reports WHERE passed=1"):
        original = json.loads(row["body"])
        actual = service.report_view(records, row["id"], compact=True)["report"]
        assert {k: actual[k] for k in legacy if k in actual} == {k: original[k] for k in legacy if k in original}
        assert set(actual) - set(legacy) <= {"judgment", "schema_version"}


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



@pytest.mark.parametrize("original_independent", [False, True])
def test_retry_run_reuses_an_existing_retry_across_independent_serialization(tmp_path, original_independent):
    # Contract 24 images omit "independent" while 25+ write it, so a retry created on one side of a
    # rollback or upgrade carries a request the other side would rebuild differently.
    conn = db.migrate_database(tmp_path / "retry-crossversion.db")
    original = service.submit(conn, "600519", "ready:600519:2026-09-30", independent=original_independent)
    db.update_run(conn, original, status="failed")
    other_version = {"question": "", "parent_report_id": None, "feedback": None}
    if not original_independent:
        other_version["independent"] = True
    retried = db.create_run(conn, "600519", f"web-retry:{original}",
                            **(UserQuestionRun() if original_independent else BlindSecondCheckRun()).db_fields())
    db.update_run(conn, retried, request=json.dumps(other_version))
    conn.execute("INSERT INTO scans(id, status, requested_at) VALUES (1, 'done', ?)", (db.now(),))
    conn.execute("INSERT INTO scan_events(scan_id, code, doc_key, title, announced, url, kind, severity, detected_at,"
                 " action, run_id) VALUES (1, '600519', 'doc', '公告', '2026-12-01', 'https://example.invalid/a.pdf',"
                 " 'major_risk', 2, ?, 'queued_review', ?)", (db.now(), original))
    runs = conn.execute("SELECT count(*) FROM runs").fetchone()[0]

    assert service.retry_run(conn, original) == retried
    assert service.retry_run(conn, original) == retried
    assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == runs
    assert conn.execute("SELECT run_id FROM scan_events").fetchone()[0] == retried
    assert json.loads(conn.execute("SELECT request FROM runs WHERE id=?", (retried,)).fetchone()[0]) == other_version
    conn.close()


@pytest.mark.parametrize("owner", ["price", "other_company"])
def test_retry_run_rejects_a_retry_key_owned_by_another_task(tmp_path, owner):
    conn = db.migrate_database(tmp_path / "retry-owner.db")
    original = service.submit(conn, "600519", "blind-600519")
    db.update_run(conn, original, status="failed")
    key = f"web-retry:{original}"
    if owner == "price":
        conn.execute(
            "INSERT INTO runs(kind, intent, code, request_id, status, created_at, request) VALUES ('price', 'price', '600519', ?, 'queued', ?, '{}')",
            (key, db.now()),
        )
    else:
        service.submit(conn, "000858", key)
    with pytest.raises(service.RequestError, match="重试编号已用于不同任务") as error:
        service.retry_run(conn, original)
    assert error.value.status == 409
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


@pytest.mark.parametrize("extra", [{"parent_report_id": 11}, {"feedback": {"location": "summary", "text": "核查"}},
                                   {"holdings_context": True}])
def test_independent_submit_rejects_prior_feedback_or_holdings_inputs(tmp_path, extra):
    conn = db.migrate_database(tmp_path / "independent-guard.db")
    load(conn)
    with pytest.raises(service.RequestError, match="独立盲研不能同时指定") as error:
        service.submit(conn, "600519", "ready:600519:guard", independent=True, **extra)
    assert error.value.status == 400
    assert conn.execute("SELECT count(*) FROM runs WHERE request_id='ready:600519:guard'").fetchone()[0] == 0
    conn.close()


def test_report_view_continuation_and_run_view_read_body_without_material_and_fallback_when_absent(tmp_path):
    from support.continuation import insert_captured_report
    from support.reports import MATERIAL

    conn = db.migrate_database(tmp_path / "body-first.db")
    primary_doc = MATERIAL.doc.info()
    primary_pages = sorted(MATERIAL.pages)
    supp_doc = {
        "code": SUCCESS["code"], "title": "关于回购股份进展公告", "period": SUCCESS["period"],
        "announced": "2026-10-15", "url": "https://static.cninfo.com.cn/finalpage/2026-10-15/1220000001.PDF",
        "sha256": "1" * 64,
    }
    methods = [{"id": "m-cashflow", "title": "现金流核对"}]
    searches = [{"query": "回购", "days": 365, "count": 1}]
    gaps = ["未披露分产品产能利用率"]

    # 1) New report with u.material = NULL and no material_sha256 / review_binding.
    body = {k: v for k, v in SUCCESS["body"].items() if k not in {"material_sha256", "replay_of", "review_binding"}}
    body |= {
        "document": primary_doc,
        "pages": primary_pages,
        "methods_used": methods,
        "announcement_searches": searches,
        "gaps": gaps,
        "sources": {
            "D0": {"document": primary_doc, "pages": primary_pages},
            "D1": {"document": supp_doc, "pages": [1, 2]},
        },
    }
    run_id = service.submit(conn, SUCCESS["code"], "no-material-run")
    insert_captured_report(conn, run_id, SUCCESS["code"], SUCCESS["name"], SUCCESS["period"], True,
                           SUCCESS["verdict"], body)
    db.update_run(conn, run_id, status="done", finished_at=db.now(), material=None)
    report_id = conn.execute("SELECT id FROM reports WHERE run_id = ?", (run_id,)).fetchone()[0]

    full = service.report_view(conn, report_id, compact=False)
    assert full["evidence"]["material_sha256"] is None
    assert full["evidence"]["methods_used"] == methods
    assert set(full["evidence"]["sources"]) == {"D0", "D1"}
    assert full["evidence"]["sources"]["D0"]["read_pages"] == primary_pages
    assert full["evidence"]["sources"]["D1"]["read_pages"] == [1, 2]
    assert full["coverage"]["missing"] == gaps
    assert full["coverage"]["announcement_searches"] == searches
    assert full["diagnostics"]["review_binding"] is None
    assert full["diagnostics"]["gaps"] == gaps and full["diagnostics"]["gaps_basis"] == "report"
    assert full["diagnostics"]["announcement_searches"] == searches

    compact = service.report_view(conn, report_id, compact=True)
    assert compact["evidence"]["material_sha256"] is None
    assert set(compact["evidence"]["sources"]) == {"D0", "D1"}
    assert compact["coverage"]["missing"] == gaps
    assert compact["coverage"]["announcement_searches"] == searches
    assert compact["diagnostics"]["review_binding"] is None
    assert compact["continuation"]["announcement_searches"] == searches
    titles = [d["title"] for d in compact["continuation"]["disclosures"]]
    assert titles == [supp_doc["title"], primary_doc["title"]]

    run_status = service.run_view(conn, run_id=run_id)
    assert run_status["diagnostics"]["gaps"] == gaps
    assert run_status["diagnostics"]["gaps_basis"] == "report"
    assert run_status["diagnostics"]["announcement_searches"] == searches
    assert run_status["diagnostics"]["review_binding"] is None

    # 2) Historical report lacking those keys in body still falls back to u.material.data.extra.
    legacy_body = {
        k: v for k, v in SUCCESS["body"].items()
        if k not in {"methods_used", "announcement_searches", "gaps", "sources", "material_sha256", "review_binding"}
    } | {"document": primary_doc, "pages": primary_pages}
    legacy_run = service.submit(conn, SUCCESS["code"], "legacy-fallback-run")
    insert_captured_report(conn, legacy_run, SUCCESS["code"], SUCCESS["name"], SUCCESS["period"], True,
                           SUCCESS["verdict"], legacy_body)
    legacy_material = {
        "version": 2,
        "sha256": "2" * 64,
        "data": {
            "doc": primary_doc,
            "pages": {},
            "extra": {
                "methods_used": methods,
                "announcement_searches": searches,
                "gaps": gaps,
                "sources": {"D1": {"document": supp_doc, "pages": {}}},
            },
        },
    }
    db.update_run(conn, legacy_run, status="done", finished_at=db.now(),
                  material=json.dumps(legacy_material, ensure_ascii=False))
    legacy_report = conn.execute("SELECT id FROM reports WHERE run_id = ?", (legacy_run,)).fetchone()[0]

    legacy_full = service.report_view(conn, legacy_report, compact=False)
    assert legacy_full["evidence"]["methods_used"] == methods
    assert legacy_full["coverage"]["missing"] == gaps
    assert legacy_full["coverage"]["announcement_searches"] == searches
    legacy_compact = service.report_view(conn, legacy_report, compact=True)
    assert legacy_compact["continuation"]["announcement_searches"] == searches
    assert [d["title"] for d in legacy_compact["continuation"]["disclosures"]] == [
        supp_doc["title"], primary_doc["title"],
    ]
    legacy_run_status = service.run_view(conn, run_id=legacy_run)
    assert legacy_run_status["diagnostics"]["gaps"] == gaps
    assert legacy_run_status["diagnostics"]["gaps_basis"] == "material_snapshot"
    assert legacy_run_status["diagnostics"]["announcement_searches"] == searches

    # 3) Explicit empty fields in reports.body take precedence over non-empty historical u.material.
    explicit_empty_body = legacy_body | {
        "methods_used": [], "announcement_searches": [], "gaps": [], "sources": {},
    }
    empty_run = service.submit(conn, SUCCESS["code"], "body-precedence-run")
    insert_captured_report(conn, empty_run, SUCCESS["code"], SUCCESS["name"], SUCCESS["period"], True,
                           SUCCESS["verdict"], explicit_empty_body)
    db.update_run(conn, empty_run, status="done", finished_at=db.now(),
                  material=json.dumps(legacy_material, ensure_ascii=False))
    empty_report = conn.execute("SELECT id FROM reports WHERE run_id = ?", (empty_run,)).fetchone()[0]
    empty_full = service.report_view(conn, empty_report, compact=False)
    assert empty_full["evidence"]["methods_used"] == []
    assert empty_full["coverage"]["missing"] == []
    assert empty_full["coverage"]["announcement_searches"] == []
    empty_compact = service.report_view(conn, empty_report, compact=True)
    assert empty_compact["continuation"]["announcement_searches"] == []
    assert [d["title"] for d in empty_compact["continuation"]["disclosures"]] == [primary_doc["title"]]
    conn.close()
