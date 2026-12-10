"""Verified-source and authorization contracts; fixtures are structural ledger accounts."""
import json

import pytest

from a_share_research import api_keys
from a_share_research.policy import account_view, registry
from a_share_research.tools.registry import Context, ToolError, invoke
from support.policy import bind_empty_ledger
from support.positions import batch, event, submit


def test_bound_account_reads_only_selected_ledger_and_is_read_only(bound_book):
    path, conn, principal, _, _ = bound_book
    before = list(conn.iterdump())
    result = account_view.current(conn, principal)
    assert result['codes'] == ['600001']
    assert result['source']['account_id'] == 'a'
    assert list(conn.iterdump()) == before


def test_unbound_account_and_corrupt_projection_are_rejected(bound_book):
    path, conn, principal, _, _ = bound_book
    conn.execute("UPDATE account_books SET projection=?", (json.dumps({'positions': {}, 'cash': '10000'}),))
    with pytest.raises(registry.PolicyError, match='无法核对'):
        account_view.current(conn, principal)
    conn.execute("UPDATE account_books SET is_bound=0")
    with pytest.raises(registry.PolicyError, match='已核对'):
        account_view.current(conn, principal)


def test_closed_ledger_does_not_resurrect_active_legacy_row(bound_book):
    path, conn, principal, directory, sha = bound_book
    book = (conn, principal, directory, sha)
    assert submit(book, batch(book, [event('sell')], shares=0, cash='11200'))['status'] == 'posted'
    assert account_view.current(conn, principal)['codes'] == []


def test_unconvertible_ledger_code_is_explicit_failure(tmp_path, monkeypatch):
    from a_share_research import db
    path = tmp_path / 'app.db'
    with db.migrate_database(path) as conn:
        principal = api_keys.authenticate(conn, api_keys.create(conn, 'empty'))
        bind_empty_ledger(conn, principal, tmp_path)
        conn.execute(
            "UPDATE account_books SET projection=? WHERE account_id='a'",
            (json.dumps({'positions': {'not-an-a-share': 100}, 'cash': '10000'}),),
        )
        with pytest.raises(registry.PolicyError, match='无法核对'):
            account_view.current(conn, principal)


def test_current_account_rejects_revoked_key(bound_book):
    path, conn, principal, _, _ = bound_book
    context = Context(conn, path, principal)
    assert invoke(context, 'account_current', {})['data']['codes'] == ['600001']
    assert api_keys.revoke(conn, principal.key_id)
    with pytest.raises(ToolError) as denied:
        invoke(context, 'account_current', {})
    assert denied.value.status == 403


def test_verified_empty_ledger_is_distinct_from_missing_source(tmp_path):
    from a_share_research import db
    path = tmp_path / 'app.db'
    with db.migrate_database(path) as conn:
        principal = api_keys.authenticate(conn, api_keys.create(conn, 'empty'))
        bind_empty_ledger(conn, principal, tmp_path)
        assert account_view.current(conn, principal)['codes'] == []
        conn.execute('UPDATE account_books SET is_bound=0')
        with pytest.raises(registry.PolicyError, match='已核对'):
            account_view.current(conn, principal)
