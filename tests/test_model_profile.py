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


def _override_file() -> Path:
    db.DATA.mkdir(parents=True, exist_ok=True)
    return db.DATA / "models.json"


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
])
def test_web_cli_and_node_read_same_profile(tmp_path, server, capsys, overrides, local_pi):
    root = Path(__file__).resolve().parents[1]
    _, client, url = server
    origin = {"Origin": url}
    assert client.post("/auth/dev", headers=origin).status_code == 303
    roles = {role: model.model_dump() for role, model in PROFILE.roles.items()}
    assert roles["capital"] == roles["author"]
    patch = {role: roles[role] | fields for role, fields in overrides.items()}
    expected = roles | patch
    before_upgrade = {
        "author": "author", "review": "reviewer", "capital_decide": "author",
        "portfolio": "portfolio", "announcement_label": "author",
    }
    expected_stages = {stage: expected[role] for stage, role in before_upgrade.items()}
    expected_stages["capital_decide"] = expected["capital"]
    if patch.keys() == {"reviewer", "portfolio"}:
        assert expected_stages == {stage: expected[role] for stage, role in before_upgrade.items()}

    cand = tmp_path / "cand.json"
    cand.write_text(json.dumps(patch), encoding="utf-8")
    target = _override_file()
    target.write_bytes(cand.read_bytes())

    def web_form():
        page = client.get("/connections")
        assert page.status_code == 200
        soup = BeautifulSoup(page.text, "html.parser")
        form = soup.select_one('form[action="/connections/models"]')
        assert "研究与披露标注" in form.get_text() and "资金决定" in form.get_text()
        values = {e["name"]: e["value"] for e in form.select("input[name]")}
        values.update({e["name"]: e.select_one("option[selected]")["value"] for e in form.select("select")})
        return values

    script = (
        "import { loadPi } from './agent-runner/runtime.ts';"
        "import { readProfile } from './agent-runner/profile.ts';"
        "const pi = await loadPi();"
        "const p = await readProfile(process.argv[1], pi.schema);"
        "const stages = Object.fromEntries(Object.entries(p.role_for).map(([stage, role]) => [stage, p.roles[role]]));"
        "console.log(JSON.stringify({ sha256: p.sha256, stages }));"
    )

    def assert_profile(path, expected_roles, expected_by_stage):
        import os

        form = web_form()
        model_profile.main(["--file", str(path)])
        cli = json.loads(capsys.readouterr().out)
        for role, model in expected_roles.items():
            assert cli[role] == model
            assert {key: form[f"{role}_{key}"] for key in model} == {key: str(value) for key, value in model.items()}
        if local_pi is None:
            pytest.skip("local pi runtime unavailable in this environment")
        active = model_profile.load_active()
        with runner_process._profile_file(active.raw) as profile_path:
            proc = subprocess.run(["node", "--input-type=module", "-e", script, str(profile_path)],
                                  cwd=root, env=os.environ | {"PI_RUNTIME": local_pi.path, "PI_EXPECTED_VERSION": local_pi.version},
                                  capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout) == {"sha256": cli["profile_sha256"], "stages": expected_by_stage}

    assert_profile(cand, expected, expected_stages)
    if "capital" in patch:
        form = web_form()
        form.update({f"capital_{key}": str(value) for key, value in roles["capital"].items()})
        assert client.post("/connections/models", data=form, headers=origin).status_code == 303
        assert not target.exists()
        assert model_profile.load_active().sha256 == _DEFAULT_SHA256
        cand.write_text(json.dumps({"capital": roles["capital"]}), encoding="utf-8")
        assert_profile(cand, roles, expected_stages | {"capital_decide": roles["capital"]})


def test_runner_model_resolution_error_and_missing_credentials_reach_task_error(tmp_path, monkeypatch, local_pi):
    # Deterministic exit-code mapping carries the runner's stderr detail instead of a bare pi_runtime.
    with pytest.raises(runner_process.RunnerError) as exc:
        runner_process._check_exit(2, None, "(node:1) ExperimentalWarning: strip\nCannot resolve author model openai/missing in pi catalog or PI_EXTENSION\n")
    assert exc.value.category == "model_error"
    assert "author" in str(exc.value) and "openai/missing" in str(exc.value) and "pi_runtime" not in str(exc.value)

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


def test_publish_override_locked_permissions_backup_and_resumed_run_guard(tmp_path):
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

        # Idempotent publish of identical bytes produces no redundant backup.
        assert model_profile.publish_override_locked(conn, raw1, target=target) == active1
        assert list(tmp_path.glob("models-backup-*.json")) == []

        # Updating to distinct bytes creates a 0600 backup of raw1 and atomically replaces models.json with 0600.
        active2 = model_profile.publish_override_locked(conn, raw2, target=target)
        assert active2.override_used is True and target.read_bytes() == raw2
        assert (target.stat().st_mode & 0o777) == 0o600
        backup1, = tmp_path.glob("models-backup-*.json")
        assert (backup1.stat().st_mode & 0o777) == 0o600 and backup1.read_bytes() == raw1

        # Plain queued run (step=None) does NOT block switching; running and queued+resumed runs DO block.
        plain_queued = db.create_run(conn, MATERIAL.code, request_id="plain-q", status="queued")
        assert model_profile.publish_override_locked(conn, raw2, target=target) == active2
        db.update_run(conn, plain_queued, status="done")

        guarded_run = db.create_run(conn, MATERIAL.code, request_id="in-flight", status="running")
        with pytest.raises(model_profile.InFlightTaskError, match="running"):
            model_profile.publish_override_locked(conn, raw1, target=target)
        assert target.read_bytes() == raw2

        db.update_run(conn, guarded_run, status="queued", step="resumed")
        with pytest.raises(model_profile.InFlightTaskError):
            model_profile.publish_override_locked(conn, raw1, target=target)
        with pytest.raises(model_profile.InFlightTaskError):
            model_profile.publish_override_locked(conn, None, target=target)
        assert target.read_bytes() == raw2
        assert len(list(tmp_path.glob("models-backup-*.json"))) == 1
        assert list(tmp_path.glob(".models-*")) == []
        db.update_run(conn, guarded_run, status="done", step=None)

        # Running capital decision task also blocks both update and reset.
        key_id = conn.execute("INSERT INTO api_keys(name,token_hash,created_at) VALUES('cap','cap','now')").lastrowid
        conn.execute("INSERT INTO capital_decision_tasks(request_id,created_by,created_at,status,calls) "
                     "VALUES('cap-lock',?,'now','running','[]')", (key_id,))
        with pytest.raises(model_profile.InFlightTaskError, match="资金决定"):
            model_profile.publish_override_locked(conn, None, target=target)
        assert target.read_bytes() == raw2
        conn.execute("UPDATE capital_decision_tasks SET status='done'")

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
