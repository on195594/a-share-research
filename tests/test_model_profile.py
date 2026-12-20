"""Runtime DATA_DIR/models.json override, snapshot freezing, error classification and runner parity."""

import hashlib
import json
import subprocess
from copy import deepcopy
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from pydantic import ValidationError

from a_share_research import capital_decide, capital_recommendations, db, model_profile, research, runner_process, worker
from a_share_research.model_profile import PROFILE, PROFILE_PATH

_DEFAULT_SHA256 = hashlib.sha256(PROFILE_PATH.read_bytes()).hexdigest()
from support import memos
from support.reports import MATERIAL
from support.web import models_form


def _override_file() -> Path:
    db.DATA.mkdir(parents=True, exist_ok=True)
    return db.DATA / "models.json"


def _models_form(client):
    return models_form(client.get("/connections"))


def _revoke(client, target: str) -> dict:
    form = _models_form(client)
    return {"csrf": form["csrf"], "models_revision": form["models_revision"], "revoke": target}


def test_override_follows_db_data_merges_validates_and_preserves_default_hash(tmp_path, monkeypatch):
    # External DATA_DIR must not leak into tests once db.DATA is isolated by conftest.
    external = tmp_path / "external-prod-data"
    external.mkdir()
    bad_author = PROFILE.roles["author"].model_dump() | {"reasoning": "low"}
    (external / "models.json").write_text(json.dumps({"author": bad_author}), encoding="utf-8")
    monkeypatch.setenv("DATA_DIR", str(external))

    base = model_profile.load_active()
    assert base.profile == PROFILE
    assert base.sha256 == _DEFAULT_SHA256
    assert base.raw == PROFILE_PATH.read_bytes()
    assert base.override_used is False

    override = _override_file()
    # Equivalent override with different formatting keeps default sha256 and override_used=False.
    override.write_text(json.dumps({
        "author": PROFILE.roles["author"].model_dump(),
        "reviewer": PROFILE.roles["reviewer"].model_dump(),
    }, indent=4), encoding="utf-8")
    eq = model_profile.load_active()
    assert eq == base

    # Single-role override merges author, preserves default reviewer, and produces canonical bytes.
    new_author = PROFILE.roles["author"].model_dump() | {"reasoning": "high"}
    override.write_text(json.dumps({"author": new_author}), encoding="utf-8")
    active = model_profile.load_active()
    assert active.override_used is True
    assert active.profile.roles["author"].reasoning == "high"
    assert active.profile.roles["reviewer"] == PROFILE.roles["reviewer"]
    assert active.profile.roles["portfolio"] == PROFILE.roles["portfolio"]
    assert active.profile.roles["capital"] == PROFILE.roles["author"]
    assert active.sha256 != _DEFAULT_SHA256
    assert active.sha256 == hashlib.sha256(active.raw).hexdigest()

    # A portfolio-only override leaves research, review and capital decisions on their own models.
    override.write_text(json.dumps({"portfolio": new_author}))
    isolated = model_profile.load_active()
    assert isolated.profile.roles == PROFILE.roles | {"portfolio": model_profile.Model(**new_author)}
    assert isolated.sha256 not in (_DEFAULT_SHA256, active.sha256)

    # Invalid overrides are rejected at the boundary.
    for bad in ({}, {"author": new_author, "extra": 1}, {"author": new_author | {"reasoning": "extreme"}}):
        override.write_text(json.dumps(bad), encoding="utf-8")
        with pytest.raises(ValidationError):
            model_profile.load_active()


def test_profile_file_reuses_default_and_cleans_up_temp_on_error():
    default = model_profile.load_active()
    with runner_process._profile_file(default.raw) as path:
        assert path == PROFILE_PATH

    new_author = PROFILE.roles["author"].model_dump() | {"reasoning": "high"}
    _override_file().write_text(json.dumps({"author": new_author}), encoding="utf-8")
    active = model_profile.load_active()

    captured = None
    with pytest.raises(RuntimeError, match="boom"):
        with runner_process._profile_file(active.raw) as path:
            captured = path
            assert path != PROFILE_PATH and path.exists()
            assert hashlib.sha256(path.read_bytes()).hexdigest() == active.sha256
            raise RuntimeError("boom")
    assert captured is not None and not captured.exists()


def test_research_and_capital_freeze_active_snapshot_and_classify_errors(tmp_path, monkeypatch):
    conn = db.migrate_database(tmp_path / "app.db")
    new_author = PROFILE.roles["author"].model_dump() | {"reasoning": "high"}
    override = _override_file()
    override.write_text(json.dumps({"author": new_author}), encoding="utf-8")
    active = model_profile.load_active()

    run_id = db.create_run(conn, MATERIAL.code)

    def gather(code):
        override.write_text("{broken json", encoding="utf-8")
        return deepcopy(MATERIAL)

    monkeypatch.setattr(research, "gather", gather)

    def reviewed(session):
        assert session.profile_sha256 == active.sha256
        assert session.active_profile == active
        memos.reviewed(session)

    monkeypatch.setattr(research.runner_process, "run_research", reviewed)
    research.execute(conn, run_id)
    frozen = json.loads(conn.execute("SELECT identity FROM runs WHERE id=?", (run_id,)).fetchone()[0])
    body = json.loads(conn.execute("SELECT body FROM reports WHERE run_id=?", (run_id,)).fetchone()[0])
    assert frozen["profile_sha256"] == active.sha256
    assert "material_sha256" not in frozen
    assert "material_sha256" not in body and "review_binding" not in body
    assert frozen["author"]["reasoning"] == "high"
    assert frozen["reviewer"] == PROFILE.roles["reviewer"].model_dump()
    assert "capital" not in frozen and "capital" not in body["judgment"]
    assert body["judgment"]["profile_sha256"] == active.sha256
    assert body["judgment"]["author"]["reasoning"] == "high"

    # Capital decision freezes the active model profile in run_one() BEFORE fetching market data/material,
    # while computing the run deadline AFTER prepare() returns.
    import inspect
    from types import SimpleNamespace
    from a_share_research import api_keys
    assert "deadline" not in inspect.signature(capital_decide.CapitalSession.__init__).parameters
    owner_key = api_keys.authenticate(conn, api_keys.create(conn, "capital-freeze", role="owner"))
    override.write_text(json.dumps({"author": new_author}), encoding="utf-8")
    req_id = capital_recommendations.task_key("scope", "2026-12-01")
    conn.execute("""INSERT INTO capital_decision_tasks(request_id, scope, close_day, created_by, created_at, status, calls)
                    VALUES (?, 'scope', '2026-12-01', ?, ?, 'queued', '[]')""", (req_id, owner_key.key_id, db.now()))

    clock = [1000.0]
    monkeypatch.setattr(capital_decide.time, "monotonic", lambda: clock[0])

    def prepare_mutating_models(connection):
        override.write_text("{broken json", encoding="utf-8")
        # Even if prepare_session() takes longer than run_seconds, the runner deadline starts when prepare_session() finishes.
        clock[0] += active.profile.limits.run_seconds + 600.0
        return SimpleNamespace(account_scope="scope"), {}, {
            "close_day": "2026-12-01", "snapshot": {"candidate_closes": {}}, "candidates": [],
        }, None

    seen_capital = []

    def check_capital(session):
        context = session._context()
        assert context["role"] == "capital"
        seen_capital.append((session.active_profile, context["profile_sha256"],
                             session.deadline, context["remaining_ms"]))
        session.finished = True

    monkeypatch.setattr(capital_decide.capital_material, "prepare_session", prepare_mutating_models)
    monkeypatch.setattr(capital_decide.runner_process, "run_fast", check_capital)
    monkeypatch.setattr(capital_decide.capital_scoring, "tick", lambda *a, **kw: None)
    assert worker.run_once(conn, 'fast') is True
    expected_deadline = clock[0] + active.profile.limits.run_seconds
    assert seen_capital == [(active, active.sha256, expected_deadline, active.profile.limits.run_seconds * 1000)]

    # When models.json is already invalid before run_one(), capital decision fails without calling prepare_session().
    conn.execute("""INSERT INTO capital_decision_tasks(request_id, scope, close_day, created_by, created_at, status, calls)
                    VALUES (?, 'scope', '2026-12-02', ?, ?, 'queued', '[]')""",
                 (capital_recommendations.task_key("scope", "2026-12-02"), owner_key.key_id, db.now()))
    monkeypatch.setattr(capital_decide.capital_material, "prepare_session",
                        lambda c: pytest.fail("prepare_session must not run when models.json is already invalid"))
    assert worker.run_once(conn, 'fast') is True
    cap_row = conn.execute("SELECT status, error FROM capital_decision_tasks ORDER BY id DESC LIMIT 1").fetchone()
    assert cap_row["status"] == "failed" and "模型配置无效" in cap_row["error"]

    broken_run = db.create_run(conn, MATERIAL.code)
    research.execute(conn, broken_run)
    row = conn.execute("SELECT status, error, identity FROM runs WHERE id=?", (broken_run,)).fetchone()
    failure = json.loads(row["identity"])["failure"]
    assert row["status"] == "failed"
    assert failure["category"] == "pipeline_error"
    assert "模型配置无效" in row["error"]

    # Resuming an interrupted run after model configuration changed must fail rather than mix models.
    override.unlink()
    resumed = db.create_run(conn, MATERIAL.code)
    db.update_run(conn, resumed, identity=json.dumps({"profile_sha256": active.sha256}))
    research.execute(conn, resumed)
    resumed_row = conn.execute("SELECT status, error, identity FROM runs WHERE id=?", (resumed,)).fetchone()
    assert resumed_row["status"] == "failed"
    assert json.loads(resumed_row["identity"])["failure"]["category"] == "pipeline_error"
    assert "模型配置已变更" in resumed_row["error"]
    conn.close()


