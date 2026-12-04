"""Frozen blind-card thresholds for candidate discovery and new positions."""
from datetime import date
from decimal import Decimal
import json
import sqlite3

from a_share_research import db, valuation
from a_share_research.policy.v0 import monitor_research

# Reserve the second run for a candidate approaching its buy price.
RERUN_DISTANCE = Decimal('0.10')
# Refresh disclosures in a wider band so research can finish before the price reaches the buy range.
REFRESH_DISTANCE = Decimal('0.25')


def hurdle_price(card: dict) -> float | None:
    return ((card.get('valuation_calc') or {}).get('v2') or {}).get('support_below')


def card_threshold(card: dict, day: date) -> float | None:
    stance = monitor_research._stance(card, {})
    return _threshold(stance, hurdle_price(card), day)


def _threshold(stance: dict, hurdle, day: date) -> float | None:
    wait = monitor_research.wait_price(stance, day)
    value = valuation.finite_number(hurdle if wait is None else wait)
    return float(value) if value is not None and value > 0 else None


def within_distance(close, threshold, distance: Decimal) -> bool:
    price = valuation.finite_number(close)
    limit = valuation.finite_number(threshold)
    return price is not None and price > 0 and limit is not None and limit > 0 and price <= limit * (1 + distance)


def is_ready(cards: list[dict], close) -> bool:
    return len(cards) >= 2 and all(
        card['stance_action'] != '回避' and within_distance(close, card['threshold'], Decimal(0))
        for card in cards)


def period_cards(conn: sqlite3.Connection, card: dict, day: date) -> list[dict]:
    """The two newest formal blind runs with a stance on the newest coverage, newest first."""
    rows = conn.execute(f"""
        WITH formal AS (
            SELECT r.id, r.created_at, coalesce(r.coverage,r.period) AS period
            FROM reports r JOIN runs u ON u.id=r.run_id
            WHERE r.company_key=? AND {db.BLIND_FORMAL_REPORT}
        )
        SELECT f.id, f.period, json_extract(r.body, '$.stance_calc', '$.valuation_calc.v2.support_below') AS inputs
        FROM formal f JOIN reports r ON r.id=f.id
        WHERE f.period=(SELECT max(period) FROM formal)
        ORDER BY f.created_at DESC, f.id DESC
        """, (card['code'],)).fetchall()
    if not rows or not rows[0]['period'] or rows[0]['id'] != card['report_id']:
        return []
    result = []
    for row in rows:
        frozen, hurdle = json.loads(row['inputs'])
        if frozen is None:
            if row['id'] == card['report_id']:
                return []
            # Reports before the stance contract carry no threshold and cannot confirm or block readiness.
            continue
        stance = monitor_research._stance({'stance_calc': frozen}, {})
        result.append(dict(report_id=row['id'], period=row['period'], stance_action=stance['stance_action'],
                           threshold=_threshold(stance, hurdle, day)))
    # Readiness compares the two newest independent runs; older same-period runs predate the latest contract.
    return result[:2]
