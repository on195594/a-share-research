"""One allocation of posted, non-voided trades to the final plan of each close."""

from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
import json
import sqlite3

from a_share_research import capital_recommendations, db, research_queries


def _matching_legs(legs: list[dict], changes: list[dict]) -> list[dict]:
    counts = Counter()
    executable = []
    for leg, _, valid_until, _ in capital_recommendations.joined_executions(legs, changes):
        signature = (leg['side'], leg['code'], int(leg['executed_shares']))
        occurrence = counts[signature]
        counts[signature] += 1
        executable.append(dict(side=leg['side'], code=leg['code'], shares=signature[2],
                               valid_until=valid_until, occurrence=occurrence))
    return executable


def changes(conn: sqlite3.Connection, account_scope: str | None, *,
            corrected: bool = False) -> Iterator[tuple[sqlite3.Row, dict]]:
    """Group identical execution windows, independent of simulation scoring and selection.

    ``corrected`` adds the decisions the owner replaced. They are scored, but no trade may be matched to them.
    """
    eligible = (capital_recommendations.SCORED_PER_CLOSE_DAY if corrected
                else capital_recommendations.LATEST_PER_CLOSE_DAY)
    seen_trades = {}
    for row in conn.execute(f"""
        SELECT r.id, r.close_day, r.snapshot ->> '$.as_of' AS as_of,
               r.proposal -> '$.changes' AS changes, r.ruling -> '$.legs' AS legs,
               r.ruling -> '$.origin' AS origin_json,
               r.ruling -> '$.reductions' AS reductions, r.snapshot -> '$.holdings' AS holdings,
               r.snapshot ->> '$.total_assets' AS total_assets, r.snapshot ->> '$.cash' AS cash, s.result, s.error,
               c.corrects_id, c.reason AS correction_reason, by.recommendation_id AS corrected_by
        FROM capital_recommendations r LEFT JOIN capital_simulations s ON s.recommendation_id=r.id
        LEFT JOIN capital_corrections c ON c.recommendation_id=r.id
        LEFT JOIN capital_corrections by ON by.corrects_id=r.id
        WHERE r.account_scope=? AND r.proposal ->> '$.decision'='change'
          AND {eligible}
        ORDER BY r.close_day, r.id
    """, (account_scope,)):
        legs = json.loads(row['legs'])
        changes = json.loads(row['changes'])
        holdings = json.loads(row['holdings'])
        executable = _matching_legs(legs, changes)
        picks, trades = [], []
        for leg in executable:
            position = (leg['side'], leg['code'], holdings.get(leg['code'], {}).get('shares', 0))
            picks.append(position)
            trades.append((position, leg['shares']))
        selection_key = tuple(sorted(picks))
        trade_key = tuple(sorted(trades))
        live = row['corrected_by'] is None
        trade_repeat, root_id = seen_trades.get(trade_key, (None, row['id'])) if live else (None, row['id'])
        if live and trade_key and trade_repeat is None:
            seen_trades[trade_key] = (row['close_day'], root_id)
        yield row, dict(id=row['id'], root_id=root_id, close_day=row['close_day'],
                        as_of=research_queries.aware_shanghai(row['as_of']), repeat_of=trade_repeat, corrected_by=row['corrected_by'],
                        executable_legs=executable, selection_key=selection_key, holdings=holdings, legs=legs)


@dataclass
class Matches:
    missing_reason: str | None
    trades: list[dict]
    legs: dict[int, list[dict]]

    def summary(self, record: dict) -> dict:
        if not record['executable_legs']:
            return dict(status='no_trade')
        if self.missing_reason:
            return dict(status='unknown', reason=self.missing_reason)
        legs = self.legs[record['root_id']]
        total = sum(leg['shares'] for leg in legs)
        matched = total - sum(leg['remaining_shares'] for leg in legs)
        if matched:
            status = 'executed' if matched == total else 'partial'
        else:
            status = 'pending' if any(leg['pending'] for leg in legs) else 'unexecuted'
        return dict(status=status, matched_shares=matched, total_shares=total)

    def fills(self, record: dict) -> list[dict]:
        """How much of each advised trade the owner made, one line per side and stock."""
        lines: dict[tuple, dict] = {}
        for leg in self.legs.get(record['root_id'], ()) if record['executable_legs'] else ():
            line = lines.setdefault((leg['side'], leg['code']), dict(side=leg['side'], code=leg['code'], shares=0, filled=0))
            line['shares'] += leg['shares']
            line['filled'] += leg['shares'] - leg['remaining_shares']
        return list(lines.values())