def test_cli_inspect_and_candidate_file_validation(tmp_path, capsys):
    broken = tmp_path / "broken.json"
    broken.write_text(json.dumps({"announcement_label": {"provider": "private-invalid-provider"}}))
    with pytest.raises(SystemExit):
        model_profile.main(["--file", str(broken)])
    error = capsys.readouterr().err
    assert "announcement_label" in error and "private-invalid-provider" not in error

    # Equivalent candidate reports override_active=False and default source.
    eq_file = tmp_path / "eq.json"
    eq_file.write_text(json.dumps({"author": PROFILE.roles["author"].model_dump()}), encoding="utf-8")
    model_profile.main(["--file", str(eq_file)])
    summary = json.loads(capsys.readouterr().out)
    assert summary["override_active"] is False
    assert summary["source"] == str(PROFILE_PATH)
    assert summary["profile_sha256"] == _DEFAULT_SHA256

    # Divergent candidate reports override_active=True and candidate path.
    cand_file = tmp_path / "cand.json"
    new_author = PROFILE.roles["author"].model_dump() | {"reasoning": "high"}
    cand_file.write_text(json.dumps({"author": new_author}), encoding="utf-8")
    model_profile.main(["--file", str(cand_file)])
    cand_summary = json.loads(capsys.readouterr().out)
    assert cand_summary["override_active"] is True
    assert cand_summary["source"] == str(cand_file)
    assert cand_summary["author"]["reasoning"] == "high"
    assert cand_summary["portfolio"] == PROFILE.roles["portfolio"].model_dump()
    assert cand_summary["profile_sha256"] != _DEFAULT_SHA256


