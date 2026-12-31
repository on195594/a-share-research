"""Research never publishes methods of its own."""

import json
from contextlib import closing
from copy import deepcopy
from pathlib import Path

from a_share_research import db, service
from support import memos
from support.reports import MATERIAL

CAPTURED = json.loads((Path(__file__).parent / "data/research-methods.json").read_text())["reports"]


def test_research_never_publishes_methods_from_a_reviewed_draft(tmp_path, monkeypatch):
    from a_share_research import research

    monkeypatch.setattr(research, "gather", lambda code: deepcopy(MATERIAL))

    def reviewed(session):
        memos.write(session, methods=CAPTURED[0]["body"]["methods"])
        rejection = session._submit({})
        assert rejection["status"] == "rejected" and "methods" in rejection["problems"][0]["problem"]
        memos.reviewed(session)

    monkeypatch.setattr(research.runner_process, "run_research", reviewed)
    with closing(db.migrate_database(tmp_path / "methods.db")) as conn:
        run = service.submit(conn, "600519", "question", question="销售费用变化的原因是什么？")
        research.execute(conn, run)
        body, = conn.execute("SELECT body FROM reports WHERE run_id=? AND passed=1", (run,)).fetchone()
        assert "methods" not in json.loads(body)
