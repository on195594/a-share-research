"""calls table stores usage/audit metadata only; full transcripts live in DATA_DIR/sessions/."""

import json

from a_share_research import db, research


def test_log_call_writes_metadata_only(tmp_path):
    conn = db.migrate_database(tmp_path / "app.db")
    run = db.create_run(conn, "600309.SH", status="running")
    usage = {"input": 1200, "output": 340, "cacheRead": 5000, "totalTokens": 6540}
    identity = {"requested": {"provider": "openai", "model": "gpt-4o"}, "stop_reason": "toolUse"}

    c1 = db.log_call(conn, run, "author", usage=usage, seconds=12.5, identity=identity)
    c2 = db.log_call(conn, run, "review", seconds=1.25, error="模型阶段未完成（provider_error）",
                     identity={"stop_reason": "error"})
    rows = conn.execute("SELECT * FROM calls WHERE run_id = ? ORDER BY id", (run,)).fetchall()
    assert [r["id"] for r in rows] == [c1, c2]
    assert [row[1] for row in conn.execute("PRAGMA table_info(calls)")] == [
        "id", "run_id", "step", "usage", "seconds", "error", "created_at", "identity",
    ]
    assert rows[0]["step"] == "author" and rows[0]["seconds"] == 12.5 and rows[0]["error"] is None
    assert json.loads(rows[0]["usage"]) == usage
    assert json.loads(rows[0]["identity"]) == identity
    assert rows[1]["step"] == "review" and rows[1]["seconds"] == 1.25 and rows[1]["usage"] is None
    assert "provider_error" in rows[1]["error"]
    assert "prompt_blocks" not in {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
    conn.close()


def test_sessions_dir_prunes_transcripts_older_than_retention(tmp_path, monkeypatch):
    import os
    import time

    monkeypatch.setattr(db, "DATA", tmp_path)
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    old, fresh, other = sessions / "run-1-author.jsonl", sessions / "run-2-review-1.jsonl", sessions / "notes.txt"
    for path in (old, fresh, other):
        path.write_text("{}\n")
    stale = time.time() - research.SESSION_RETENTION_SECONDS - 60
    os.utime(old, (stale, stale))
    os.utime(other, (stale, stale))

    from a_share_research.workspace import Workspace
    expired, active = Workspace(1), Workspace(2)
    for ws in (expired, active):
        ws.author.mkdir(parents=True)
        (ws.author / "report.md").write_text("memo")
    unrelated = active.root.parent / "run-3"
    unrelated.symlink_to(tmp_path, target_is_directory=True)
    os.utime(tmp_path, (stale, stale))
    os.utime(expired.root, (stale, stale))
    assert research._sessions_dir() == sessions.resolve()
    assert unrelated.is_symlink()
    assert not expired.root.exists() and (active.author / "report.md").read_text() == "memo"
    assert not old.exists() and fresh.exists() and other.exists()
    assert sessions.stat().st_mode & 0o777 == 0o700


def test_stdio_terminates_peer_and_preserves_session_failure():
    import subprocess
    import sys
    import anyio
    import pytest
    from a_share_research.runner_mcp import serve_stdio

    class ImmediateFailSession:
        async def serve(self, read_stream, write_stream):
            async with read_stream, write_stream:
                raise RuntimeError("fatal session error")

    terminated = []
    with subprocess.Popen([sys.executable, "-c", "import signal, sys; signal.alarm(8); sys.stdin.buffer.read()"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        assert proc.stdout is not None and proc.stdin is not None
        with pytest.raises(RuntimeError, match="fatal session error"):
            anyio.run(lambda: serve_stdio(
                ImmediateFailSession(), proc.stdout, proc.stdin,
                terminate=lambda: (terminated.append(True), proc.kill()),
            ))
    assert terminated == [True]