@pytest.mark.parametrize("overrides", [
    pytest.param({"author": {"model": "gpt-4o", "reasoning": "high"}}, id="author-only"),
    pytest.param({"capital": {"model": "gpt-4o-mini", "reasoning": "low"}}, id="capital-only"),
    pytest.param({"reviewer": {"reasoning": "medium"}, "portfolio": {"reasoning": "low"}}, id="legacy"),
    pytest.param({"announcement_label": {"provider": "openai", "model": "gpt-4.1-mini", "reasoning": "low", "max_tokens": 8000}}, id="announcement-label-only"),
    pytest.param({"classifiers": {"support": {"provider": "openrouter", "model": "~liquid/d1-latest"}}}, id="support-classifier-only"),
    pytest.param({"classifiers": {"issues": {"provider": "openrouter", "model": "~liquid/d1-latest"}}}, id="issues-classifier-only"),
])
def test_web_cli_and_node_read_same_profile(tmp_path, server, capsys, overrides, local_pi):
    root = Path(__file__).resolve().parents[1]
    _, client, url = server
    origin = {"Origin": url}
    assert client.post("/auth/dev", headers=origin).status_code == 303
    roles = {role: model.model_dump() for role, model in PROFILE.roles.items()}
    default_classifiers = {k: v.model_dump() for k, v in PROFILE.classifiers.items()}
    assert roles["capital"] == roles["author"]
    patch: dict = {}
    expected = dict(roles)
    for key, fields in overrides.items():
        if key in roles:
            patch[key] = roles[key] | fields
            expected[key] = patch[key]
        elif key == "announcement_label":
            patch[key] = roles["author"] | fields
        elif key == "classifiers":
            patch["classifiers"] = {p: default_classifiers[p] | c for p, c in fields.items()}
    expected_classifiers = default_classifiers | patch.get("classifiers", {})
    expected_label = patch.get("announcement_label", expected["author"])
    expected_label_overridden = "announcement_label" in patch
    before_upgrade = {
        "author": "author", "review": "reviewer", "capital_decide": "author",
        "portfolio": "portfolio", "announcement_label": "author",
    }
    expected_stages = {stage: expected[role] for stage, role in before_upgrade.items()}
    expected_stages["capital_decide"] = expected["capital"]
    expected_stages["announcement_label"] = expected_label
    if patch.keys() == {"reviewer", "portfolio"}:
        assert expected_stages == {stage: expected[role] for stage, role in before_upgrade.items()}

    cand = tmp_path / "cand.json"
    cand.write_text(json.dumps(patch), encoding="utf-8")
    target = _override_file()
    target.write_bytes(cand.read_bytes())

    script = (
        "import { loadPi } from './agent-runner/runtime.ts';"
        "import { readProfile } from './agent-runner/profile.ts';"
        "const pi = await loadPi();"
        "const p = await readProfile(process.argv[1], pi.schema);"
        "const stages = Object.fromEntries(Object.entries(p.role_for).map(([stage, role]) => [stage, p.roles[role]]));"
        "console.log(JSON.stringify({ sha256: p.sha256, stages, classifiers: p.classifiers }));"
    )

    def assert_profile(path, expected_roles, expected_by_stage, expected_clf, label_overridden):
        import os

        form = _models_form(client)
        model_profile.main(["--file", str(path)])
        cli = json.loads(capsys.readouterr().out)
        for role, model in expected_roles.items():
            assert cli[role] == model
            assert {key: form[f"{role}_{key}"] for key in model} == {key: str(value) for key, value in model.items()}
        assert cli["announcement_label"] == expected_by_stage["announcement_label"]
        assert cli["announcement_label_overridden"] is label_overridden
        assert form["announcement_label_mode"] == ("custom" if label_overridden else "follow")
        assert {key: form[f"announcement_label_{key}"] for key in expected_by_stage["announcement_label"]} == {
            key: str(value) for key, value in expected_by_stage["announcement_label"].items()
        }
        assert cli["classifiers"] == expected_clf
        for purpose, clf in expected_clf.items():
            assert {
                "provider": form[f"classifier_{purpose}_provider"],
                "model": form[f"classifier_{purpose}_model"],
            } == clf
            assert f"classifier_{purpose}_reasoning" not in form
            assert f"classifier_{purpose}_max_tokens" not in form
        if local_pi is None:
            return
        active = model_profile.load_active()
        with runner_process._profile_file(active.raw) as profile_path:
            proc = subprocess.run(["node", "--input-type=module", "-e", script, str(profile_path)],
                                  cwd=root, env=os.environ | {"PI_RUNTIME": local_pi.path, "PI_EXPECTED_VERSION": local_pi.version},
                                  capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout) == {
            "sha256": cli["profile_sha256"], "stages": expected_by_stage, "classifiers": expected_clf,
        }

    assert_profile(cand, expected, expected_stages, expected_classifiers, expected_label_overridden)
    if "capital" in patch:
        form = _models_form(client)
        form.update({f"capital_{key}": str(value) for key, value in roles["capital"].items()})
        assert client.post("/connections/models", data=form, headers=origin).status_code == 303
        assert not target.exists()
        assert model_profile.load_active().sha256 == _DEFAULT_SHA256
        cand.write_text(json.dumps({"capital": roles["capital"]}), encoding="utf-8")
        assert_profile(cand, roles, expected_stages | {"capital_decide": roles["capital"]}, default_classifiers, False)
    elif "announcement_label" in patch:
        assert client.post("/connections/models", data=_revoke(client, "announcement_label"), headers=origin).status_code == 303
        assert not target.exists()
        assert model_profile.load_active().sha256 == _DEFAULT_SHA256
        cand.write_text(json.dumps({"author": roles["author"]}), encoding="utf-8")
        assert_profile(cand, roles, expected_stages | {"announcement_label": roles["author"]}, default_classifiers, False)
    elif "classifiers" in patch:
        purpose, = patch["classifiers"].keys()
        assert client.post("/connections/models", data=_revoke(client, f"classifier:{purpose}"), headers=origin).status_code == 303
        assert not target.exists()
        assert model_profile.load_active().sha256 == _DEFAULT_SHA256
        cand.write_text(json.dumps({"classifiers": {purpose: default_classifiers[purpose]}}), encoding="utf-8")
        assert_profile(cand, roles, expected_stages, default_classifiers, False)
    if local_pi is None:
        pytest.skip("local pi runtime unavailable in this environment")


def test_runner_model_resolution_error_and_missing_credentials_reach_task_error(tmp_path, monkeypatch, local_pi):
    # Deterministic exit-code mapping carries the runner's stderr detail and marks model_config instead of pi_runtime.
    for detail, expected_text in (
        ("Cannot resolve author model openai/missing in pi catalog or PI_EXTENSION", "openai/missing"),
        ("Cannot resolve support classifier model openai/gpt-4o in pi classifier catalog or PI_EXTENSION", "support classifier"),
        ("No configured credentials for issues classifier (openai/gpt-6-luna)", "issues classifier"),
        ("No configured credentials for announcement_label (openai/gpt-4o-mini)", "announcement_label"),
    ):
        with pytest.raises(runner_process.RunnerError) as exc:
            runner_process._check_exit(2, None, f"(node:1) ExperimentalWarning: strip\n{detail}\n")
        assert exc.value.category == "model_error" and exc.value.kind == "model_config"
        assert expected_text in str(exc.value) and "pi_runtime" not in str(exc.value)

    # End-to-end against the real agent-runner (skips only if local pi runtime is absent).
    if local_pi is None:
        pytest.skip("local pi runtime unavailable in this environment")
    agent_dir = tmp_path / "empty-pi-agent"
    agent_dir.mkdir()
    monkeypatch.setenv("PI_RUNTIME", local_pi.path)
    monkeypatch.setenv("PI_AGENT_DIR", str(agent_dir))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_CODEX_API_KEY", raising=False)
    monkeypatch.delenv("PI_EXTENSION", raising=False)

    conn = db.migrate_database(tmp_path / "runner-errors.db")
    try:
        override = _override_file()
        monkeypatch.setattr(research, "gather", lambda code: deepcopy(MATERIAL))
        # 1. Bad model name on research run -> task error names role, model and reason.
        override.write_text(json.dumps({"author": PROFILE.roles["author"].model_dump() | {
            "provider": "openai", "model": "no-such-model-xyz"}}), encoding="utf-8")
        bad_run = db.create_run(conn, MATERIAL.code)
        research.execute(conn, bad_run)
        row = conn.execute("SELECT status, error FROM runs WHERE id=?", (bad_run,)).fetchone()
        assert row["status"] == "failed"
        assert "author" in row["error"] and "openai/no-such-model-xyz" in row["error"] and "Cannot resolve" in row["error"]

        # 2. Missing credentials on valid catalog model -> task error names role, model and missing credentials.
        override.write_text(json.dumps({"author": PROFILE.roles["author"].model_dump() | {
            "provider": "openai", "model": "gpt-4o"}}), encoding="utf-8")
        no_cred_run = db.create_run(conn, MATERIAL.code)
        research.execute(conn, no_cred_run)
        row = conn.execute("SELECT status, error FROM runs WHERE id=?", (no_cred_run,)).fetchone()
        assert row["status"] == "failed"
        assert "author" in row["error"] and "openai/gpt-4o" in row["error"] and "No configured credentials" in row["error"]

        # 3. Generative LLM model configured in support classifier slot fails preflight before author inference.
        monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
        openai_role = PROFILE.roles["author"].model_dump() | {"provider": "openai", "model": "gpt-4o"}
        override.write_text(json.dumps({
            "author": openai_role,
            "reviewer": openai_role,
            "classifiers": {"support": {"provider": "openai", "model": "gpt-4o"}},
        }), encoding="utf-8")
        bad_clf_run = db.create_run(conn, MATERIAL.code)
        research.execute(conn, bad_clf_run)
        row = conn.execute("SELECT status, error FROM runs WHERE id=?", (bad_clf_run,)).fetchone()
        assert row["status"] == "failed"
        assert "support classifier" in row["error"] and "openai/gpt-4o" in row["error"]
        assert conn.execute("SELECT count(*) FROM calls WHERE run_id=?", (bad_clf_run,)).fetchone()[0] == 0
    finally:
        conn.close()


