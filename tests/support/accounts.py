"""Structural ledger events and reconciliation snapshots."""

from decimal import Decimal

from a_share_research.account import ledger
from a_share_research.account.reconciliation import Event, Snapshot


def buy(**changes):
    return Event.model_validate(dict(kind='buy', code='600519', shares=100, price='1400.5',
                                    occurred_at='2026-10-08T15:30:00+08:00', broker_id='trade1') | changes)


def batch(book, *, version=0, events=None, positions=None, cash='59950', voids=()):
    positions = positions if positions is not None else {'600519':100}
    values = {code: Decimal(shares)*100 for code, shares in positions.items() if shares}
    return ledger.Batch(expected_version=version, events=[buy()] if events is None else events,
                        void_event_ids=list(voids), evidence_hashes=[book[3]],
                        snapshot=Snapshot(positions=positions, cash=cash, market_values=values,
                                          total_assets=Decimal(cash)+sum(values.values())))


def submit(book, value):
    return ledger.submit(book[0],book[1],'a',value,book[2])
