"""Runtime DATA_DIR/models.json override, snapshot freezing, error classification and runner parity."""

import hashlib
import json
import subprocess
from copy import deepcopy
from pathlib import Path

import pytest
from pydantic import ValidationError

from a_share_research import capital_decide, db, model_profile, research, runner_process, service
from a_share_research.model_profile import PROFILE, PROFILE_PATH, PROFILE_SHA256
from support.reports import MATERIAL, report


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
    assert base.sha256 == PROFILE_SHA256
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
    assert active.sha256 != PROFILE_SHA256
    assert active.sha256 == hashlib.sha256(active.raw).hexdigest()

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

    # Worker passes preflighted snapshot; corrupting disk models.json afterwards must not affect this run.
    override.write_text("{broken json", encoding="utf-8")
    run_id = db.create_run(conn, MATERIAL.code)
    draft = report()
    monkeypatch.setattr(research, "gather", lambda code: research.Material.from_snapshot(deepcopy(MATERIAL.snapshot())))

    def reviewed(session, *, replay_of):
        assert session.profile_sha256 == active.sha256
        assert session.active_profile == active
        session.draft = draft
        session.problems = []
        session.reviewed_binding = (research.digest(draft), session.material.snapshot()["sha256"])

    monkeypatch.setattr(research.runner_process, "run_research", reviewed)
    research.execute(conn, run_id, active_profile=active)
    frozen = json.loads(conn.execute("SELECT identity FROM runs WHERE id=?", (run_id,)).fetchone()[0])
    body = json.loads(conn.execute("SELECT body FROM reports WHERE run_id=?", (run_id,)).fetchone()[0])
    assert frozen["profile_sha256"] == active.sha256
    assert frozen["author"]["reasoning"] == "high"
    assert body["judgment"]["profile_sha256"] == active.sha256
    assert body["judgment"]["author"]["reasoning"] == "high"

    # CapitalSession also freezes the passed preflighted snapshot even when disk file is broken.
    cap = capital_decide.CapitalSession(
        conn, {"id": 1, "request_id": "cap-1", "created_by": 1}, {}, {}, {"candidates": [], "active_research": []},
        active_profile=active,
    )
    assert cap.active_profile == active

    # Direct CLI call (without preflighted snapshot) on broken models.json fails as pipeline_error, not source_input.
    broken_run = db.create_run(conn, MATERIAL.code)
    research.execute(conn, broken_run)
    row = conn.execute("SELECT status, error, identity FROM runs WHERE id=?", (broken_run,)).fetchone()
    failure = json.loads(row["identity"])["failure"]
    assert row["status"] == "failed"
    assert failure["category"] == "pipeline_error"
    assert "模型配置无效" in row["error"]

    # Budget view stays resilient when models.json is broken.
    budget = service.run_budget(conn)
    assert budget["model_call_limit"] == PROFILE.limits.model_calls
    assert budget["profile_sha256"] == "配置无效"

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
    # Missing --file must fail closed instead of falling back to default.
    with pytest.raises(SystemExit) as exc:
        model_profile.main(["--check", "--file", str(tmp_path / "missing.json")])
    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out)["ready"] is False

    # Equivalent candidate reports override_active=False and default source.
    eq_file = tmp_path / "eq.json"
    eq_file.write_text(json.dumps({"author": PROFILE.roles["author"].model_dump()}), encoding="utf-8")
    model_profile.main(["--file", str(eq_file)])
    summary = json.loads(capsys.readouterr().out)
    assert summary["override_active"] is False
    assert summary["source"] == str(PROFILE_PATH)
    assert summary["profile_sha256"] == PROFILE_SHA256

    # Divergent candidate reports override_active=True and candidate path.
    cand_file = tmp_path / "cand.json"
    new_author = PROFILE.roles["author"].model_dump() | {"reasoning": "high"}
    cand_file.write_text(json.dumps({"author": new_author}), encoding="utf-8")
    model_profile.main(["--file", str(cand_file)])
    cand_summary = json.loads(capsys.readouterr().out)
    assert cand_summary["override_active"] is True
    assert cand_summary["source"] == str(cand_file)
    assert cand_summary["author"]["reasoning"] == "high"
    assert cand_summary["profile_sha256"] != PROFILE_SHA256


def test_python_and_node_read_profile_sha256_match(tmp_path):
    root = Path(__file__).resolve().parents[1]
    new_author = PROFILE.roles["author"].model_dump() | {"reasoning": "high"}
    cand = tmp_path / "cand.json"
    cand.write_text(json.dumps({"author": new_author}), encoding="utf-8")
    active = model_profile.load_active(override=cand)
    script = (
        "import { loadPi } from './agent-runner/runtime.ts';"
        "import { readProfile } from './agent-runner/profile.ts';"
        "const pi = await loadPi();"
        "const p = await readProfile(process.argv[1], pi.schema);"
        "console.log(JSON.stringify({ sha256: p.sha256, reasoning: p.roles.author.reasoning }));"
    )
    with runner_process._profile_file(active.raw) as path:
        proc = subprocess.run(["node", "--input-type=module", "-e", script, str(path)],
                              cwd=root, capture_output=True, text=True, timeout=30)
    if proc.returncode != 0 and "ENOENT" in proc.stderr:
        pytest.skip("local pi runtime unavailable in this environment")
    assert proc.returncode == 0, proc.stderr
    parsed = json.loads(proc.stdout)
    assert parsed == {"sha256": active.sha256, "reasoning": "high"}