def test_runner_stderr_is_logged_on_success_and_failure(tmp_path, monkeypatch, caplog):
    import logging
    import sys
    import time

    # Captured agent-runner stderr is logged at INFO on exit 0 and WARNING on non-zero exit.
    class FakeSession:
        pi_runtime = runner_process.resolve_pi_runtime()
        failure = None
        last_error_kind = None

        async def serve(self, read_stream, write_stream):
            async with read_stream, write_stream:
                async for _ in read_stream:
                    pass

    active = model_profile.load_active()
    caplog.set_level(logging.INFO, logger=runner_process.__name__)

    monkeypatch.setattr(runner_process, "_command", lambda *args, profile_path: [
        sys.executable, "-c", "import sys; print('runner ok diagnostic', file=sys.stderr)"])
    runner_process._serve_process(["run"], FakeSession(), time.monotonic() + 30,
                                  profile=active.profile, profile_bytes=active.raw)
    info_logs = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert any("exit 0" in msg and "runner ok diagnostic" in msg for msg in info_logs)

    caplog.clear()
    failing = FakeSession()
    failing.last_error_kind = "provider_error"
    monkeypatch.setattr(runner_process, "_command", lambda *args, profile_path: [
        sys.executable, "-c",
        "import sys; print('runner failure diagnostic', file=sys.stderr); sys.exit(3)"])
    with pytest.raises(runner_process.RunnerError) as run_exc:
        runner_process._serve_process(["run"], failing, time.monotonic() + 30,
                                      profile=active.profile, profile_bytes=active.raw)
    assert run_exc.value.kind == "provider_error"
    warn_logs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("exit 3" in msg and "runner failure diagnostic" in msg for msg in warn_logs)


def test_apply_stages_checked_bytes_and_preserves_override_on_failure(tmp_path, monkeypatch, capsys):
    target = _override_file()
    conn = db.migrate_database()
    run = db.create_run(conn, MATERIAL.code)
    target.write_text(json.dumps({"author": PROFILE.roles["author"].model_dump()}))
    original = target.read_bytes()
    candidate = tmp_path / "candidate"
    capital = PROFILE.roles["capital"].model_dump() | {"reasoning": "low"}
    candidate.write_text(json.dumps({"capital": capital}))
    checked = model_profile.load_active(override=candidate)
    def preflight(active):
        assert active == checked
        return dict(ok=True)
    conn.execute("UPDATE runs SET status='running' WHERE id=?", (run,))
    with pytest.raises(ValueError, match="running"):
        model_profile.apply_override(candidate, verify_runner=preflight)
    conn.execute("UPDATE runs SET status='done' WHERE id=?", (run,))
    with pytest.raises(ValueError, match="offline refusal"):
        model_profile.apply_override(candidate, verify_runner=lambda _: dict(ok=False, error="offline refusal"))
    assert target.read_bytes() == original and not list(target.parent.glob("models-backup-*"))
    monkeypatch.setattr(runner_process, "check_profile", preflight)
    runner_process.main(["--apply", str(candidate)])
    assert json.loads(capsys.readouterr().out)["capital"] == capital
    backup, = target.parent.glob("models-backup-*")
    assert backup.stat().st_mode & 0o777 == 0o600 and backup.read_bytes() == original
    assert model_profile.load_active() == checked and target.read_bytes() == candidate.read_bytes()
    assert not list(target.parent.glob(".models-*"))

    # Running capital decision task must also block override replacement.
    key_id = conn.execute("INSERT INTO api_keys(name,token_hash,created_at) VALUES('cap','cap','now')").lastrowid
    conn.execute("INSERT INTO capital_decision_tasks(request_id,created_by,created_at,status,calls) "
                 "VALUES('cap-req',?,'now','running','[]')", (key_id,))
    with pytest.raises(ValueError, match="资金决定"):
        model_profile.apply_override(candidate, verify_runner=preflight)
    conn.execute("UPDATE capital_decision_tasks SET status='done'")

    # Applying a candidate matching built-in defaults backs up and removes models.json so it cannot shadow future defaults.
    default_candidate = tmp_path / "defaults.json"
    default_candidate.write_text(json.dumps({
        "author": PROFILE.roles["author"].model_dump(),
        "reviewer": PROFILE.roles["reviewer"].model_dump(),
    }))
    expected_default = model_profile.load_active(override=default_candidate)
    applied_default = model_profile.apply_override(default_candidate, verify_runner=lambda active: dict(ok=active == expected_default))
    assert applied_default.override_used is False and not target.exists()
    assert applied_default.profile.roles["capital"] == PROFILE.roles["capital"]
    assert len(list(target.parent.glob("models-backup-*"))) == 2
    conn.close()


def test_apply_override_chown_depends_on_root_euid(tmp_path, monkeypatch):
    import os

    target = _override_file()
    db.migrate_database().close()
    target.write_text(json.dumps({"author": PROFILE.roles["author"].model_dump()}))
    candidate = tmp_path / "candidate.json"
    candidate.write_text(json.dumps({"reviewer": PROFILE.roles["reviewer"].model_dump() | {"reasoning": "low"}}))

    chowns = []
    monkeypatch.setattr(os, "chown", lambda path, uid, gid: chowns.append((Path(path).name, uid, gid)))

    monkeypatch.setattr(os, "geteuid", lambda: 1001)
    model_profile.apply_override(candidate, verify_runner=lambda _: dict(ok=True))
    assert chowns == []

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    candidate.write_text(json.dumps({"reviewer": PROFILE.roles["reviewer"].model_dump() | {"reasoning": "medium"}}))
    real_stat = Path.stat
    monkeypatch.setattr(Path, "stat", lambda self, *a, **kw: type("Stat", (), {"st_uid": 0, "st_mode": 0o600})()
                        if self.parent == target.parent and (self.name.startswith(".models-") or self.name.startswith("models-backup-"))
                        else real_stat(self, *a, **kw))
    model_profile.apply_override(candidate, verify_runner=lambda _: dict(ok=True))
    assert any(name.startswith("models-backup-") and uid == 1000 and gid == 1000 for name, uid, gid in chowns)
    assert any(name.startswith(".models-") and uid == 1000 and gid == 1000 for name, uid, gid in chowns)


def test_check_profile_validates_pi_dir_and_catches_timeout(tmp_path, monkeypatch, pi_releases):
    active = model_profile.load_active()
    monkeypatch.setenv("PI_AGENT_DIR", "")
    with pytest.raises(ValueError, match="不能为空"):
        runner_process.check_profile(active)

    monkeypatch.delenv("PI_AGENT_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(ValueError, match="目录不存在"):
        runner_process.check_profile(active)

    pi_dir = tmp_path / ".pi" / "agent"
    pi_dir.mkdir(parents=True)
    monkeypatch.delenv("PI_RUNTIME", raising=False)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("must not spawn runner without a valid Pi runtime"))
    missing_install = runner_process.check_profile(active)
    assert missing_install["ok"] is False and "current-version" in missing_install["error"]

    monkeypatch.setenv("PI_RUNTIME", str(pi_releases / "1.9.1"))
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired("node", 90)))
    checked = runner_process.check_profile(active)
    assert checked["ok"] is False and "超时" in checked["error"]

    _override_file().parent.mkdir(parents=True, exist_ok=True)
    candidate = tmp_path / "cand.json"
    candidate.write_text(json.dumps({"author": PROFILE.roles["author"].model_dump() | {"reasoning": "low"}}))
    with pytest.raises(ValueError, match="超时"):
        model_profile.apply_override(candidate, verify_runner=runner_process.check_profile)
    assert not _override_file().exists()


