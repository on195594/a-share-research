"""Structural positions, account books and projection inputs."""

from datetime import datetime
from decimal import Decimal

from a_share_research import api_keys, db
from a_share_research.account import evidence, ledger, position_store, positions
from a_share_research.account.reconciliation import Event, Opening, Snapshot
from support.accounts import submit as submit


def policy_account_book(tmp_path):
    for book in cost_book(tmp_path):
        initialize(book)
        yield book


def cost_book(tmp_path):
    conn = db.migrate_database(tmp_path / 'app.db')
    principal = api_keys.authenticate(conn, api_keys.create(conn, 'structural-cost'))
    directory = tmp_path / 'account-evidence'
    sha = evidence.store(directory, b'Structural opening evidence; no investment or broker assertion')
    ledger.initialize(conn, principal, 'a', Opening(positions={'600001':100},cash='10000'),
                      datetime.fromisoformat('2026-11-01T00:00:00+08:00'),directory,sha,tolerance=Decimal(0))
    yield conn, principal, directory, sha
    conn.close()


def seed(**overrides):
    return positions.PositionSeed.model_validate(dict(cycle_id='legacy:1',code='600001',shares=100,
        cost_price='10',buy_date='2026-10-01',name='Structural') | overrides)


def initialize(book, seeds=None, hashes=None):
    return position_store.initialize(book[0],book[1],'a',[seed()] if seeds is None else seeds,
                                     book[2],[book[3]] if hashes is None else hashes)


def event(kind='buy', **overrides):
    return Event.model_validate(dict(kind=kind,code='600001',shares=100,price='12',broker_id='structural-1',
        occurred_at='2026-11-02T10:00:00+08:00') | overrides)


def batch(book, events, *, version=0, shares=200, cash='8800', entries=None, voids=()):
    holding = {'600001':shares} if shares else {}
    values = {'600001':Decimal(shares)*12} if shares else {}
    return ledger.Batch(expected_version=version,events=events,void_event_ids=list(voids),
        evidence_hashes=[book[3]],position_entries=entries or {},
        snapshot=Snapshot(positions=holding,cash=cash,market_values=values,total_assets=Decimal(cash)+sum(values.values())))


def state(book):
    return position_store.state(book[0],book[1],'a')
