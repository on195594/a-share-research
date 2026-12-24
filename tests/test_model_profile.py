"""Runtime DATA_DIR/models.json override, snapshot freezing, error classification and runner parity."""

import hashlib
from datetime import datetime
import json
import subprocess
from copy import deepcopy
from pathlib import Path

import pytest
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


@pytest.mark.parametrize("edit", [
    lambda p: p["limits"].update(fetch_calls=10),
    lambda p: p["roles"].update(announcement_label=p["roles"]["author"]),
    lambda p: p["roles"].update(announcement_label=p["roles"]["author"])
    or p["role_for"].update(announcement_label="announcement_label", author="announcement_label"),
    lambda p: p["role_for"].update(announcement_label="capital"),
    lambda p: p["role_for"].update(explore="author"),
    lambda p: p["classifiers"].pop("issues"),
    lambda p: p["rationale"].pop("model_calls"),
    lambda p: p["rationale"].update(unknown_limit="undeclared"),
])
def test_host_alone_decides_which_capabilities_a_profile_declares(edit):
    profile = PROFILE.model_dump()
    edit(profile)
    with pytest.raises(ValidationError):
        model_profile.ModelProfile.model_validate(profile)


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
        snapshot = SimpleNamespace(account_scope="scope", holdings={}, candidate_closes={}, as_of=datetime.fromisoformat("2026-12-01T17:00:00+08:00"))
        return snapshot, {}, {"close_day": "2026-12-01", "companies": []}, {}

    seen_capital = []

    def check_capital(session):
        context = session._context()
        assert context["step"] == "capital_decide"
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


@pytest.mark.parametrize("overrides", [
    pytest.param({"author": {"model": "gpt-4o", "reasoning": "high"}}, id="author-only"),
    pytest.param({"capital": {"model": "gpt-4o-mini", "reasoning": "low"}}, id="capital-only"),
    pytest.param({"reviewer": {"reasoning": "medium"}, "portfolio": {"reasoning": "low"}}, id="legacy"),
    pytest.param({"announcement_label": {"provider": "openai", "model": "gpt-4.1-mini", "reasoning": "low", "max_tokens": 8000}}, id="announcement-label-only"),
    pytest.param({"classifiers": {"support": {"provider": "openrouter", "model": "~liquid/d1-latest"}}}, id="support-classifier-only"),
    pytest.param({"classifiers": {"issues": {"provider": "openrouter", "model": "~liquid/d1-latest"}}}, id="issues-classifier-only"),
])
def test_web_cli_and_node_read_same_profile(tmp_path, server, capsys, overrides, runner_installed):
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
        "import { readProfile } from './agent-runner/profile.ts';"
        "const p = await readProfile(process.argv[1]);"
        "const stages = Object.fromEntries(Object.entries(p.role_for).map(([stage, role]) => [stage, p.roles[role]]));"
        "console.log(JSON.stringify({ sha256: p.sha256, stages, classifiers: p.classifiers }));"
    )

    def assert_profile(path, expected_roles, expected_by_stage, expected_clf, label_overridden):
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
        if not runner_installed:
            return
        active = model_profile.load_active()
        with runner_process._profile_file(active.raw) as profile_path:
            proc = subprocess.run(["node", "--input-type=module", "-e", script, str(profile_path)],
                                  cwd=root, capture_output=True, text=True, timeout=30)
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
    if not runner_installed:
        pytest.skip("agent-runner dependencies are not installed")


def test_runner_model_resolution_error_and_missing_credentials_reach_task_error(tmp_path, monkeypatch, runner_installed):
    # Deterministic exit-code mapping carries the runner's stderr detail and marks model_config instead of pi_runtime.
    for detail, expected_text in (
        ("Cannot resolve author model openai/missing in pi catalog", "openai/missing"),
        ("Cannot resolve support classifier model openai/gpt-4o in pi catalog", "support classifier"),
        ("No configured credentials for issues classifier (openai/gpt-6-luna)", "issues classifier"),
        ("No configured credentials for announcement_label (openai/gpt-4o-mini)", "announcement_label"),
    ):
        with pytest.raises(runner_process.RunnerError) as exc:
            runner_process._check_exit(2, None, f"(node:1) ExperimentalWarning: strip\n{detail}\n")
        assert exc.value.category == "model_error" and exc.value.kind == "model_config"
        assert expected_text in str(exc.value) and "pi_runtime" not in str(exc.value)

    # End-to-end against the real agent-runner (skips only if its dependencies are absent).
    if not runner_installed:
        pytest.skip("agent-runner dependencies are not installed")
    agent_dir = tmp_path / "empty-pi-agent"
    agent_dir.mkdir()
    monkeypatch.setenv("PI_AGENT_DIR", str(agent_dir))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_CODEX_API_KEY", raising=False)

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

    all_keys = (
        "OPENAI_CODEX_API_KEY", "REVIEWER_PROV_API_KEY", "CAPITAL_PROV_API_KEY",
        "PORTFOLIO_PROV_API_KEY", "LABEL_PROV_API_KEY", "SUPPORT_PROV_API_KEY", "ISSUES_PROV_API_KEY",
    )
    for key in (*all_keys, "TUSHARE_TOKEN", "SESSION_SECRET"):
        monkeypatch.setenv(key, f"synthetic-{key.lower()}")

    # Full check_profile env includes all configured generative + classifier provider keys, never service secrets.
    full_env = runner_process._env(active.profile)
    assert {k for k in full_env if k.endswith("_API_KEY")} == set(all_keys)
    assert "TUSHARE_TOKEN" not in full_env and "SESSION_SECRET" not in full_env

    captured_envs: list[set[str]] = []

    def fake_serve(args, session, deadline, *, profile, profile_bytes):
        providers = runner_process._task_providers(args[0], session, profile)
        env = runner_process._env(profile, providers=providers)
        assert "TUSHARE_TOKEN" not in env and "SESSION_SECRET" not in env
        captured_envs.append({k for k in env if k.endswith("_API_KEY")})

    monkeypatch.setattr(runner_process, "_serve_process", fake_serve)

    runner_process.run_research(SimpleNamespace(run_id=1, session_dir="sessions", deadline=10.0, active_profile=active))
    assert captured_envs.pop() == {
        "OPENAI_CODEX_API_KEY", "REVIEWER_PROV_API_KEY", "SUPPORT_PROV_API_KEY", "ISSUES_PROV_API_KEY",
    }

    runner_process.run_fast(SimpleNamespace(task_id=1, stage="capital_decide", deadline=10.0, active_profile=active))
    assert captured_envs.pop() == {"CAPITAL_PROV_API_KEY"}

    runner_process.run_fast(SimpleNamespace(task_id=2, stage="portfolio", deadline=10.0, active_profile=active))
    assert captured_envs.pop() == {"PORTFOLIO_PROV_API_KEY"}

    label_session = announcement_labels.LabelSession(1, ["标题"], active, [].append)
    runner_process.run_fast(label_session)
    assert captured_envs.pop() == {"LABEL_PROV_API_KEY"}
