"""Read the owner candidate library from the same blind cards used after close."""
from datetime import date, timedelta
from decimal import Decimal
import sqlite3

from a_share_research import db, event_discovery, overview, ready_set, scans, service
from a_share_research.account.mirror import target_directory
from a_share_research.core import boards
from a_share_research.policy import account_view, registry


def _sources(conn) -> dict[str, str]:
    batches = [row[0] for row in conn.execute('SELECT id FROM batches')]
    capital = {service._request_key('capital-decision', f'{ident}:{code}') for ident, code in conn.execute(
        "SELECT r.id, ask.value ->> '$.code' FROM capital_recommendations r, json_each(r.proposal, '$.research') ask")}

    # The first published blind card establishes provenance; later scans and confirmations retain it.
    rows = conn.execute(f"""
        WITH first AS (
            SELECT u.id, u.company_key, row_number() OVER (
                PARTITION BY r.company_key ORDER BY r.created_at, r.id) AS seq
            FROM reports r JOIN runs u ON u.id=r.run_id WHERE {db.BLIND_FORMAL_REPORT}
        )
        SELECT f.company_key, coalesce(original.request_id, u.request_id) AS key,
               coalesce(original.created_at, u.created_at) AS created_at,
               coalesce(original.batch_id, u.batch_id) AS batch_id
        FROM first f JOIN runs u ON u.id=f.id
        LEFT JOIN runs original ON u.request_id GLOB 'web-retry:*'
            AND original.id=CAST(substr(u.request_id,11) AS INTEGER)
        WHERE f.seq=1
    """)
    sources = {}
    for row in rows:
        code, key = row['company_key'], row['key']
        if row['batch_id'] is not None or any(
            key == service._request_key('screening-batch', f'batch{ident}:{code}') for ident in batches
        ):
            source = '年度池'
        elif key in capital:
            source = '资金补证'
        else:
            # Discovery keys contain the disclosure date, which can precede the enqueue date.
            submitted = date.fromisoformat(row['created_at'][:10])
            dates = (submitted - timedelta(days=i) for i in range(event_discovery.MAX_CALENDAR_LOOKBACK_DAYS))
            event = any(key == service._request_key(event_discovery.REQUESTER, f'{day:%Y%m%d}:{code}') for day in dates)
            source = '事件发现' if event else '所有者'
        sources[code] = source
    return sources


def library(conn: sqlite3.Connection) -> dict:
    visible, rest, gaps = [], [], []
    with db.transaction(conn, immediate=False):
        try:
            current = account_view.verified_current(conn, target_directory(conn), verify_evidence=False)
        except registry.PolicyError as exc:
            gaps.append(f'持仓范围未核实：{exc}')
            held, names = set(), {}
        else:
            held = set(current['codes'])
            names = overview.holding_names(conn, current['source']['watermark']['account_id'])
        try:
            _, manifest = registry._active_policy(conn)
        except registry.PolicyError as exc:
            gaps.append(f'板块权限未核实：{exc}')
            blocked = None
        else:
            blocked = manifest['parameters'].get('untradable_boards', [])

        sources = _sources(conn)
        history = scans.ScanHistory(conn)
        day = date.fromisoformat(db.now()[:10])
        for code in sorted(held | sources.keys(), key=lambda c: (c not in held, c)):
            card = scans.card_or_none(conn, code, history=history)
            valid = card is not None and card['status'] == '有效'
            if code not in held and (card is None or history.announcements.get(code)):
                continue
            quote = history.close(code)
            close = quote['last_close']
            cards = ready_set.period_cards(conn, card, day) if card else []
            thresholds = [c['threshold'] for c in cards]
            if not cards and card and (single := ready_set.card_threshold(card, day)) is not None:
                # A pre-stance card can still have a frozen hurdle, but cannot confirm a new position.
                thresholds = [single]
            limit = min(thresholds) if thresholds and None not in thresholds else None
            distance = Decimal(str(close)) / Decimal(str(limit)) - 1 if close and limit else None
            untradable = not boards.advisable(code, blocked)
            row = dict(code=code, name=card['name'] if card else names.get(code), held=code in held,
                       card=card, source=sources.get(code), thresholds=thresholds,
                       close=close, close_date=quote['last_close_date'], distance=distance,
                       blocked_board=boards.LABELS[boards.board(code)] if untradable else None,
                       ready=None if gaps or code in held else valid and not untradable and ready_set.is_ready(cards, close))
            near = valid and not untradable and ready_set.within_distance(close, limit, ready_set.RERUN_DISTANCE)
            (visible if code in held or near else rest).append(row)
    return dict(visible=visible, rest=rest, gaps=gaps, near_pct=int(100 * ready_set.RERUN_DISTANCE))
