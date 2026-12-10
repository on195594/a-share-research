"""Account migrations, mirror rejection and journal trade/research coverage."""

import sqlite3
from datetime import datetime
from decimal import Decimal

import pytest

from a_share_research import api_keys, db
from a_share_research.account import ledger
from a_share_research.account.reconciliation import Opening
from a_share_research.policy import account_view, registry
from a_share_research.tools.registry import Context, ToolError, invoke
from support.accounts import batch, buy, submit
from support.delivery import SUCCESS, saved



def test_unbound_ledger_rejected(scan_db):
    principal = api_keys.authenticate(scan_db, api_keys.create(scan_db, "unbound"))
    with pytest.raises(registry.PolicyError, match="已核对") as error:
        account_view.current(scan_db, principal)
    assert error.value.status == 409


def test_policy_activations_only_append(scan_db):
    scan_db.execute("INSERT INTO policy_activations (policy, activated_at, activated_by, identity)"
                    " VALUES ('v0', ?, 'owner', '{}')", (db.now(),))
    for statement in ("UPDATE policy_activations SET policy = 'v1'", "DELETE FROM policy_activations"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            scan_db.execute(statement)
    assert [row[0] for row in scan_db.execute("SELECT policy FROM policy_activations")] == ["v0"]


def test_research_coverage_uses_only_effective_bound_trades_at_their_execution_time(book, monkeypatch):  # noqa: F811
    conn, principal, directory, sha = book
    ledger.bind_account(conn, 'a')
    ctx = Context(conn, directory.parent / 'app.db', principal)
    assert invoke(ctx, 'account_research_coverage', {})['rows'] == []
    with monkeypatch.context() as published:
        published.setattr(db, 'now', lambda: SUCCESS['created_at'])
        _, report_id = saved(conn)
        saved(conn, passed=False)
    ledger.initialize(conn, principal, 'b', Opening(positions={}, cash='200000'),
                      datetime.fromisoformat('2026-10-01T00:00:00+08:00'), directory, sha, tolerance=Decimal('0'))
    assert ledger.submit(conn, principal, 'b', batch(book), directory)['status'] == 'posted'

    # The captured report was published between these two trades on the same day.
    early = buy(occurred_at='2026-10-27T10:00:00+08:00')
    late = buy(kind='sell', broker_id='sale', occurred_at='2026-10-27T14:00:00+08:00', report_id=report_id)
    assert submit(book, batch(book, events=[early, late], cash='200000', positions={}))['status'] == 'posted'
    morning, afternoon = invoke(ctx, 'account_research_coverage', {})['rows']
    assert (morning['event_type'], morning['available_report_id'], morning['stated_report_id']) == ('buy', None, None)
    assert (afternoon['event_type'], afternoon['available_report_id'], afternoon['stated_report_id']) == (
        'sell', report_id, report_id)

    correction = late.model_copy(update={'report_id': None})
    dividend = buy(kind='dividend', shares=0, price=0, cash='2500', broker_id='div',
                   occurred_at='2026-10-28T09:00:00+08:00')
    other = buy(code='000858', broker_id='next', price='120', occurred_at='2026-10-29T10:00:00+08:00')
    corrected = batch(book, version=1, events=[correction, dividend, other], voids=[afternoon['event_id']],
                      cash='190500', positions={'000858': 100})
    assert submit(book, corrected)['status'] == 'posted'
    first, second, third = invoke(ctx, 'account_research_coverage', {})['rows']
    assert first == morning and second['event_id'] != afternoon['event_id']
    assert (second['available_report_id'], second['same_day'], second['stated_report_id']) == (report_id, 1, None)
    assert (third['company_key'], third['available_report_id']) == ('000858', None)


def test_research_coverage_refuses_an_unbound_source(book):
    conn = book[0]
    ctx = Context(conn, book[2].parent / 'app.db', book[1])
    with pytest.raises(ToolError, match='绑定') as error:
        invoke(ctx, 'account_research_coverage', {})
    assert error.value.status == 409
