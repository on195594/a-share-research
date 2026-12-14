"""Read the owner candidate library from the same blind cards used after close."""
from datetime import date
from decimal import Decimal
import sqlite3

from a_share_research import db, overview, ready_set, research_queries, stance
from a_share_research.account import ledger
from a_share_research.core import boards


def _sources(conn) -> dict[str, str]:
    # The first published blind card establishes provenance; later scans and confirmations retain it.
    rows = conn.execute(f"""
        WITH first AS (
            SELECT u.id, u.company_key, row_number() OVER (
                PARTITION BY r.company_key ORDER BY r.created_at, r.id) AS seq
            FROM reports r JOIN runs u ON u.id=r.run_id WHERE {research_queries.BLIND_FORMAL_REPORT}
        )
        SELECT f.company_key, coalesce(original.intent, u.intent) AS intent
        FROM first f JOIN runs u ON u.id=f.id
        LEFT JOIN runs original ON u.request_id GLOB 'web-retry:*'
            AND original.id=CAST(substr(u.request_id,11) AS INTEGER)
        WHERE f.seq=1
    """)
    sources = {}
    for row in rows:
        sources[row['company_key']] = {
            'batch_screen': '年度池', 'capital_followup': '资金补证', 'discovery_screen': '事件发现',
        }.get(row['intent'], '所有者')
    return sources


def library(conn: sqlite3.Connection) -> dict:
    visible, rest, gaps = [], [], []
    with db.transaction(conn, immediate=False):
        try:
            account = ledger.verified_bound_account(conn, verify_evidence=False)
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

        sources = _sources(conn)
        history = research_queries.ScanHistory(conn)
        day = date.fromisoformat(db.now()[:10])
        for code in sorted(held | sources.keys(), key=lambda c: (c not in held, c)):
            card = research_queries.card_or_none(conn, code, history=history)
            valid = card is not None and card['status'] == '有效'
            if code not in held and (card is None or history.announcements.get(code)):
                continue
            quote = history.close(code)
            close = quote['last_close']
            evidence = ready_set.period_evidence(conn, card, day)
            thresholds = [c['threshold'] for c in evidence.cards]
            if not evidence.cards and card and (single := stance.card_threshold(card, day)) is not None:
                # A pre-stance card can still have a frozen hurdle, but cannot confirm a new position.
                thresholds = [single]
            limit = min(thresholds) if thresholds and None not in thresholds else None
            distance = Decimal(str(close)) / Decimal(str(limit)) - 1 if close and limit else None
            untradable = not boards.advisable(code, blocked)
            row = dict(code=code, name=card['name'] if card else names.get(code), held=code in held,
                       card=card, source=sources.get(code), thresholds=thresholds,
                       close=close, close_date=quote['last_close_date'], distance=distance,
                       confirmation=evidence.status, pair=evidence.cards,
                       blocked_board=boards.LABELS[boards.board(code)] if untradable else None,
                       ready=None if gaps or code in held else valid and not untradable and evidence.is_ready(close))
            near = valid and not untradable and stance.within_distance(close, limit, ready_set.RERUN_DISTANCE)
            (visible if code in held or near else rest).append(row)
    visible.sort(key=lambda c: (not c['held'], not c['ready'], c['distance'] if not c['held'] else 0))
    return dict(visible=visible, rest=rest, gaps=gaps, near_pct=int(100 * ready_set.RERUN_DISTANCE))
