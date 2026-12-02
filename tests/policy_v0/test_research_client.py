"""Research reads of policy v0: answered in process from the application database, read-only."""

import json

from a_share_research import api_keys, db as app_db, service
from a_share_research.account import cycle_analysis, ledger, position_store
from a_share_research.account.positions import PositionEntry
from a_share_research.account.reconciliation import identity
from a_share_research.policy.v0 import account_store, monitor_research
from a_share_research.tools.registry import Context, invoke
from support.accounts import batch
from support.delivery import SUCCESS


def test_ledger_holding_card_and_l5_fallback_on_missing_evidence(book, web, bind_account, tmp_path, monkeypatch):  # noqa: F811
    conn, assistant, evidence, sha = book
    directory = evidence.rename(tmp_path / "account-evidence")
    database = tmp_path / "app.db"
    monkeypatch.setenv("POLICY_V0_DB", str(database))

    position_store.initialize(conn, assistant, "a", [], directory, [sha])
    opening = account_store.initialize(conn, assistant, "a", directory, [sha])
    purchase = batch(book)
    purchase.position_entries["0"] = PositionEntry(policy_identity=opening["profile_identity"],
                                                   name=SUCCESS["name"], framework="E消费")
    receipt = ledger.submit(conn, assistant, "a", purchase, directory)
    assert receipt["status"] == "posted"
    cycle_analysis.initialize(conn, assistant, "a", "event:" + identity(purchase.events[0], "a"),
                              dict(expected_account_version=receipt["version"], evidence_hashes=[sha]), directory)
    bind_account(conn, "a")

    code = purchase.events[0].code
    with app_db.transaction(conn, immediate=False):
        view = service.company_cards(conn, holdings=True)
        assert conn.in_transaction and view["holdings_available"]
        assert [card["code"] for card in view["cards"]] == [code]
    monitored = monitor_research.fetch_cards()
    assert monitored["status"] == "ok"
    assert [(card["code"], card["origin"]) for card in monitored["cards"]] == [(code, "external")]

    token = api_keys.create(conn, "cards-test")
    principal = api_keys.authenticate(conn, token)
    public = invoke(Context(conn, database, principal), "research_cards", {})["data"]
    assert public == {"version": service.VERSION, "cards": [], "missing": []}

    conn.execute("INSERT INTO batches(status,created_at,rule,l5,frozen_at) VALUES ('frozen',?,'{}',?,?)",
                 (app_db.now(), json.dumps({"codes": ["000858.SZ"]}), app_db.now()))
    assert {"code": "000858", "origin": "batch"} in monitor_research.fetch_cards()["missing"]
    # Missing ledger evidence invalidates the holding scope, while batch candidates stay available.
    (directory / sha).unlink()
    degraded = monitor_research.fetch_cards()
    assert degraded["status"] == "ok" and "未能核实持仓范围" in degraded["reason"]
    assert not any(c["origin"] == "external" for c in degraded["cards"])
    assert degraded["missing"] == [{"code": "000858", "origin": "batch"}]
    # A newer mechanical batch (no L5) supplies its Q20/S10 candidates instead.
    conn.execute("INSERT INTO batches(status,created_at,rule,q20,s10,frozen_at) VALUES ('frozen',?,'{}',?,?,?)",
                 (app_db.now(), json.dumps([{"code": "600900.SH"}]), json.dumps([{"code": "603606.SH"}]),
                  app_db.now()))
    mechanical = monitor_research.fetch_cards()
    assert {(row["code"], row["origin"]) for row in mechanical["cards"] + mechanical["missing"]} == {
        ("600900", "batch"), ("603606", "batch")}