def test_publish_override_locked_permissions_revision_and_backup(tmp_path):
    import os

    conn = db.migrate_database(tmp_path / "isolated.db")
    target = tmp_path / "models.json"
    raw1 = (json.dumps({"author": PROFILE.roles["author"].model_dump() | {"reasoning": "high"}}, indent=2) + "\n").encode("utf-8")
    raw2 = (json.dumps({"reviewer": PROFILE.roles["reviewer"].model_dump() | {"reasoning": "low"}}, indent=2) + "\n").encode("utf-8")

    old_umask = os.umask(0o022)
    try:
        active1 = model_profile.publish_override_locked(conn, raw1, target=target)
        assert active1.override_used is True
        assert target.read_bytes() == raw1
        assert (target.stat().st_mode & 0o777) == 0o600
        assert list(tmp_path.glob("models-backup-*.json")) == []
        assert list(tmp_path.glob(".models-*")) == []

        # The final revision check runs under the same lock as activation, including a reset.
        with pytest.raises(model_profile.StaleOverrideError):
            model_profile.publish_override_locked(conn, None, target=target, expected_revision=model_profile.override_revision(None))
        assert target.read_bytes() == raw1

        # Idempotent publish of identical bytes produces no redundant backup.
        assert model_profile.publish_override_locked(conn, raw1, target=target) == active1
        assert list(tmp_path.glob("models-backup-*.json")) == []

        # Updating to distinct bytes creates a 0600 backup of raw1 and atomically replaces models.json with 0600.
        active2 = model_profile.publish_override_locked(conn, raw2, target=target)
        assert active2.override_used is True and target.read_bytes() == raw2
        assert (target.stat().st_mode & 0o777) == 0o600
        backup1, = tmp_path.glob("models-backup-*.json")
        assert (backup1.stat().st_mode & 0o777) == 0o600 and backup1.read_bytes() == raw1

        # Reset (raw_bytes=None) backs up raw2 at 0600 before unlinking models.json.
        reset_active = model_profile.publish_override_locked(conn, None, target=target)
        assert reset_active.override_used is False and not target.exists()
        backups = sorted(tmp_path.glob("models-backup-*.json"), key=lambda p: p.stat().st_mtime_ns)
        assert len(backups) == 2
        assert all((b.stat().st_mode & 0o777) == 0o600 for b in backups)
        assert {b.read_bytes() for b in backups} == {raw1, raw2}
        assert list(tmp_path.glob(".models-*")) == []
    finally:
        os.umask(old_umask)
        conn.close()


@pytest.mark.parametrize(("kind", "phrase"), [
    ("scan", "披露扫描"), ("research", "研究任务"), ("resumed", "研究任务"),
    ("capital", "资金决定"), ("portfolio", "持仓分析"),
])
def test_publish_refuses_running_or_recovering_task_but_allows_queued(scan_db, tmp_path, kind, phrase):
    """Every activation path (Web save/revoke/reset, CLI apply) ends in this one locked guard."""
    from a_share_research import api_keys, portfolio_analysis, scans
    from support.policy import bind_empty_ledger

    conn = scan_db
    target = tmp_path / "models.json"
    raw1 = json.dumps({"author": PROFILE.roles["author"].model_dump() | {"reasoning": "high"}}).encode()
    raw2 = json.dumps({"reviewer": PROFILE.roles["reviewer"].model_dump() | {"reasoning": "low"}}).encode()
    assistant = api_keys.authenticate(conn, api_keys.create(conn, "guard-assistant"))
    if kind == "scan":
        task = scans.submit_request(conn, f"key:{assistant.key_id}", "guard-scan")
        claim = ("UPDATE scans SET status='running', started_at='2026-10-30T20:37:00+08:00' WHERE id=?", (task,))
    elif kind in ("research", "resumed"):
        task = db.create_run(conn, MATERIAL.code, request_id="guard-run", status="queued")
        claim = ("UPDATE runs SET status='running' WHERE id=?" if kind == "research"
                 else "UPDATE runs SET step='resumed' WHERE id=?", (task,))
    elif kind == "capital":
        task = conn.execute("INSERT INTO capital_decision_tasks(request_id,created_by,created_at,status,calls) "
                            "VALUES('guard-cap',?,?,'queued','[]')", (assistant.key_id, db.now())).lastrowid
        claim = ("UPDATE capital_decision_tasks SET status='running' WHERE id=?", (task,))
    else:
        owner = api_keys.authenticate(conn, api_keys.create(conn, "guard-owner", role="owner"))
        bind_empty_ledger(conn, owner, tmp_path)
        task = portfolio_analysis.request(conn, assistant, request_id="guard-portfolio")["task_id"]
        claim = ("UPDATE portfolio_analysis_tasks SET status='running' WHERE id=?", (task,))
    # A plain queued task has not frozen a profile yet, so switching is allowed.
    model_profile.publish_override_locked(conn, raw1, target=target)
    assert target.read_bytes() == raw1
    conn.execute(*claim)
    for raw in (raw2, None):
        with pytest.raises(model_profile.InFlightTaskError, match=phrase):
            model_profile.publish_override_locked(conn, raw, target=target)
    assert target.read_bytes() == raw1
    assert not list(tmp_path.glob("models-backup-*"))
    assert not list(tmp_path.glob(".models-*"))


def test_selection_pins_check_and_launch_until_next_task(pi_pointer, monkeypatch):
    active = model_profile.load_active()
    monkeypatch.setenv("PI_RUNTIME", "")
    old = runner_process.resolve_pi_runtime()
    assert old.version == "1.9.1"
    pi_pointer.write_text("1.10.0")
    current = runner_process.resolve_pi_runtime()
    assert old.path != current.path and current.version == "1.10.0"
    env = runner_process._env(PROFILE, old)
    assert (env["PI_RUNTIME"], env["PI_EXPECTED_VERSION"]) == (old.path, old.version)

    def check(cmd, *, env, **kwargs):
        assert env["PI_RUNTIME"] == current.path
        pi_pointer.write_text("1.9.1")
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(
            {"pi_version": env["PI_EXPECTED_VERSION"], "profile_sha256": active.sha256}))

    monkeypatch.setattr(subprocess, "run", check)
    assert runner_process.check_profile(active)["pi_version"] == "1.10.0"
    assert runner_process.resolve_pi_runtime() == old
    for path in (current.path, pi_pointer.parent / "releases/1.10.0"):
        monkeypatch.setenv("PI_RUNTIME", str(path))
        assert runner_process.resolve_pi_runtime() == current


