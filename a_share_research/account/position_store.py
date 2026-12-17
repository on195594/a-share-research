"""Explicit cost openings and atomic journal-driven economic projections."""
import json
from datetime import date
from pathlib import Path

from a_share_research import db, gate
from a_share_research.account import LedgerError, account_key, authorize, evidence, positions
from a_share_research.account.reconciliation import Event, Opening, identity, money


def initialize(conn, principal, account_id: str, seeds: list[positions.PositionSeed],
               evidence_directory: Path, evidence_hashes: list[str]) -> dict:
    """Attach an evidenced cost basis at the account opening, before any financial events."""
    account_id = account_key(account_id)
    seeds = [positions.PositionSeed.model_validate(s) for s in seeds]
    if not evidence_hashes:
        raise LedgerError('成本期初须有明确证据', 422)
    basis = [s.model_dump(mode='json') for s in seeds]
    with db.transaction(conn):
        authorize(conn, principal)
        evidence.require(evidence_directory, evidence_hashes)
        book = conn.execute('SELECT * FROM account_books WHERE account_id=?',(account_id,)).fetchone()
        if book is None:
            raise LedgerError('须先建立账户股数现金期初', 404)
        if book['cost_basis'] is not None:
            if json.loads(book['cost_basis']) != basis or json.loads(book['cost_evidence']) != evidence_hashes:
                raise LedgerError('成本期初已存在且不同，不能覆盖')
        else:
            if book['version'] or conn.execute('SELECT 1 FROM account_journal WHERE account_id=?',(account_id,)).fetchone():
                raise LedgerError('须在首笔入账前建立成本期初')
            opening = Opening.model_validate_json(book['opening'])
            projection = positions.replay(seeds, [], {})
            if projection['positions'] != {k:v for k,v in opening.positions.items() if v}:
                raise LedgerError('成本期初股数与账户期初不一致')
            if any(s.buy_date > date.fromisoformat(book['opened_at'][:10]) for s in seeds):
                raise LedgerError('持仓建仓日期晚于账户期初')
            conn.execute('UPDATE account_books SET cost_opened_at=?,cost_evidence=?,cost_basis=?,cost_projection=?'
                         ' WHERE account_id=?', (db.now(),gate.canonical(evidence_hashes),gate.canonical(basis),
                                                 gate.canonical(projection),account_id))
    return state(conn, principal, account_id)


def state(conn, principal, account_id: str) -> dict:
    authorize(conn, principal)
    row = conn.execute('SELECT * FROM account_books WHERE account_id=?',(account_key(account_id),)).fetchone()
    if row is None or row['cost_projection'] is None:
        raise LedgerError('尚未提供明确成本期初，不能由股数和现金推导', 404)
    return dict(account_id=row['account_id'],version=row['version'],
                cash_flow_scope='since_opening',projection=json.loads(row['cost_projection']))


def active_journal(conn, account_id: str):
    """Read the account's surviving financial events in their replay order."""
    return conn.execute('SELECT j.* FROM account_journal j LEFT JOIN account_voids v ON v.event_id=j.id '
                        'WHERE j.account_id=? AND v.event_id IS NULL ORDER BY j.id', (account_id,)).fetchall()


def active_batch_requests(conn, rows):
    """Yield each original request with its active business IDs in journal order."""
    active = {}
    for row in rows:
        active.setdefault(row['batch_id'], []).append(row['business_id'])
    for batch_id, business_ids in active.items():
        raw, = conn.execute('SELECT request FROM account_batches WHERE id=?', (batch_id,)).fetchone()
        yield json.loads(raw), business_ids


_CONTEXT_PARSERS = {
    # Frozen requests retain their original bytes; only the economic name enters replay.
    'position_entries': lambda v: positions.PositionEntry(name=v.get("name")),
    'position_dividends': str,
    'position_distributions': money,
}


def batch_context(account_id, batches, field):
    parse = _CONTEXT_PARSERS[field]
    context = {}
    for request, business_ids in batches:
        by_business_id = {identity(Event.model_validate(request['events'][int(i)]), account_id): parse(value)
                          for i, value in request.get(field, {}).items()}
        if by_business_id:
            context.update((key, by_business_id[key]) for key in business_ids if key in by_business_id)
    return context


def inspect(conn, *, account_id: str | None = None):
    query = 'SELECT * FROM account_books WHERE cost_basis IS NOT NULL'
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='account_position_books'").fetchone():
        # Backups taken before v41 kept the cost book in its own table; a version drift leaves no projection to match.
        query = ('SELECT b.*,p.basis AS cost_basis,CASE WHEN p.version=b.version THEN p.projection END AS cost_projection'
                 ' FROM account_books b JOIN account_position_books p USING(account_id) WHERE 1')
    books = conn.execute(query) if account_id is None else conn.execute(query + ' AND account_id=?', (account_id,))
    problems = []
    for book in books:
        account = book['account_id']
        try:
            if book['cost_projection'] is None:
                raise ValueError('账户或版本不一致')
            seeds = [positions.PositionSeed.model_validate(s) for s in json.loads(book['cost_basis'])]
            opening = Opening.model_validate_json(book['opening'])
            if positions.replay(seeds,[],{})['positions'] != {k:v for k,v in opening.positions.items() if v}:
                raise ValueError('期初股数不一致')
            rows = active_journal(conn, account)
            batches = list(active_batch_requests(conn, rows))
            replayed = positions.replay(seeds,[(r['business_id'],Event.model_validate_json(r['event'])) for r in rows],
                                        batch_context(account, batches, 'position_entries'),
                                        dividend_cycles=batch_context(account, batches, 'position_dividends'))
            if replayed != json.loads(book['cost_projection']) or replayed['positions'] != json.loads(book['projection'])['positions']:
                raise ValueError('成本或股数重放不一致')
        except (ValueError, TypeError, KeyError, IndexError) as exc:
            problems.append(f'账户成本 {account}：{exc}')
    return problems
