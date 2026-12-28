"""Frozen blind-card thresholds for candidate discovery and second checks."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import sqlite3
from typing import Literal

from a_share_research import contract, report, research_queries, stance
from a_share_research.core import stock_codes

# Reserve the second run for a candidate approaching its buy price.
RERUN_DISTANCE = Decimal('0.10')
# Stances under which a company counts as ready once its price and second check agree.
OPENING_STANCES = ('等价格', '现在分批')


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
    older_body = report.load_report_body(row['body'], conn)
    return any(report.event_evidence(older_body, e)['state'] not in report.RESOLVED for e in items)


@dataclass
class PeriodEvidence:
    cards: list[dict]
    status: Literal['无卡', '单卡待二检', '缺独立二检', '首卡未覆盖重大披露', '已独立二检']
    auto_after: str | None = None

    def is_ready(self, close) -> bool:
        return self.status == '已独立二检' and all(
            c['stance_action'] in OPENING_STANCES and stance.within_distance(close, c['threshold'], Decimal(0))
            for c in self.cards)

    def confidence(self, close) -> str:
        """Whether this price passes one report or an independent pair; it says nothing about how right they are."""
        if self.status != '已独立二检':
            return '尚无独立报告互证'
        return '现价满足两份独立报告的买入门槛' if self.is_ready(close) else '两份独立报告未同时支持现价'

    def needs_check(self, close) -> bool:
        return (self.status in ('单卡待二检', '缺独立二检', '首卡未覆盖重大披露')
                and self.cards[0]['stance_action'] in OPENING_STANCES
                and stance.within_distance(close, self.cards[0]['threshold'], RERUN_DISTANCE))

    def auto_check_key(self, conn: sqlite3.Connection, code: str, now: str) -> str | None:
        """Return the newest report's unused automatic slot, so a later report on the same coverage opens another."""
        # A tie cannot confirm the pair; wait rather than spending the only request key.
        if self.auto_after is None or now <= self.auto_after:
            return None
        key = f"ready:{code}:{self.cards[0]['period']}:{self.cards[0]['report_id']}"
        return None if conn.execute('SELECT 1 FROM runs WHERE request_id=?', (key,)).fetchone() else key


def period_evidence(conn: sqlite3.Connection, card: dict | None, day: date) -> PeriodEvidence:
    """The two newest formal blind runs with a stance on the newest coverage, newest first."""
    if card is None:
        return PeriodEvidence([], '无卡')
    inputs = ('stance_calc', 'valuation_calc', 'market_date', 'prior', 'parent_report_id', 'verdict')
    rows = conn.execute(f"""
        WITH formal AS (
            SELECT r.id, r.created_at, coalesce(r.coverage,r.period) AS period
            FROM reports r JOIN runs u ON u.id=r.run_id
            WHERE r.company_key=? AND {research_queries.BLIND_FORMAL_REPORT}
        )
        SELECT f.id, f.period, u.id AS run_id, u.created_at AS requested_at, u.finished_at,
               u.intent, json_extract(u.identity, '$.contract') AS contract,
               (COALESCE(json_extract(u.request, '$.holdings_context'), 0) = 0
                AND json_extract(u.request, '$.holdings_snapshot') IS NULL) AS isolated
        FROM formal f JOIN reports r ON r.id=f.id JOIN runs u ON u.id=r.run_id
        WHERE f.period=(SELECT max(period) FROM formal)
        ORDER BY f.created_at DESC, f.id DESC
        """, (card['code'],)).fetchall()
    if not rows or not rows[0]['period'] or rows[0]['id'] != card['report_id']:
        return PeriodEvidence([], '无卡')
    result = []
    isolated = bool(rows[0]['isolated'])
    for row in rows:
        # Parsing a body dominates this read and the newest pair usually settles it, so load bodies one by one.
        stored, = conn.execute(f"SELECT {research_queries.report_fields_sql(inputs)} FROM reports r WHERE r.id=?",
                               (row['id'],)).fetchone()
        body = report.load_report_body(stored, fields=inputs)
        if row is rows[0]:
            isolated = isolated and body['prior'] is None and body['parent_report_id'] is None
        frozen = body['stance_calc']
        if frozen is None:
            if row['id'] == card['report_id']:
                return PeriodEvidence([], '无卡')
            # Reports before the stance contract carry no threshold and cannot confirm or block readiness.
            continue
        fields = stance.stance_summary(body, {})
        result.append(dict(report_id=row['id'], run_id=row['run_id'], contract=row['contract'], period=row['period'],
                           market_date=body.get('market_date'), verdict=body.get('verdict'),
                           stance_action=fields['stance_action'], threshold=stance.buy_threshold(fields, stance.hurdle_price(body), day)))
        if len(result) == 1:
            continue
        newest = rows[0]
        # Run timestamps are canonical Shanghai ISO seconds. A tie cannot prove the required order.
        confirmed = (newest['intent'] == 'blind_second_check'
                     and type(newest['contract']) is int
                     and newest['contract'] >= contract.MIN_INDEPENDENT_SECOND_CHECK_CONTRACT
                     and row['finished_at'] is not None
                     and newest['requested_at'] > row['finished_at']
                     and isolated)
        if not confirmed:
            # Only the next, independent card can confirm the latest ordinary continuation.
            return PeriodEvidence(result, '缺独立二检', None if newest['intent'] == 'blind_second_check' else newest['finished_at'])
        if _older_missed_material_event(conn, card['code'], row['id'], row['period']):
            # A check is shown only unsettled events, so another automatic one may miss this event again, without end.
            return PeriodEvidence(result, '首卡未覆盖重大披露')
        return PeriodEvidence(result, '已独立二检')
    return PeriodEvidence(result, '单卡待二检', rows[0]['finished_at'])
