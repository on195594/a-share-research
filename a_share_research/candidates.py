"""The research library table: one row per researched or held company, its latest report and close against its card."""
from datetime import date
from decimal import Decimal
import sqlite3

from a_share_research import db, overview, reading, ready_set, research_queries, stance
from a_share_research.account import ledger
from a_share_research.core import boards, stock_codes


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
            # A card paused by a failed announcement scan keeps its research but cannot be ready.
            usable = card is not None and card['status'] == '有效' and not history.announcements.get(code)
            rows.append(dict(
                code=code, name=(report and report['name']) or (card and card['name']) or names.get(code),
                held=code in held, report=report, close=close, close_date=quote['last_close_date'], threshold=limit,
                distance=Decimal(str(close)) / Decimal(str(limit)) - 1 if close and limit else None,
                blocked_board=boards.LABELS[boards.board(code)] if untradable else None,
                ready=usable and not gaps and code not in held and not untradable and evidence.is_ready(close)))
    if recent:
        rows.sort(key=lambda r: (r['report']['created_at'], r['report']['id']) if r['report'] else ('', 0), reverse=True)
    else:
        # Within each group use signed distance, with missing comparisons last.
        rows.sort(key=lambda r: (not r['held'], r['distance'] is None, r['distance'] or 0,
                                 -(r['report']['id'] if r['report'] else 0)))
    return dict(rows=rows, gaps=gaps)
