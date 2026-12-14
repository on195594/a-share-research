"""Serve a real worker session on the test process's stdin/stdout."""
import gzip
import json
import os
import sys
import time
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path

os.environ["DATA_DIR"]  # Refuse to fall back to the local ./data dev database.

import anyio
from mcp.server.stdio import stdio_server

from a_share_research import api_keys, db, model_profile
from a_share_research.capital_decide import CapitalSession
from a_share_research.capital_recommendations import PricedHolding, Snapshot
from a_share_research.material import Material
from a_share_research.report import UserQuestionRun
from a_share_research.research_mcp import ResearchSession
from a_share_research.reviewing import ReviewLedger


async def main():
    with closing(db.migrate_database(db.DATA / "app.db")) as conn:
        if sys.argv[1] == "research":
            path = Path("tests/data/600519-frozen-run-7.json.gz")
            material = Material.from_snapshot(json.loads(gzip.decompress(path.read_bytes())))
            run = db.create_run(conn, material.code, status="running", **UserQuestionRun().db_fields())
            session = ResearchSession(conn, run, material, ReviewLedger(),
                                      effective_model_call_limit=2, deadline=time.monotonic() + 60)
        else:
            principal = api_keys.authenticate(conn, api_keys.create(conn, "stdio-test"))
            task = conn.execute("""INSERT INTO capital_decision_tasks(request_id,created_by,created_at,status,calls)
                                   VALUES('stdio-test',?,?,'running','[]') RETURNING *""",
                                (principal.key_id, db.now())).fetchone()
            close = Decimal("1400")
            snapshot = Snapshot(as_of=datetime(2026, 11, 27, 15), account_scope="stdio-test", cash=Decimal("100000"),
                                total_assets=Decimal("240000"), candidate_closes={}, pool_high_water=Decimal("240000"),
                                pool_drawdown=Decimal("0"), identity="stdio-test", activation_id=1, evidence_refs={},
                                holdings={"600519": PricedHolding(100, 100, Decimal("1200"), "A通用", close=close)})
            material = {"candidates": [], "snapshot": {"candidate_closes": {}}, "research_blocked": []}
            session = CapitalSession(conn, task, snapshot, {}, material, active_profile=model_profile.load_active())

        async with stdio_server() as streams:
            await session.serve(*streams)

        if isinstance(session, ResearchSession):
            assert session.last_error_kind == "incomplete:length"
            assert session.material.extra["stop_reasons"][-1]["reason"] == "round_limit"
        else:
            assert conn.execute("SELECT json_array_length(calls) FROM capital_decision_tasks").fetchone()[0] == 1


if __name__ == "__main__":
    anyio.run(main)
