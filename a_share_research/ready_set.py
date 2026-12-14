"""Frozen blind-card thresholds for candidate discovery and new positions."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import sqlite3
from typing import Literal

from a_share_research import contract, report, research_queries, stance
from a_share_research.core import stock_codes

# Reserve the second run for a candidate approaching its buy price.
RERUN_DISTANCE = Decimal('0.10')
# Older multi-card coverages require the owner's per-company approval; never sweep the backlog.
AUTO_PAIR_FROM = '2026-12-15'


def _older_missed_material_event(conn: sqlite3.Connection, code: str, older_report_id: int, older_period: str) -> bool:
    # The card status only proves some later report settled each event; a confirming pair also needs the
    # older judgment itself to have read it, so a card made before a material disclosure cannot vote.
    company_key = stock_codes.normalize_key(code)
    items = [
        e for e in research_queries.events(conn, code=company_key)
        if e['severity'] >= 2
        and e['kind'] in ('major_risk', 'forecast')
        and e['action'] in ('deferred', 'queued_review', 'covered')
        and e['announced'] >= older_period
    ]
    if not items:
        return False
    row = conn.execute("SELECT body FROM reports WHERE id = ?", (older_report_id,)).fetchone()
    if row is None:
        return True
    older_body = report.load_report_body(row['body'])
    return any(report.event_evidence(older_body, e)['state'] not in report.RESOLVED for e in items)


@dataclass
class PeriodEvidence:
    cards: list[dict]
    status: Literal['无卡', '单卡待二检', '缺独立二检', '首卡未覆盖重大披露', '已独立二检']
    auto_after: str | None = None

    def is_ready(self, close) -> bool:
        return self.status == '已独立二检' and all(
            c['stance_action'] in ('等价格', '现在分批') and stance.within_distance(close, c['threshold'], Decimal(0))
            for c in self.cards)

    def needs_check(self, close) -> bool:
        return (self.status in ('单卡待二检', '缺独立二检', '首卡未覆盖重大披露')
                and self.cards[0]['stance_action'] in ('等价格', '现在分批')
                and stance.within_distance(close, self.cards[0]['threshold'], RERUN_DISTANCE))

    def auto_check_key(self, conn: sqlite3.Connection, code: str, now: str) -> str | None:
        """Return an unused automatic slot for this coverage, independent of the quote."""
        # A tie cannot confirm the pair; wait rather than spending the only request key.
        if self.auto_after is None or now <= self.auto_after:
            return None
        key = f"ready:{code}:{self.cards[0]['period']}"
        return None if conn.execute('SELECT 1 FROM runs WHERE request_id=?', (key,)).fetchone() else key


def period_evidence(conn: sqlite3.Connection, card: dict | None, day: date) -> PeriodEvidence:
    """The two newest formal blind runs with a stance on the newest coverage, newest first."""
    if card is None:
        return PeriodEvidence([], '无卡')
    inputs = ('stance_calc', 'valuation_calc', 'market_date', 'material_sha256')
    rows = conn.execute(f"""
        WITH formal AS (
            SELECT r.id, r.created_at, coalesce(r.coverage,r.period) AS period
            FROM reports r JOIN runs u ON u.id=r.run_id
            WHERE r.company_key=? AND {research_queries.BLIND_FORMAL_REPORT}
        )
        SELECT f.id, f.period, u.id AS run_id, u.created_at AS requested_at, u.finished_at,
               u.intent, json_extract(u.identity, '$.contract') AS contract,
               {research_queries.report_fields_sql(inputs)} AS inputs
        FROM formal f JOIN reports r ON r.id=f.id JOIN runs u ON u.id=r.run_id
        WHERE f.period=(SELECT max(period) FROM formal)
        ORDER BY f.created_at DESC, f.id DESC
        """, (card['code'],)).fetchall()
    if not rows or not rows[0]['period'] or rows[0]['id'] != card['report_id']:
        return PeriodEvidence([], '无卡')
    result = []
    for row in rows:
        body = report.load_report_body(row['inputs'], fields=inputs)
        frozen = body['stance_calc']
        if frozen is None:
            if row['id'] == card['report_id']:
                return PeriodEvidence([], '无卡')
            # Reports before the stance contract carry no threshold and cannot confirm or block readiness.
            continue
        fields = stance.stance_summary(body, {})
        result.append(dict(report_id=row['id'], run_id=row['run_id'], contract=row['contract'], period=row['period'],
                           market_date=body.get('market_date'), material_sha256=body.get('material_sha256'),
                           stance_action=fields['stance_action'], threshold=stance.buy_threshold(fields, stance.hurdle_price(body), day)))
        if len(result) == 1:
            continue
        newest = rows[0]
        # Run timestamps are canonical Shanghai ISO seconds. A tie cannot prove the required order.
        confirmed = (newest['intent'] == 'blind_second_check'
                     and contract.supports_independent_second_check(newest['contract'])
                     and row['finished_at'] is not None
                     and newest['requested_at'] > row['finished_at'])
        if confirmed:
            # Each report binds to its own frozen input, not to the other run's material or market day.
            bound = conn.execute(f"""
                SELECT count(*) FROM reports r JOIN runs u ON u.id=r.run_id
                WHERE r.id IN (?, ?) AND length(json_extract(r.body,'$.material_sha256'))=64
                  AND json_extract(r.body,'$.material_sha256')=json_extract(u.identity,'$.material_sha256')
                  AND json_extract(r.body,'$.material_sha256')=json_extract(u.material,'$.sha256')
                  AND (r.id != ? OR {research_queries.isolated_blind_material_sql('u.material')})
                """, (newest['id'], row['id'], newest['id'])).fetchone()[0]
            confirmed = bound == 2
        if not confirmed:
            # Only the next, independent card can confirm the latest ordinary continuation.
            eligible = all(r['requested_at'][:10] >= AUTO_PAIR_FROM and r['intent'] != 'blind_second_check' for r in rows)
            return PeriodEvidence(result, '缺独立二检', newest['finished_at'] if eligible else None)
        if _older_missed_material_event(conn, card['code'], row['id'], row['period']):
            # Another independent check pairs with the current newer card, which must itself have read the event.
            return PeriodEvidence(result, '首卡未覆盖重大披露')
        return PeriodEvidence(result, '已独立二检')
    first = rows[0]
    return PeriodEvidence(result, '单卡待二检', first['finished_at'] if first['intent'] != 'blind_second_check' else None)
