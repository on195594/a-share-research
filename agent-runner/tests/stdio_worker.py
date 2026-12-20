"""Serve a real worker session on the test process's stdin/stdout."""
import gzip
import hashlib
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

from a_share_research import announcement_labels, api_keys, db, model_profile, portfolio_analysis, portfolio_facts, runner_process
from a_share_research.capital_decide import CapitalSession
from a_share_research.capital_recommendations import PricedHolding, Snapshot
from a_share_research.material import Material
from a_share_research.report import UserQuestionRun
from a_share_research.research_mcp import ResearchSession
from a_share_research.sources import Document


def _load_fixture(path: Path) -> Material:
    data = json.loads(gzip.decompress(path.read_bytes()))["data"]
    return Material(
        code=data["code"], name=data["name"], doc=Document(**data["doc"]),
        pages={int(n): text for n, text in data["pages"].items()},
        raw_pages={int(n): text for n, text in data["raw_pages"].items()},
        table=data["table"], market_date=data["market_date"], extra=data.get("extra", {}),
    )


async def main():
    runtime = runner_process.resolve_pi_runtime()
    with closing(db.migrate_database(db.DATA / "app.db")) as conn:
        if sys.argv[1] == "research":
            material = _load_fixture(Path("tests/data/600519-frozen-run-7.json.gz"))
            run = db.create_run(conn, material.code, status="running", **UserQuestionRun().db_fields())
            session = ResearchSession(conn, run, material, pi_runtime=runtime,
                                      effective_model_call_limit=2, deadline=time.monotonic() + 60)
        elif sys.argv[1] == "portfolio":
            from a_share_research.account import ledger, position_store, evidence
            from a_share_research.account.reconciliation import Opening

            principal = api_keys.authenticate(conn, api_keys.create(conn, "stdio-test"))
            directory = db.DATA / "account-evidence"
            sha = evidence.store(directory, b"test opening")
            ledger.initialize(conn, principal, "stdio-test", Opening(positions={}, cash="1000"),
                              datetime(2026, 1, 1), directory, sha, tolerance=Decimal(0))
            position_store.initialize(conn, principal, "stdio-test", [], directory, [sha])
            ledger.bind_account(conn, "stdio-test")
            portfolio_analysis.request(conn, principal, request_id="stdio-test")
            task = conn.execute("UPDATE portfolio_analysis_tasks SET status='running' RETURNING *").fetchone()
            line = portfolio_facts.Line(code="600519", shares=100, cost=1200, price=1400, value=140000,
                                        floating=20000, contribution=None, quote_at=db.now(), source="test")
            facts = portfolio_facts.Facts(posted_at=db.now(), captured_at=db.now(), session="test", lines=[line],
                                          cash=100000, assets=240000, cash_pct=None, gain=None, account_income=None,
                                          gaps=[], unposted=False)
            session = portfolio_analysis.AnalysisSession(conn, task, facts, model_profile.load_active(), pi_runtime=runtime)
        elif sys.argv[1] == "label":
            label_calls: list[dict] = []
            session = announcement_labels.LabelSession(
                1, ["关于计提资产减值准备的公告"], model_profile.load_active(), label_calls.append, pi_runtime=runtime,
            )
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
            material = {"candidates": [], "snapshot": {"candidate_closes": {}}}
            session = CapitalSession(conn, task, snapshot, {}, material, active_profile=model_profile.load_active(),
                                     pi_runtime=runtime)

        async with stdio_server() as streams:
            await session.serve(*streams)

        if isinstance(session, ResearchSession):
            assert session.last_error_kind == "incomplete:length"
            assert session.stage == "author"
            assert session.draft_seq == 1 and session.reviewed_seq is None
            rows = conn.execute("SELECT step, usage, seconds, identity FROM calls").fetchall()
            assert len(rows) == 1
            row = rows[0]
            assert row["step"] == "author"
            assert json.loads(row["usage"])["totalTokens"] == 10
            assert row["seconds"] == 0.42
            assert json.loads(row["identity"])["stop_reason"] == "toolUse"
        elif isinstance(session, portfolio_analysis.AnalysisSession):
            calls, body = conn.execute("SELECT calls,body FROM portfolio_analysis_tasks").fetchone()
            assert session.text == "完整正文" and body is None
            call, = json.loads(calls)
            assert call["stop_reason"] == "stop" and "messages" not in call and "response" not in call
            assert call["identity"]["profile_sha256"] == session.active_profile.sha256
            assert call["identity"]["instruction"] == {
                "source": portfolio_analysis.INSTRUCTION_SOURCE,
                "version": portfolio_analysis.INSTRUCTION_VERSION,
                "sha256": hashlib.sha256(session.system_prompt.encode("utf-8")).hexdigest(),
            }
        elif isinstance(session, announcement_labels.LabelSession):
            assert session.labels == ["impairment"]
            call, = label_calls
            assert call["identity"]["request_started_at"].endswith("Z")
            assert call["step"] == "announcement_label" and "messages" not in call and "response" not in call
            assert call["created_at"] and call["identity"]["profile_sha256"] == session.active_profile.sha256
            assert call["identity"]["instruction"] == {
                "source": announcement_labels.INSTRUCTION_SOURCE,
                "version": announcement_labels.INSTRUCTION_VERSION,
                "sha256": hashlib.sha256(session.system_prompt.encode("utf-8")).hexdigest(),
            }
        else:
            calls = json.loads(conn.execute("SELECT calls FROM capital_decision_tasks").fetchone()[0])
            assert len(calls) == 1
            assert isinstance(calls[0]["messages"], list) and isinstance(calls[0]["tools"], list)
            assert calls[0]["response"] is None
            identity = calls[0]["identity"]
            assert identity["profile_sha256"] == session.active_profile.sha256
            assert identity["instruction"]["sha256"] == hashlib.sha256(session._context()["system_prompt"].encode()).hexdigest()
            assert identity["request_started_at"].endswith("Z")


if __name__ == "__main__":
    anyio.run(main)
