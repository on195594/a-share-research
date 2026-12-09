"""Frozen blind-card thresholds for candidate discovery and new positions."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import json
import sqlite3
from typing import Literal

from a_share_research import contract, db, scans, stance, stock_codes, valuation

# Reserve the second run for a candidate approaching its buy price.
RERUN_DISTANCE = Decimal('0.10')
# Refresh disclosures in a wider band so research can finish before the price reaches the buy range.
REFRESH_DISTANCE = Decimal('0.25')


def hurdle_price(card: dict) -> float | None:
    return ((card.get('valuation_calc') or {}).get('v2') or {}).get('support_below')


def card_threshold(card: dict, day: date) -> float | None:
    return _threshold(stance.stance_summary(card, {}), hurdle_price(card), day)


def _threshold(row: dict, hurdle, day: date) -> float | None:
    wait = stance.active_wait_price(row, day)
    value = valuation.finite_number(hurdle if wait is None else wait)
    return float(value) if value is not None and value > 0 else None


def within_distance(close, threshold, distance: Decimal) -> bool:
    price = valuation.finite_number(close)
    limit = valuation.finite_number(threshold)
    return price is not None and price > 0 and limit is not None and limit > 0 and price <= limit * (1 + distance)


def _older_missed_material_event(conn: sqlite3.Connection, code: str, older_report_id: int, older_period: str) -> bool:
    # The card status only proves some later report settled each event; a confirming pair also needs the
    # older judgment itself to have read it, so a card made before a material disclosure cannot vote.
    company_key = stock_codes.normalize_key(code)
    items = [
        e for e in scans.events(conn, code=company_key)
        if e['severity'] >= 2
        and e['kind'] in ('major_risk', 'forecast')
        and e['action'] in ('deferred', 'queued_review', 'covered')
        and e['announced'] >= older_period
    ]
    if not items:
        return False
    row = conn.execute("SELECT body FROM reports WHERE id = ?", (older_report_id,)).fetchone()
    older_body = json.loads(row['body']) if row and row['body'] else {}
    return any(scans.event_evidence(older_body, e)['state'] not in scans.RESOLVED for e in items)


@dataclass
class PeriodEvidence:
    cards: list[dict]
    status: Literal['无卡', '单卡待二检', '缺独立二检', '首卡未覆盖重大披露', '已独立二检']

    def is_ready(self, close) -> bool:
        return self.status == '已独立二检' and all(
            c['stance_action'] in ('等价格', '现在分批') and within_distance(close, c['threshold'], Decimal(0))
            for c in self.cards)

    def auto_check_due(self, close) -> bool:
        # A missing confirmation on an existing pair is not permission to buy another study.
        return (self.status == '单卡待二检' and self.cards[0]['stance_action'] in ('等价格', '现在分批')
                and within_distance(close, self.cards[0]['threshold'], RERUN_DISTANCE))


def period_evidence(conn: sqlite3.Connection, card: dict | None, day: date) -> PeriodEvidence:
    """The two newest formal blind runs with a stance on the newest coverage, newest first."""
    if card is None:
        return PeriodEvidence([], '无卡')
    rows = conn.execute(f"""
        WITH formal AS (
            SELECT r.id, r.created_at, coalesce(r.coverage,r.period) AS period
            FROM reports r JOIN runs u ON u.id=r.run_id
            WHERE r.company_key=? AND {db.BLIND_FORMAL_REPORT}
        )
        SELECT f.id, f.period, u.id AS run_id, u.created_at AS requested_at, u.finished_at,
               json_type(u.request, '$.independent') AS independent, json_extract(u.identity, '$.contract') AS contract,
               json_extract(r.body, '$.stance_calc', '$.valuation_calc.v2.support_below', '$.market_date', '$.material_sha256') AS inputs
        FROM formal f JOIN reports r ON r.id=f.id JOIN runs u ON u.id=r.run_id
        WHERE f.period=(SELECT max(period) FROM formal)
        ORDER BY f.created_at DESC, f.id DESC
        """, (card['code'],)).fetchall()
    if not rows or not rows[0]['period'] or rows[0]['id'] != card['report_id']:
        return PeriodEvidence([], '无卡')
    result = []
    for row in rows:
        frozen, hurdle, market_date, material_sha256 = json.loads(row['inputs'])
        if frozen is None:
            if row['id'] == card['report_id']:
                return PeriodEvidence([], '无卡')
            # Reports before the stance contract carry no threshold and cannot confirm or block readiness.
            continue
        fields = stance.stance_summary({'stance_calc': frozen}, {})
        result.append(dict(report_id=row['id'], run_id=row['run_id'], contract=row['contract'], period=row['period'],
                           market_date=market_date, material_sha256=material_sha256,
                           stance_action=fields['stance_action'], threshold=_threshold(fields, hurdle, day)))
        if len(result) == 1:
            continue
        newest = rows[0]
        # Run timestamps are canonical Shanghai ISO seconds. A tie cannot prove the required order.
        confirmed = (newest['independent'] == 'true'
                     and contract.supports_independent_second_check(newest['contract'])
                     and row['finished_at'] is not None
                     and newest['requested_at'] > row['finished_at'])
        if confirmed:
            # Each report binds to its own frozen input, not to the other run's material or market day.
            bound = conn.execute("""
                SELECT count(*) FROM reports r JOIN runs u ON u.id=r.run_id
                WHERE r.id IN (?, ?) AND length(json_extract(r.body,'$.material_sha256'))=64
                  AND json_extract(r.body,'$.material_sha256')=json_extract(u.identity,'$.material_sha256')
                  AND json_extract(r.body,'$.material_sha256')=json_extract(u.material,'$.sha256')
                  AND (r.id != ? OR (json_type(u.material,'$.data.extra.context')='array'
                       AND json_array_length(u.material,'$.data.extra.context')=0
                       AND json_extract(u.material,'$.data.extra.prior') IS NULL))
                """, (newest['id'], row['id'], newest['id'])).fetchone()[0]
            confirmed = bound == 2
        if not confirmed:
            return PeriodEvidence(result, '缺独立二检')
        if _older_missed_material_event(conn, card['code'], row['id'], row['period']):
            # Another independent check pairs with the current newer card, which must itself have read the event.
            return PeriodEvidence(result, '首卡未覆盖重大披露')
        return PeriodEvidence(result, '已独立二检')
    return PeriodEvidence(result, '单卡待二检')