@pytest.mark.parametrize("reported", [None, "1.10.0"])
def test_preflight_requires_actual_pi_version(pi_pointer, monkeypatch, reported):
    def check(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(
            {"pi_version": reported, "profile_sha256": _DEFAULT_SHA256}))

    monkeypatch.setattr(subprocess, "run", check)
    result = runner_process.check_profile(model_profile.load_active())
    assert not result["ok"] and "Pi 版本" in result["error"]


@pytest.mark.parametrize("broken", ["pointer", "traversal", "missing", "mislabeled", "blank", "explicit"])
def test_unverifiable_pi_refuses_before_research_or_fallback(conn, pi_pointer, monkeypatch, broken):
    package = Path(runner_process.resolve_pi_runtime().path) / "package.json"
    if broken == "pointer":
        pi_pointer.unlink()
    elif broken == "traversal":
        pi_pointer.write_text("../releases/1.9.1")
    elif broken == "missing":
        package.unlink()
    elif broken == "mislabeled":
        package.write_text(package.read_text().replace("1.9.1", "1.10.0"))
    else:
        monkeypatch.setenv("PI_RUNTIME", " " if broken == "blank" else str(pi_pointer.parent / "missing"))
    monkeypatch.setattr(research, "gather", lambda code: pytest.fail("must not gather"))
    run = db.create_run(conn, MATERIAL.code)
    research.execute(conn, run)
    status, raw = conn.execute("SELECT status,identity FROM runs WHERE id=?", (run,)).fetchone()
    assert status == "failed" and json.loads(raw)["failure"]["kind"] == "pi_runtime"


def test_legacy_profile_and_typed_overrides():
    legacy = json.loads(PROFILE_PATH.read_bytes())
    del legacy["classifiers"]
    assert model_profile.ModelProfile.model_validate(legacy) == PROFILE
    classifier = PROFILE.classifiers["support"].model_dump()
    for invalid in (
        {"classifiers": {}},
        {"classifiers": {"unknown": classifier}},
        {"classifiers": {"support": classifier | {"reasoning": "low"}}},
        {"classifiers": {"issues": classifier | {"max_tokens": 2048}}},
        {"classifiers": {"issues": classifier | {"provider": "  "}}},
        {"announcement_label": classifier},
        {"announcement_label": PROFILE.roles["author"].model_dump() | {"max_tokens": 2**53}},
    ):
        with pytest.raises(ValidationError):
            model_profile.resolve_override(json.dumps(invalid).encode())


def test_cli_overrides_survive_partial_web_saves_and_purpose_revokes(server, monkeypatch, tmp_path):
    # Web runs without Pi mounted (PI_AGENT_DIR="").
    monkeypatch.setenv("PI_AGENT_DIR", "")
    _, client, url = server
    origin = {"Origin": url}
    assert client.post("/auth/dev", headers=origin).status_code == 303

    target = _override_file()
    cli_support = {"provider": "openrouter", "model": "~liquid/d1-latest"}
    cli_issues = {"provider": "openrouter", "model": "baseten/bison-1"}
    cli_label = PROFILE.roles["author"].model_dump() | {"provider": "openai", "model": "gpt-4o", "reasoning": "low"}
    candidate = tmp_path / "cli.json"
    candidate.write_text(json.dumps({
        "announcement_label": cli_label,
        "classifiers": {"support": cli_support, "issues": cli_issues},
    }), encoding="utf-8")
    monkeypatch.setattr(runner_process, "check_profile", lambda _: {"ok": True})
    runner_process.main(["--apply", str(candidate)])
    assert target.read_bytes() == candidate.read_bytes()

    form = _models_form(client)
    assert (form["announcement_label_model"], form["classifier_support_model"], form["classifier_issues_model"]) == (
        cli_label["model"], cli_support["model"], cli_issues["model"])
    form["portfolio_model"] = "web-portfolio-v1"
    assert client.post("/connections/models", data=form, headers=origin).status_code == 303

    def assert_cli_kept(profile, label=True, support=True):
        if label:
            assert profile.stage_model("announcement_label").model_dump() == cli_label
        assert profile.classifiers["support"] == (model_profile.ClassifierModel(**cli_support) if support
                                                  else PROFILE.classifiers["support"])
        assert profile.classifiers["issues"].model_dump() == cli_issues

    active = model_profile.load_active()
    assert active.profile.roles["portfolio"].model == "web-portfolio-v1"
    assert_cli_kept(active.profile)

    # A current form that submits only the four generator roles leaves unsubmitted purposes untouched.
    fresh = _models_form(client)
    partial = {k: v for k, v in fresh.items() if not k.startswith(("classifier_", "announcement_label_"))}
    partial.update(author_model="partial-author", capital_model="partial-capital")
    assert client.post("/connections/models", data=partial, headers=origin).status_code == 303
    partial_saved = model_profile.load_active().profile
    assert [partial_saved.roles[r].model for r in ("author", "capital", "portfolio")] == [
        "partial-author", "partial-capital", "web-portfolio-v1"]
    assert_cli_kept(partial_saved)

    # Revoking the label restores following the current author; other purposes stay.
    assert client.post("/connections/models", data=_revoke(client, "announcement_label"), headers=origin).status_code == 303
    after_label_revoke = model_profile.load_active().profile
    assert after_label_revoke.announcement_label_overridden is False
    assert after_label_revoke.stage_model("announcement_label").model == "partial-author"
    assert_cli_kept(after_label_revoke, label=False)

    # Revoking one classifier restores only its built-in default.
    assert client.post("/connections/models", data=_revoke(client, "classifier:support"), headers=origin).status_code == 303
    assert_cli_kept(model_profile.load_active().profile, label=False, support=False)

    # An explicit label can match the current author; that does not mean "follow".
    form = _models_form(client) | {"announcement_label_mode": "custom"}
    assert client.post("/connections/models", data=form, headers=origin).status_code == 303
    assert client.post("/connections/models", data=_revoke(client, "author"), headers=origin).status_code == 303
    profile = model_profile.load_active().profile
    assert profile.stage_model("author") == PROFILE.roles["author"]
    assert profile.stage_model("announcement_label").model == "partial-author"


