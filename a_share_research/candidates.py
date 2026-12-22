"""The research library table: one row per researched or held company, its latest report and close against its card."""
from collections import Counter
from contextlib import nullcontext
from datetime import date
from decimal import Decimal
import sqlite3

from a_share_research import db, overview, reading, ready_set, research_queries, stance
from a_share_research.account import ledger
from a_share_research.core import boards, stock_codes


def _blocker(card, evidence, *, near: bool) -> str | None:
    """What besides the price keeps a card from opening a position; second checks only matter near the threshold."""
    if card is not None and card['status'] != '有效':
        # A card paused by a failed announcement scan keeps its research but cannot be ready.
        return '公告待核实'
    if not near:
        return None
    if not evidence.cards:
        return '缺研究立场'
    if waiting := next((c['stance_action'] for c in evidence.cards
                        if c['stance_action'] not in ready_set.OPENING_STANCES), None):
        return f'立场：{waiting}'
    return None if evidence.status == '已独立二检' else '待独立二检'


def _shared(values) -> str | None:
    """The value most rows have, stated once above the table; only the exceptions repeat it."""
    common = Counter(v for v in values if v).most_common(1)
    return common[0][0] if common else None


def rerun_is_independent(conn: sqlite3.Connection, code: str) -> bool:
    """Whether a blank-question Web rerun should run as an independent blind check."""
    try:
        code = stock_codes.normalize_key(code)
    except ValueError:
        return False
    with nullcontext() if conn.in_transaction else db.transaction(conn, immediate=False):
        try:
            account = ledger.verified_bound_account(conn)
            if code in ledger.holding_codes(conn, account):
                return False
        except (research_queries.RequestError, ledger.LedgerError):
            return False
        card = research_queries.card_or_none(conn, code)
        if card is None or card['status'] != '有效':
            return False
        day = date.fromisoformat(db.now()[:10])
        return bool(ready_set.period_evidence(conn, card, day).cards)


def library(conn: sqlite3.Connection, *, recent: bool = False) -> dict:
    rows, gaps = [], []
    with db.transaction(conn, immediate=False):
        try:
            account = ledger.verified_bound_account(conn)
            held = set(ledger.holding_codes(conn, account))
        except (research_queries.RequestError, ledger.LedgerError) as exc:
            gaps.append(f'持仓范围未核实：{exc}')
            held, names = set(), {}
        else:
            names = overview.holding_names(conn, account)
        try:
            blocked = research_queries.active_untradable_boards(conn)
        except research_queries.RequestError as exc:
            gaps.append(f'板块权限未核实：{exc}')
            blocked = None

        latest = {stock_codes.normalize_key(r['code']): dict(r) for r in reading.latest_reports(conn)}
        history = research_queries.ScanHistory(conn)
        day = date.fromisoformat(db.now()[:10])
        for code in held | latest.keys():
            report = latest.get(code)
            card = research_queries.card_or_none(conn, code, history=history)
            quote = history.close(code)
            close = quote['last_close']
            evidence = ready_set.period_evidence(conn, card, day)
            thresholds = [c['threshold'] for c in evidence.cards]
            if not evidence.cards and card and (single := stance.card_threshold(card, day)) is not None:
                # A pre-stance card can still have a frozen hurdle, but cannot confirm a new position.
                thresholds = [single]
            limit = min(thresholds) if thresholds and None not in thresholds else None
            untradable = not boards.advisable(code, blocked)
            near = limit is not None and stance.within_distance(close, limit, ready_set.RERUN_DISTANCE)
            blocker = _blocker(card, evidence, near=near and code not in held)
            blocked_board = boards.LABELS[boards.board(code)] if untradable else None
            # The next result that would change this judgment, only while that report is the one on the row.
            watch = card['checkpoints'][0]['text'] if (card and report and card['report_id'] == report['id']
                                                       and card['checkpoints']) else None
            rows.append(dict(
                code=code, name=(report and report['name']) or (card and card['name']) or names.get(code),
                held=code in held, report=report, close=close, close_date=quote['last_close_date'], threshold=limit,
                distance=Decimal(str(close)) / Decimal(str(limit)) - 1 if close and limit else None,
                watch=watch, blocker=f'{blocked_board}不可交易' if blocked_board else blocker,
                group='held' if code in held else 'near' if near else 'far',
                ready=(card is not None and blocker is None and not gaps and code not in held and not untradable
                       and evidence.is_ready(close))))
    if recent:
        rows.sort(key=lambda r: (r['report']['created_at'], r['report']['id']) if r['report'] else ('', 0), reverse=True)
    else:
        # Within each group use signed distance, with missing comparisons last.
        rows.sort(key=lambda r: (not r['held'], r['distance'] is None, r['distance'] or 0,
                                 -(r['report']['id'] if r['report'] else 0)))
    waiting = Counter(r['blocker'] or '只差价格' for r in rows if r['group'] == 'near' and not r['ready'])
    return dict(rows=rows, gaps=gaps, waiting=waiting.most_common(), near_distance=ready_set.RERUN_DISTANCE, year=str(day.year),
                close_date=_shared(r['close_date'] for r in rows), coverage=_shared(r['report'] and r['report']['coverage'] for r in rows))
