"""Method retrieval and revision using two real, reviewed Moutai corrections."""

import json
from contextlib import closing
from copy import deepcopy
from pathlib import Path

import pytest

from a_share_research import db, service
from pydantic import ValidationError
from a_share_research.research_mcp import Decision
from a_share_research.workspace import evidence_files
from support import memos
from a_share_research.research_tools import (
    ResearchTools, method_cards, method_catalog, research_methods, run_method_catalog,
)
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
        assert method_catalog(conn) == []


def test_method_cards_join_only_single_stock_catalogs_and_carry_no_evidence_identity(tmp_path, caplog):
    raw = (CARDS / "cyclical-earnings-normalization.md").read_bytes()
    cards = method_cards(CARDS)
    assert [card["card"] for card in cards] == ["cyclical-earnings-normalization"]
    card = cards[0]
    assert "sha256" not in card
    assert card["source_urls"] == [
        "https://pages.stern.nyu.edu/~adamodar/New_Home_Page/littlebook/commodityvaluedrivers.htm"]
    assert card["title"] and card["verified_at"] == "2026-11-14"
    assert card["method"]["text"].startswith("# ") and "status: stable" not in card["method"]["text"]
    # A card is guidance only: it has no report, evidence source or table row a report could cite.
    assert not {"report_id", "sources", "table", "code"} & set(card)

    conn = db.migrate_database(tmp_path / "app.db")
    assert run_method_catalog(conn, before=None, cards_dir=CARDS) == cards
    assert run_method_catalog(conn, before=None, cards_dir=None) == []
    conn.close()

    # Retrieval, the returned-record trail and the digest reuse the existing frozen-catalog path.
    material = deepcopy(MATERIAL)
    material.extra["method_catalog"] = cards
    tools = ResearchTools(material, None)
    assert tools.research_methods("低PE 正常化") == cards
    assert tools.research_methods("应收保理") == []
    assert material.extra["methods_used"] == cards
    assert material.snapshot()["data"]["extra"]["methods_used"] == cards
    assert all("cyclical-earnings-normalization" not in text for text in evidence_files(material).values())

    # Minimal labelled variants of the real card: drafts and pages without frontmatter are not loaded.
    (tmp_path / "draft.md").write_bytes(raw.replace(b"status: stable", b"status: draft"))
    (tmp_path / "plain.md").write_text("# no frontmatter")
    assert method_cards(tmp_path) == []
    assert "draft.md" in caplog.text and "plain.md" in caplog.text


@pytest.mark.parametrize("term,prioritize", [("低PE", True), ("正常化", False)])
def test_overflow_priority_with_captured_card_without_wiki(term, prioritize):
    # Multiplicity-only boundary fixture: real correction text and a real card, no new prose.
    historical = [{"method": CAPTURED[1]["body"]["methods"][0]},
                  {"method": CAPTURED[0]["body"]["methods"][1]}] * 3
    card = method_cards(CARDS)[0]
    catalog = historical + [card]
    frozen = deepcopy(catalog)
    found = research_methods(None, f"利润 {term}", catalog=catalog)
    assert found == ([card] + historical[:4] if prioritize else historical[:5])
    assert catalog == frozen


def test_release_method_cards_parse_multiline_sources_and_search():
    root_cards = Path(__file__).resolve().parents[1] / "method-cards"
    cards = method_cards(root_cards)
    assert len(cards) == 7 and all(card["source_urls"] for card in cards)
    solvency = next(card for card in cards if card["card"] == "balance-sheet-solvency-and-distress-risk")
    assert len(solvency["source_urls"]) == 8
    assert solvency["source_urls"][0].endswith("/NewDistress.pdf")
    assert solvency["source_urls"][-1].endswith("/disclosure-of-supplier-finance-program-obligations")

    def search(query):
        return research_methods(None, query, catalog=cards)

    for query in ("债务到期墙", "永续经营假设", "资产负债表、偿债能力与财务困境风险"):
        found = search(query)
        assert [card["card"] for card in found] == ["balance-sheet-solvency-and-distress-risk"]
        assert found[0]["source_urls"] == solvency["source_urls"]
    for query in ("MICAP", "战略包", "竞争优势持续期与资本配置"):
        assert [card["card"] for card in search(query)] == ["competitive-advantage-period-and-capital-allocation"]
    for query in ("集采", "关税", "汇兑损益", "实控人", "宏观"):
        found = search(query)
        assert [card["card"] for card in found] == ["china-policy-and-external-exposure"]
        assert len(found[0]["source_urls"]) == 5


def test_method_card_update_does_not_rewrite_inflight_catalog(tmp_path, monkeypatch):
    import asyncio
    from mcp import Client
    from a_share_research import research

    cards = tmp_path / "cards"
    cards.mkdir()
    target = cards / "earnings-quality-and-cash-conversion.md"
    original = (Path(__file__).resolve().parents[1] / "method-cards" / target.name).read_bytes()
    updated = original + "\n核对交付与回款：验收结算、应收账龄与期后到账。".encode()
    monkeypatch.setenv("METHOD_CARDS_DIR", str(cards))
    monkeypatch.setattr(research, "gather", lambda code: deepcopy(MATERIAL))
    observed = []

    async def fetch(session):
        async with Client(session._server) as client:
            result = await client.call_tool("research_methods", {"query": "现金转化"})
        assert not result.is_error
        card, = result.structured_content["result"]
        assert not {"report_id", "sources", "table", "code"} & set(card)
        return card

    def run(session):
        current = asyncio.run(fetch(session))
        context = session._context()
        assert session._classify_result(memos.classified(context["screen"])) == {"status": "ready"}
        observed.append((current, context["system_prompt"], evidence_files(session.material)))
        target.write_bytes(original if len(observed) == 2 else updated)
        assert asyncio.run(fetch(session)) == current
        # Method text cannot stand in for evidence of this company's receipts.
        memos.write(session, memos.TEXT.replace("现金流波动。[T.op_cash]", "项目回款 9876.54 亿元。"))
        rejected = session._submit({})
        assert rejected["status"] == "rejected" and rejected["stage"] == "check"
        memos.reviewed(session)

    target.write_bytes(original)
    monkeypatch.setattr(research.runner_process, "run_research", run)
    for i in range(3):
        with closing(db.migrate_database(tmp_path / f"sample-{i}.db")) as conn:
            run_id = service.submit(conn, "600519", "question", question="销售回款与现金流是否匹配？")
            research.execute(conn, run_id)
            assert conn.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()[0] == "done"

    first, changed, restored = observed
    assert first == restored and first[1:] == changed[1:]
    assert changed[0]["method"]["text"] != first[0]["method"]["text"]
