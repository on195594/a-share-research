"""Method cards serve the web page; research never publishes methods of its own."""

import json
from contextlib import closing
from copy import deepcopy
from pathlib import Path

import pytest

from a_share_research import db, service
from pydantic import ValidationError
from a_share_research.research_mcp import Decision
from support import memos
from a_share_research.research_tools import method_cards
from support.reports import MATERIAL

CARDS = Path(__file__).parent / "data/method-cards"  # real card copied from the shared wiki, 2026-11-14
CAPTURED = json.loads((Path(__file__).parent / "data/research-methods.json").read_text())["reports"]


def test_method_claims_must_have_evidence_in_this_material():
    # A historical method is never a permitted source of facts in a new decision.
    with pytest.raises(ValidationError, match="methods"):
        Decision.model_validate(memos.decision(MATERIAL) | {"methods": CAPTURED[0]["body"]["methods"]})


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


def test_only_stable_method_cards_load(tmp_path, caplog):
    raw = (CARDS / "cyclical-earnings-normalization.md").read_bytes()
    cards = method_cards(CARDS)
    assert [card["card"] for card in cards] == ["cyclical-earnings-normalization"]
    card = cards[0]
    assert "sha256" not in card
    assert card["source_urls"] == [
        "https://pages.stern.nyu.edu/~adamodar/New_Home_Page/littlebook/commodityvaluedrivers.htm"]
    assert card["title"] and card["verified_at"] == "2026-11-14"
    assert card["method"]["text"].startswith("# ") and "status: stable" not in card["method"]["text"]

    # Minimal labelled variants of the real card: drafts and pages without frontmatter are not loaded.
    (tmp_path / "draft.md").write_bytes(raw.replace(b"status: stable", b"status: draft"))
    (tmp_path / "plain.md").write_text("# no frontmatter")
    assert method_cards(tmp_path) == []
    assert "draft.md" in caplog.text and "plain.md" in caplog.text


def test_release_method_cards_parse_multiline_sources():
    root_cards = Path(__file__).resolve().parents[1] / "method-cards"
    cards = method_cards(root_cards)
    assert len(cards) == 7 and all(card["source_urls"] for card in cards)
    solvency = next(card for card in cards if card["card"] == "balance-sheet-solvency-and-distress-risk")
    assert len(solvency["source_urls"]) == 8
    assert solvency["source_urls"][0].endswith("/NewDistress.pdf")
    assert solvency["source_urls"][-1].endswith("/disclosure-of-supplier-finance-program-obligations")