@pytest.mark.parametrize("submission", ["stale-form", "no-revision-roles", "no-revision-revoke", "no-revision-reset"])
def test_web_refuses_missing_or_stale_revision_without_writing(server, monkeypatch, tmp_path, submission):
    """Simulates a form opened before another entry changed models.json, including pre-revision callers."""
    monkeypatch.setenv("PI_AGENT_DIR", "")
    _, client, url = server
    origin = {"Origin": url}
    assert client.post("/auth/dev", headers=origin).status_code == 303
    target = _override_file()
    opened = _models_form(client)

    # Another entry updates the author and the support classifier after the page was opened.
    other = tmp_path / "other.json"
    other.write_text(json.dumps({
        "author": PROFILE.roles["author"].model_dump() | {"model": "other-entry-author"},
        "classifiers": {"support": {"provider": "openrouter", "model": "other-entry-support"}},
    }), encoding="utf-8")
    monkeypatch.setattr(runner_process, "check_profile", lambda _: {"ok": True})
    runner_process.main(["--apply", str(other)])
    latest = target.read_bytes()

    roles = {k: v for k, v in opened.items() if k.split("_")[0] in ("author", "reviewer", "capital", "portfolio")}
    data = {
        "stale-form": opened | {"portfolio_model": "stale-edit"},
        "no-revision-roles": {"csrf": opened["csrf"], **roles, "capital_model": "stale-capital"},
        "no-revision-revoke": {"csrf": opened["csrf"], "revoke": "classifier:support"},
        "no-revision-reset": {"csrf": opened["csrf"], "action": "reset"},
    }[submission]
    response = client.post("/connections/models", data=data, headers=origin)

    assert response.status_code == 409
    soup = BeautifulSoup(response.text, "html.parser")
    assert "刷新" in soup.select_one('[role="alert"]').get_text()
    # The response shows the latest settings and a revision that matches them.
    assert soup.select_one("#author-model")["value"] == "other-entry-author"
    assert soup.select_one('input[name="models_revision"]')["value"] == model_profile.override_revision(latest)
    assert target.read_bytes() == latest
    assert list(target.parent.glob("models-backup-*")) == []
    assert list(target.parent.glob(".models-*")) == []


def test_invalid_models_file_resets_with_the_revision_the_page_shows(server, monkeypatch):
    monkeypatch.setenv("PI_AGENT_DIR", "")
    _, client, url = server
    origin = {"Origin": url}
    assert client.post("/auth/dev", headers=origin).status_code == 303
    target = _override_file()
    target.write_text("{broken json", encoding="utf-8")
    form = _models_form(client)
    assert form["models_revision"] == model_profile.override_revision(target.read_bytes())
    reset = {"csrf": form["csrf"], "action": "reset"}
    assert client.post("/connections/models", data=reset, headers=origin).status_code == 409
    assert target.read_text(encoding="utf-8") == "{broken json"
    assert list(target.parent.glob("models-backup-*")) == []
    reset["models_revision"] = form["models_revision"]
    assert client.post("/connections/models", data=reset, headers=origin).status_code == 303
    assert not target.exists()
    backup, = target.parent.glob("models-backup-*.json")
    assert backup.read_text(encoding="utf-8") == "{broken json"


def test_label_pin_equal_to_default_is_not_a_noop():
    author = PROFILE.roles["author"]
    raw = model_profile.encode_override(roles={}, announcement_label=author, classifiers={})
    pinned = model_profile.resolve_override(raw)
    assert pinned.override_used and pinned.profile.announcement_label_overridden
    assert pinned.sha256 != _DEFAULT_SHA256


def test_env_credential_scoping_isolates_providers_by_task_purpose(monkeypatch):
    from types import SimpleNamespace
    from a_share_research import announcement_labels

    override = _override_file()
    base = PROFILE.roles["author"].model_dump()
    override.write_text(json.dumps({
        "author": base | {"provider": "openai-codex"},
        "reviewer": base | {"provider": "reviewer-prov"},
        "capital": base | {"provider": "capital-prov"},
        "portfolio": base | {"provider": "portfolio-prov"},
        "announcement_label": base | {"provider": "label-prov"},
        "classifiers": {
            "support": {"provider": "support-prov", "model": "s1"},
            "issues": {"provider": "issues-prov", "model": "i1"},
        },
    }), encoding="utf-8")
    active = model_profile.load_active()
    runtime = runner_process.resolve_pi_runtime()

    all_keys = (
        "OPENAI_CODEX_API_KEY", "REVIEWER_PROV_API_KEY", "CAPITAL_PROV_API_KEY",
        "PORTFOLIO_PROV_API_KEY", "LABEL_PROV_API_KEY", "SUPPORT_PROV_API_KEY", "ISSUES_PROV_API_KEY",
    )
    for key in (*all_keys, "TUSHARE_TOKEN", "SESSION_SECRET"):
        monkeypatch.setenv(key, f"synthetic-{key.lower()}")

    # Full check_profile env includes all configured generative + classifier provider keys, never service secrets.
    full_env = runner_process._env(active.profile, runtime)
    assert {k for k in full_env if k.endswith("_API_KEY")} == set(all_keys)
    assert "TUSHARE_TOKEN" not in full_env and "SESSION_SECRET" not in full_env

    captured_envs: list[set[str]] = []

    def fake_serve(args, session, deadline, *, profile, profile_bytes):
        providers = runner_process._task_providers(args[0], session, profile)
        env = runner_process._env(profile, session.pi_runtime, providers=providers)
        assert "TUSHARE_TOKEN" not in env and "SESSION_SECRET" not in env
        captured_envs.append({k for k in env if k.endswith("_API_KEY")})

    monkeypatch.setattr(runner_process, "_serve_process", fake_serve)

    runner_process.run_research(SimpleNamespace(run_id=1, deadline=10.0, active_profile=active, pi_runtime=runtime))
    assert captured_envs.pop() == {
        "OPENAI_CODEX_API_KEY", "REVIEWER_PROV_API_KEY", "SUPPORT_PROV_API_KEY", "ISSUES_PROV_API_KEY",
    }

    runner_process.run_fast(SimpleNamespace(task_id=1, role="capital", deadline=10.0, active_profile=active, pi_runtime=runtime))
    assert captured_envs.pop() == {"CAPITAL_PROV_API_KEY"}

    runner_process.run_fast(SimpleNamespace(task_id=2, role="portfolio", deadline=10.0, active_profile=active, pi_runtime=runtime))
    assert captured_envs.pop() == {"PORTFOLIO_PROV_API_KEY"}

    label_session = announcement_labels.LabelSession(1, ["标题"], active, [].append, pi_runtime=runtime)
    runner_process.run_labels(label_session)
    assert captured_envs.pop() == {"LABEL_PROV_API_KEY"}