def match(conn: sqlite3.Connection, account_scope: str | None, records: list[dict]) -> Matches:
    """Match surviving trades for review, not permission to carry out the rest of a plan."""
    if not records:
        return Matches(None, [], {})
    account_row = conn.execute(
        "SELECT account_id FROM account_books WHERE is_bound=1 AND account_scope=?", (account_scope,),
    ).fetchone()
    if account_row is None or account_row[0] is None:
        return Matches('未绑定账本', [], {})
    account_id = account_row[0]

    earliest_as_of = min(rec['as_of'] for rec in records)
    trades: list[dict] = []
    for tr in conn.execute("""
        SELECT j.id, j.occurred_at, j.event
        FROM account_journal j
        JOIN account_batches b ON b.id = j.batch_id
        WHERE j.account_id = ?
          AND b.status = 'posted'
          AND j.event ->> '$.kind' IN ('buy', 'sell')
          AND NOT EXISTS (SELECT 1 FROM account_voids v WHERE v.event_id = j.id)
        ORDER BY j.occurred_at, j.id
    """, (account_id,)):
        occurred = datetime.fromisoformat(tr['occurred_at']).astimezone(db.SHANGHAI)
        if occurred <= earliest_as_of:
            continue
        event = json.loads(tr['event'])
        shares = int(event['shares'])
        price = Decimal(str(event['price']))
        trades.append(dict(id=tr['id'], occurred_at=occurred, date=occurred.date().isoformat(), side=event['kind'],
                           code=event['code'], price=price, shares=shares, remaining_shares=shares))

    # Repeats share one quantity, not the time between expired and renewed instructions.
    root_index: dict[tuple, dict] = {}
    for rec in records:
        for leg in rec['executable_legs']:
            key = (rec['root_id'], leg['side'], leg['code'], leg['shares'], leg['occurrence'])
            if rec['repeat_of'] is None:
                root_index[key] = dict(rec_id=rec['id'], windows=[], side=leg['side'], code=leg['code'],
                                       shares=leg['shares'], remaining_shares=leg['shares'])
            root_index[key]['windows'].append((rec['as_of'], date.fromisoformat(leg['valid_until'])))

    root_legs = root_index.values()
    for leg in root_legs:
        for trade in trades:
            if leg['remaining_shares'] <= 0:
                break
            if trade['remaining_shares'] <= 0:
                continue
            if (trade['side'] == leg['side'] and trade['code'] == leg['code']
                    and any(start < trade['occurred_at'] and trade['occurred_at'].date() <= end
                            for start, end in leg['windows'])):
                matched = min(leg['remaining_shares'], trade['remaining_shares'])
                leg['remaining_shares'] -= matched
                trade['remaining_shares'] -= matched

    today = date.fromisoformat(db.now()[:10])
    by_root = defaultdict(list)
    for leg in root_legs:
        leg['pending'] = leg['remaining_shares'] > 0 and any(end >= today for _, end in leg['windows'])
        by_root[leg['rec_id']].append(leg)
    return Matches(None if trades else '首份改变建议后缺少已入账成交记录', trades, dict(by_root))


def progress(conn: sqlite3.Connection, account_id: str | None, snapshot: dict, legs: list[dict],
             changes: list[dict]) -> tuple[bool, int, dict[int, int] | None]:
    """Only postings that exactly followed this plan leave its remaining orders eligible."""
    changed, count = capital_recommendations.postings_since(conn, account_id, snapshot)
    fills = followed(conn, account_id, snapshot, legs, changes) if changed else None
    return changed and fills is None, count, fills


def followed(conn: sqlite3.Connection, account_id: str | None, snapshot: dict, legs: list[dict],
             changes: list[dict]) -> dict[int, int] | None:
    """Shares filled per ruled leg while every posting since the freeze carried out this plan, else None.

    The plan was ruled as a whole down to its worst prices, so the rest of it still stands only when nothing else
    moved: any other entry, a quantity or price outside the ruling, or a void of an earlier entry ends that.
    """
    # Records from before the watermark was frozen cannot be told apart from later postings.
    if account_id is None or (since := snapshot.get('posted_batch_id')) is None:
        return None
    if conn.execute("""SELECT 1 FROM account_voids v JOIN account_journal j ON j.id=v.event_id
                       WHERE j.account_id=? AND v.batch_id>? AND j.batch_id<=? LIMIT 1""",
                    (account_id, since, since)).fetchone():
        return None
    plan = [(leg, valid_until, proposed.get('order'), int(leg['executed_shares']))
            for leg, _, valid_until, proposed in capital_recommendations.joined_executions(legs, changes)]
    filled = {int(leg['index']): 0 for leg, *_ in plan}
    frozen = research_queries.aware_shanghai(snapshot['as_of'])
    for raw, in conn.execute("""SELECT j.event FROM account_journal j JOIN account_batches b ON b.id=j.batch_id
                                WHERE j.account_id=? AND b.status='posted' AND b.id>?
                                  AND NOT EXISTS (SELECT 1 FROM account_voids v WHERE v.event_id=j.id)
                                ORDER BY j.occurred_at, j.id""", (account_id, since)):
        event = json.loads(raw)
        if event['kind'] not in ('buy', 'sell'):
            return None
        at = research_queries.aware_shanghai(event['occurred_at'])
        if at <= frozen:
            return None
        left, price = int(event['shares']), Decimal(str(event['price']))
        for leg, valid_until, order, shares in plan:
            if (leg['side'], leg['code']) != (event['kind'], event['code']) or at.date().isoformat() > valid_until or order is None:
                continue
            worst = order.get('worst_price')  # Only a sale may have none: it goes through at any price.
            if worst is not None and (price > Decimal(str(worst)) if leg['side'] == 'buy' else price < Decimal(str(worst))):
                continue
            index = int(leg['index'])
            taken = min(left, shares - filled[index])
            filled[index] += taken
            left -= taken
        if left:
            return None
    return filled


def _advice(row: sqlite3.Row) -> dict:
    proposal = json.loads(row['proposal'])
    decision = dict(recommendation_id=row['id'], close_day=row['close_day'], decision=proposal['decision'])
    if proposal['decision'] == 'keep':
        return decision | dict(reason=proposal.get('keep_reason'))
    return decision | dict(
        net_shares=capital_recommendations.net_trades(json.loads(row['legs'])),
        reasons=[{key: change[key] for key in ('reason_vs_keep', 'invalidating_evidence', 'valid_until')}
                 for change in proposal['changes']])


def replacing(conn: sqlite3.Connection, scope: str, close_day: str) -> dict | None:
    """Only a same-close rerun needs the recommendation it supersedes."""
    row = conn.execute("""
        SELECT id, close_day, proposal, ruling -> '$.legs' AS legs FROM capital_recommendations
        WHERE account_scope=? AND close_day=? ORDER BY id DESC LIMIT 1
    """, (scope, close_day)).fetchone()
    return None if row is None else _advice(row)


def previous(conn: sqlite3.Connection, scope: str, close_day: str) -> dict | None:
    """The newest advice from an earlier close, with why the owner changed it and which trades they disagreed with.

    Older advice, trades and the other responses, which only explain a missed fill, stay out."""
    row = conn.execute("""
        SELECT id, close_day, proposal, ruling -> '$.legs' AS legs FROM capital_recommendations
        WHERE account_scope=? AND close_day<? ORDER BY close_day DESC, id DESC LIMIT 1
    """, (scope, close_day)).fetchone()
    if row is None:
        return None
    corrections = conn.execute("""
        SELECT c.reason FROM capital_corrections c JOIN capital_recommendations r ON r.id=c.recommendation_id
        WHERE r.account_scope=? AND r.close_day=? ORDER BY r.id
    """, (scope, row['close_day'])).fetchall()
    holdings = json.loads(row['proposal'])['holdings']
    responses = capital_recommendations.latest_responses(conn, row['id'])
    return _advice(row) | dict(
        holdings={code: {key: held[key] for key in ('action', 'reason') if key in held} for code, held in holdings.items()},
        owner_corrections=[reason for reason, in corrections],
        owner_objections={code: said['note'] for code, said in responses.items() if said['response'] == 'disagreed'})