def test_audit_summary_recovery_and_historical_cohorts_stay_consistent_across_purpose_changes(tmp_path, monkeypatch):
    from a_share_research import research_mcp, service
    from scripts import research_cohorts

    monkeypatch.setenv("GIT_COMMIT", "fixed-build")
    conn = db.migrate_database(tmp_path / "cohorts-audit.db")
    override = _override_file()
    override.write_text(json.dumps({
        "classifiers": {
            "support": {"provider": "openai", "model": "support-clf-a"},
            "issues": {"provider": "openai", "model": "issues-clf-b"},
        },
    }), encoding="utf-8")
    active1 = model_profile.load_active()
    summary1 = model_profile.profile_summary(active1, override)
    assert summary1["classifiers"] == {
        "support": {"provider": "openai", "model": "support-clf-a"},
        "issues": {"provider": "openai", "model": "issues-clf-b"},
    }
    assert summary1["announcement_label"] == PROFILE.roles["author"].model_dump()
    assert summary1["announcement_label_overridden"] is False

    monkeypatch.setattr(research, "gather", lambda code: deepcopy(MATERIAL))

    def complete_with_audited_classifiers(session: research_mcp.ResearchSession):
        def logged(step):
            role = active1.profile.stage_model(step)
            ref = {"provider": role.provider, "model": role.model}
            db.log_call(conn, session.run_id, step, usage={"input": 10}, seconds=0.2, identity={
                "requested": ref, "actual": ref, "pi_version": session.pi_runtime.version, "stop_reason": "toolUse",
            })

        def classify(receipt, purpose):
            assert receipt["status"] == "classify" and receipt["purpose"] == purpose
            reply = memos.classified(receipt, "gap")
            ref = active1.profile.classifiers[purpose].model_dump()
            for item in reply["results"]:
                item["identity"] = ref | {"requested": ref, "actual": ref, "pi_version": session.pi_runtime.version}
            return session._classify_result(reply)["status"]

        logged("author")
        memos.write(session)
        assert classify(session._submit({}), "support") == "review"
        logged("review")
        receipt = session._review(memos.APPROVE | {"issues": [{"text": "可补充现金流拆分", "evidence": ""}]})
        assert classify(receipt, "issues") == "complete"

    monkeypatch.setattr(research.runner_process, "run_research", complete_with_audited_classifiers)
    run1 = db.create_run(conn, MATERIAL.code)
    research.execute(conn, run1)
    rep1_id, rep1_raw = conn.execute("SELECT id, body FROM reports WHERE run_id=?", (run1,)).fetchone()
    rep1_body = json.loads(rep1_raw)
    view1 = service.report_view(conn, rep1_id)

    # Run identity, report_view, call audit and profile_summary all agree on author, reviewer, and classifiers.
    assert view1["identity"]["profile_sha256"] == summary1["profile_sha256"]
    assert view1["identity"]["classifiers"] == summary1["classifiers"]
    classify_calls = [c for c in view1["model_calls"] if c and "purpose" in c]
    assert {(c["purpose"], c["provider"], c["model"]) for c in classify_calls} == {
        ("support", "openai", "support-clf-a"),
        ("issues", "openai", "issues-clf-b"),
    }

    # Changing only the support classifier changes profile_sha256:
    # 1) Historical cohort key (author + reviewer) stays identical so past reports are NOT split.
    override.write_text(json.dumps({
        "classifiers": {
            "support": {"provider": "openai", "model": "support-clf-c"},
            "issues": {"provider": "openai", "model": "issues-clf-b"},
        },
    }), encoding="utf-8")
    active2 = model_profile.load_active()
    assert active2.sha256 != active1.sha256
    rep2_judgment = model_profile.judgment_identity(profile=active2.profile, profile_sha256=active2.sha256)
    key1 = research_cohorts.role_key(research_cohorts.model_roles({"judgment": rep1_body["judgment"]}), active1.sha256)
    key2 = research_cohorts.role_key(research_cohorts.model_roles({"judgment": rep2_judgment}), active2.sha256)
    assert key1 == key2

    # 2) Same cohort key does NOT allow resuming across a classifier change.
    interrupted = db.create_run(conn, MATERIAL.code, status="running")
    prior_id = model_profile.run_identity(
        active1.profile.limits.model_calls, profile=active1.profile, profile_sha256=active1.sha256, pi_version="1.9.1",
    ) | {"replay_of": None}
    db.update_run(conn, interrupted, started_at=db.now(), identity=json.dumps(prior_id))
    db.log_call(conn, interrupted, "author", identity={"pi_version": "1.9.1"})
    worker.recover(conn, "slow")
    monkeypatch.setattr(research, "gather", lambda code: pytest.fail("must refuse resume before gather"))
    research.execute(conn, interrupted)
    status, error = conn.execute("SELECT status, error FROM runs WHERE id=?", (interrupted,)).fetchone()
    assert status == "failed" and "模型配置已变更" in error
    conn.close()


def test_running_scan_refuses_web_and_cli_swap_until_recovery(server, monkeypatch, tmp_path, capsys):
    """End-to-end through both entries; the per-task-kind matrix lives at publish_override_locked."""
    from a_share_research import api_keys, scans

    # Web runs without Pi mounted; CLI runs check_profile then shares the exact same SQLite write lock.
    monkeypatch.setenv("PI_AGENT_DIR", "")
    conn, client, url = server
    origin = {"Origin": url}
    assert client.post("/auth/dev", headers=origin).status_code == 303
    target = _override_file()
    label = PROFILE.roles["author"].model_dump() | {"model": "label-v1", "reasoning": "low"}
    cli_candidate = tmp_path / "cli-v2.json"
    cli_candidate.write_text(json.dumps({"announcement_label": label | {"model": "label-v2"}}), encoding="utf-8")
    monkeypatch.setattr(runner_process, "check_profile", lambda _: {"ok": True})

    # Seed a label override so save, purpose revoke and full reset all have something to change.
    form = _models_form(client) | {"announcement_label_mode": "custom", "announcement_label_model": "label-v1",
                                   "announcement_label_reasoning": "low"}
    assert client.post("/connections/models", data=form, headers=origin).status_code == 303
    saved_v1 = target.read_bytes()

    key_id = api_keys.authenticate(conn, api_keys.create(conn, "inflight-guard")).key_id
    scan_id = scans.submit_request(conn, f"key:{key_id}", "running-scan")
    conn.execute("UPDATE scans SET status='running', started_at='2026-10-30T20:37:00+08:00' WHERE id=?", (scan_id,))
    backups_before = set(target.parent.glob("models-backup-*"))

    current = _models_form(client)
    edit = current | {"announcement_label_mode": "custom", "announcement_label_model": "blocked-web-edit"}
    res = client.post("/connections/models", data=edit, headers=origin)
    assert res.status_code == 409
    soup = BeautifulSoup(res.text, "html.parser")
    alert = soup.select_one('[role="alert"]').get_text()
    assert "暂不能切换模型" in alert and "披露扫描" in alert
    # The unsaved edit stays in the form while the active summary still shows what is on disk.
    assert soup.select_one("#announcement_label-model")["value"] == "blocked-web-edit"
    assert "label-v1" in soup.select_one("dl.model-summary").get_text()
    for action in ({"revoke": "announcement_label"}, {"action": "reset"}):
        payload = {"csrf": current["csrf"], "models_revision": current["models_revision"]} | action
        refused = client.post("/connections/models", data=payload, headers=origin)
        assert refused.status_code == 409 and "披露扫描" in refused.text

    with pytest.raises(SystemExit) as exc:
        runner_process.main(["--apply", str(cli_candidate)])
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "暂不能切换模型" in err and "披露扫描" in err
    assert target.read_bytes() == saved_v1
    assert set(target.parent.glob("models-backup-*")) == backups_before
    assert list(target.parent.glob(".models-*")) == []

    # Recovering the interrupted scan marks it failed and immediately restores switching.
    worker.recover(conn, "slow")
    assert conn.execute("SELECT status FROM scans WHERE id=?", (scan_id,)).fetchone()[0] == "failed"
    runner_process.main(["--apply", str(cli_candidate)])
    assert json.loads(capsys.readouterr().out)["announcement_label"]["model"] == "label-v2"

    # A freshly queued scan has not claimed a profile, so a current Web reset still goes through.
    scans.submit_request(conn, f"key:{key_id}", "queued-scan-after-recovery")
    current = _models_form(client)
    reset = {"csrf": current["csrf"], "models_revision": current["models_revision"], "action": "reset"}
    assert client.post("/connections/models", data=reset, headers=origin).status_code == 303
    assert not target.exists() and model_profile.load_active().override_used is False
