"""Narrow disclosure discovery and K2 review scheduling; no account or notification writes."""

from collections import Counter, defaultdict
from contextlib import nullcontext
from datetime import date, timedelta
from decimal import Decimal
import json
import logging
import math
import re
import sqlite3

from a_share_research import report as report_body
from a_share_research import companies, db, disclosure_checks, research_queries, stance, valuation
from a_share_research.core import stock_codes
from a_share_research.core.market_data import ProviderTransportError
from a_share_research.report import RESOLVED, event_context, event_evidence as event_evidence, period_of as period_of
from a_share_research.research_queries import (
    RequestError, VERSION, aware_shanghai as instant, event_reviews, events, open_events as open_events,
)

log = logging.getLogger(__name__)
# Generic 风险提示 titles (trading-volatility or redemption notices) are routine and stay out of scope.
RISK = re.compile(r'立案|行政处罚|监管工作函|监管函|问询函|关注函|退市风险|终止上市|非标准|(?<!无)保留意见|无法表示意见|否定意见|重大诉讼|债务逾期')
# Current governance red lines; a title hit only triggers investigation, never a finding of violation.
GOVERNANCE = re.compile(r'资金占用|占用(?:上市)?公司资金|违规担保')
# Policies, periodic fund-flow tables and no-occupation undertakings are routine filings.
GOVERNANCE_ROUTINE = re.compile(r'制度|办法|规则|汇总表|专项说明|承诺函|不存在|其他关联资金往来')
# Forced loss of a holder's stake: freezes, judicial sales, margin calls and pledge defaults.
DISTRESS = re.compile(r'冻结|司法(?:拍卖|变卖|处置|执行)|强制(?:变卖|执行)|平仓|被动(?:减持|出售)|违约处置|质押[^，、]{0,6}违约')
DISTRESS_ROUTINE = re.compile(r'结果|届满|完毕|终止|已完成|制度|核查意见')
# Releases and completed transfers close an earlier distress event; stripped before matching so a
# new freeze named in the same title (解冻暨新增冻结, 解除冻结及轮候冻结生效) still counts.
RELEASED = re.compile(r'(?:被?冻结[^，。暨及]{0,6}?)?解冻|解除[^，。暨被]{0,8}?冻结(?:[和及、](?:解除)?(?:司法)?再?轮候冻结(?!生效))?'
                      r'|(?:拍卖|变卖)[^、，暨及和]{0,6}?(?:完成过户|过户完成)')
# Sell-down plans pre-disclosed by major holders, directors or executives.
SELLDOWN = re.compile(r'拟减持|减持(?:公司)?(?:股份|股票)?计划')
SELLDOWN_ROUTINE = re.compile(r'结果|届满|期满|完毕|完成|终止|未减持|不减持|未实施|进展|过半|触及|回购|员工持股|战略配售|资管计划')
# Exchange rules require these notices only once provisions reach 10% of audited net profit.
IMPAIRMENT = re.compile(r'计提[^，。；]{0,16}减值|商誉[^，。；]{0,6}减值[^，。；]{0,6}风险')
IMPAIRMENT_ROUTINE = re.compile(r'制度|办法|规则|测试报告|评估报告|核查意见|说明|议案|收回')
# Administered prices, trade remedies, sanctions and realized hedging losses; derivative progress
# notices are due only once losses cross the exchange disclosure threshold.
EXTERNAL = re.compile(r'集中带量采购|(?:药品|耗材|采购联盟)集中采购|集采|(?<![相有])关税|反倾销|反补贴|出口管制|实体清单|制裁|电价'
                      r'|(?:套期保值|衍生品)[^，。；]{0,10}(?:进展|亏损|损失)')
EXTERNAL_ROUTINE = re.compile(r'制度|草案|合规政策|退税|发电量|补助|(?<!反)补贴')
SIGNALS = ((GOVERNANCE, GOVERNANCE_ROUTINE, 3), (DISTRESS, DISTRESS_ROUTINE, 3), (SELLDOWN, SELLDOWN_ROUTINE, 2),
           (IMPAIRMENT, IMPAIRMENT_ROUTINE, 2), (EXTERNAL, EXTERNAL_ROUTINE, 2))
FORECAST = re.compile('业绩预告|业绩快报|业绩修正|业绩预亏|业绩预减|业绩预盈|业绩预增')
PERIODIC = re.compile('年度报告|季度报告|年报|半年报|季报')
EXTREMES = {'测算支持区', '测算透支区'}
def classify(title: str) -> tuple[str, int] | None:
    if RISK.search(title):
        return 'major_risk', 2 if any(word in title for word in ('问询函', '关注函')) and '回复' in title else 3
    open_title = RELEASED.sub('', title)
    severity = max((s for signal, routine, s in SIGNALS if signal.search(open_title) and not routine.search(title)),
                   default=None)
    if severity == 3:
        return 'major_risk', 3
    # A forecast or report that also names an impairment keeps its disclosure check against frozen forecasts.
    if FORECAST.search(title):
        return 'forecast', 2
    # Corrections have their own announcement identity and must remain discoverable.
    if PERIODIC.search(title) and not any(word in title for word in ('摘要', '英文', 'English', '取消', '说明会')):
        return 'periodic', 2
    return ('major_risk', severity) if severity else None


def after_card(event: dict, completed_at: str) -> bool:
    """Announcements carry only a date: one disclosed before the card's completion day was available to it."""
    return instant(event['announced']).date() >= instant(completed_at).date()


def review_order(events: list[dict], scan_id: int, priority: set[str] | None = None) -> list[str]:
    """Priority companies first; within each group retain backlog/severity/date order."""
    grouped = {}
    for event in events:
        grouped.setdefault(event['code'], []).append(event)

    def order(code):
        items = grouped[code]
        old = [e for e in items if e['scan_id'] != scan_id]
        return (0, min(e['detected_at'] for e in old), -max(e['severity'] for e in items), code) if old else (
            1, -max(e['severity'] for e in items), min(e['announced'] for e in items), code)
    return sorted(grouped, key=lambda code: (code not in (priority or set()), order(code)))


def notification_reasons(before: dict | None, after: dict | None, events: list[dict],
                         completions: list[dict], *, checks: list[dict] | None = None, new_checks: list[dict] | None = None,
                         last_extreme_zone: str | None = None) -> list[dict]:
    reasons = []
    effective = disclosure_checks.latest(checks or [])
    new_ids = {c['id'] for c in (new_checks or [])}
    for kind, outcome, reason in (('forecast', 'deviated', 'checkpoint_deviated'),
                                  ('add_trigger', 'missed', 'add_trigger_missed')):
        matching = [c for c in effective if c['kind'] == kind and c['outcome'] == outcome]
        if any(c['id'] in new_ids for c in matching):
            reasons.append({'kind': 'disclosure_check', 'reason': reason,
                            'detail': '；'.join(c['detail'] for c in matching), 'checks': matching})
    for event in events:
        # Lower-severity risks reach the owner through their review outcome, not on their own.
        if event['kind'] == 'major_risk' and event['severity'] == 3:
            reasons.append({'kind': 'major_risk', 'reason': 'major_risk', 'event_id': event['id'],
                            'detail': event['title'], 'bypass_cooldown': True})
    if after and after['status'] == '待复核' and (before or {}).get('status', '有效') == '有效':
        reasons.append({'kind': 'card_status', 'reason': 'pending_review', 'detail': '论点卡由有效变为待复核'})
    for completion in completions:
        if completion['status'] == 'failed':
            reasons.append({'kind': 'review', 'reason': 'review_failed', 'run_id': completion['id'],
                            'detail': completion['error'], 'bypass_cooldown': True})
        elif completion['changed']:
            reasons.append({'kind': 'review', 'reason': 'judgment_changed', 'run_id': completion['id'],
                            'detail': '接续研究的参考区间或结论变化', 'change': completion['change']})
    old = ((before or {}).get('current') or {}).get('current_zone')
    new = ((after or {}).get('current') or {}).get('current_zone')
    # Same report: require the price move to cross the already-known boundary too.
    # Reuse the previous scan's valuation date, never a future date or a new report.
    previous_value = ((before or {}).get('current') or {}).get('valuation') or {}
    current_value = ((after or {}).get('current') or {}).get('valuation') or {}
    if (before and after and before.get('report_id') is not None
            and before['report_id'] == after.get('report_id')
            and previous_value.get('as_of') and current_value.get('as_of')
            and previous_value['as_of'] <= current_value['as_of']
            and current_value.get('close') is not None
            and all(previous_value.get(k) is not None for k in ('support_below', 'stretched_above'))):
        price_only = valuation.price_zone(current_value['close'], previous_value['support_below'],
                                     previous_value['stretched_above'])
        if price_only == old:
            new = old  # Suppress only the time-driven notice; keep the displayed rolling zone.
    last_extreme_zone = last_extreme_zone or (old if old in EXTREMES else None)
    if old is not None and new is not None and old != new and (old in EXTREMES or new in EXTREMES):
        reasons.append({'kind': 'current_zone', 'reason': 'current_zone_changed',
                        'detail': f'{old} → {new}', 'from_zone': old, 'to_zone': new,
                        'bypass_cooldown': new in EXTREMES and last_extreme_zone in EXTREMES
                                           and new != last_extreme_zone})
    return reasons


def allow_notification(item: dict, history: list[dict], at: str, trade_days: list[str]) -> bool:
    if item.get('bypass_cooldown'):
        return True
    previous = next((old for old in reversed(history)
                     if (old['code'], old['reason']) == (item['code'], item['reason'])), None)
    if previous is None:
        return True
    start, end = instant(previous['notified_at']).date(), instant(at).date()
    return sum(start < date.fromisoformat(day) <= end for day in trade_days) >= 5


def _add_origin(items, code, origin):
    code = stock_codes.normalize_key(code)
    item = items.setdefault(code, {'code': code, 'origin': origin, 'origins': []})
    if origin not in item['origins']:
        item['origins'].append(origin)


def subscription_scope(conn):
    items = {}
    for row in conn.execute(
        'SELECT company_key, origin, added_at, last_close, last_close_date '
        'FROM subscriptions ORDER BY company_key, rowid'
    ):
        code = row['company_key']
        item = items.get(code)
        if item is None:
            items[code] = {
                'code': code, 'origin': row['origin'], 'added_at': row['added_at'],
                'last_close': row['last_close'], 'last_close_date': row['last_close_date'],
                'origins': [row['origin']],
            }
            continue
        if row['origin'] not in item['origins']:
            item['origins'].append(row['origin'])
        if row['added_at'] < item['added_at']:
            item['added_at'] = row['added_at']
        if row['last_close'] is not None and (
            item['last_close'] is None or (row['last_close_date'] or '') >= (item['last_close_date'] or '')
        ):
            item['last_close'], item['last_close_date'] = row['last_close'], row['last_close_date']
    return items


def subscriptions(conn) -> list[dict]:
    return list(subscription_scope(conn).values())


def _holding_codes(conn, account_sources):
    if not account_sources:
        return ()
    from a_share_research.policy import account_view
    from a_share_research.policy.v0.domain import BENCHMARK

    # The benchmark sleeve is a fund: no company announcements or stock valuation to scan.
    return [code for code in account_view.current_holding_codes(conn, allow_unconfigured=True) if code != BENCHMARK]


def blind_card_codes(conn):
    return [row[0] for row in conn.execute(
        f"SELECT DISTINCT r.company_key FROM reports r JOIN runs u ON u.id = r.run_id "
        f"WHERE {research_queries.BLIND_FORMAL_REPORT} ORDER BY r.company_key")]


def _scan_companies(conn, items, holdings):
    for code in blind_card_codes(conn):
        _add_origin(items, code, 'card')
    for code in holdings:
        _add_origin(items, code, 'holding')
    return list(items.values())


def scan_scope(conn, *, account_sources: bool = True) -> list[dict]:
    """Keep every source for a code, while preserving the primary origin for older clients."""
    with db.transaction(conn, immediate=False):
        items = _scan_companies(conn, subscription_scope(conn), _holding_codes(conn, account_sources))
        missing = [item for item in items if 'last_close' not in item]
        if missing:
            closes = _closing_prices(conn, codes=[item['code'] for item in missing])
            for item in missing:
                item.update(closes.get(item['code'], {'last_close': None, 'last_close_date': None}))
        return items


def replace_subscriptions(conn, codes: list[str], *, catalog: dict | None = None, authorize=None) -> list[dict]:
    if not isinstance(codes, list) or any(not isinstance(c, str) or not stock_codes.KEY_RE.fullmatch(c) for c in codes):
        raise RequestError('订阅代码必须为六位 A 股代码')
    if catalog is None:
        try:
            catalog = companies.stock_list() if codes else {}
        except ProviderTransportError as exc:
            raise RequestError('暂时无法连接巨潮公司目录', 503) from exc
    unknown = sorted(set(codes) - catalog.keys())
    if unknown:
        raise RequestError('未知 A 股代码：' + '、'.join(unknown))
    wanted = set(codes)
    with db.transaction(conn):
        if authorize is not None:
            authorize(conn)
        for row in conn.execute("SELECT DISTINCT company_key FROM subscriptions WHERE origin='external'").fetchall():
            if row['company_key'] not in wanted:
                conn.execute('DELETE FROM subscriptions WHERE company_key=?', (row['company_key'],))
        present = {r['company_key'] for r in conn.execute('SELECT company_key FROM subscriptions')}
        for code in sorted(wanted - present):
            conn.execute('INSERT INTO subscriptions(code, added_at) VALUES (?,?)', (code, db.now()))
    return subscriptions(conn)


def subscription_view(items: list[dict]) -> dict:
    return {'version': VERSION, 'subscriptions': items, 'status': 'ready', 'as_of': db.now(),
            'path': '/subscriptions', 'gaps': [{'code': s['code'], 'reason': '尚无收盘价记录'}
                                              for s in items if s['last_close'] is None]}


def _submit(conn) -> int:
    row = conn.execute("SELECT id FROM scans WHERE status IN ('queued','running')").fetchone()
    if row:
        return row['id']
    return conn.execute("INSERT INTO scans(status,requested_at) VALUES ('queued',?)", (db.now(),)).lastrowid


def submit(conn) -> int:
    with db.transaction(conn):
        return _submit(conn)


def submit_request(conn, requester: str, request_id: str) -> int:
    """Recover a scan by authenticated caller and durable key, including terminal scans.

    Identity comes from the API authenticator, never a client body. Invalid keys
    fail before writing; scan creation and the mapping commit together.
    """
    if (not isinstance(requester, str) or re.fullmatch(r'(?:key|agent):[0-9a-f]{64}|grant:[1-9][0-9]*', requester) is None
            or not isinstance(request_id, str) or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}', request_id) is None):
        raise RequestError('扫描请求身份或编号格式无效', 400)
    with db.transaction(conn):
        row = conn.execute('SELECT scan_id FROM scan_requests WHERE requester=? AND request_id=?',
                           (requester, request_id)).fetchone()
        if row:
            return row['scan_id']
        scan_id = _submit(conn)
        conn.execute('INSERT INTO scan_requests(requester,request_id,scan_id,created_at) VALUES (?,?,?,?)',
                     (requester, request_id, scan_id, db.now()))
        return scan_id


def recover(conn) -> None:
    # Persisted discoveries remain deferred, so the next scan can resume without duplicating runs.
    conn.execute("UPDATE scans SET status='failed',finished_at=?,error='扫描因服务重启中断；已发现事件保留' "
                 "WHERE status='running'", (db.now(),))


def latency(event: dict, at: str) -> dict:
    announced, detected = instant(event['announced']), instant(event['detected_at'])
    finished = event.get('judgment_completed_at')
    return {'announced': event['announced'], 'detected_at': event['detected_at'],
            'judgment_completed_at': finished,
            'disclosure_to_detection_seconds': (detected - announced).total_seconds(),
            'detection_to_judgment_seconds': (instant(finished) - detected).total_seconds() if finished else None,
            'backlog_days': max(0, (instant(at).date() - detected.date()).days) if event['action'] == 'deferred' else 0,
            'announcement_precision': 'date'}


def card_checks(conn: sqlite3.Connection, report_id: int) -> list[dict]:
    """Public effective disclosure checks; storage identities stay internal."""
    fields = ('ref', 'kind', 'metric', 'period', 'source', 'announced',
              'observed', 'outcome', 'direction', 'reason')
    return [{key: check[key] for key in fields}
            for check in disclosure_checks.latest(stored_checks(conn, report_id))]


def company_card(conn: sqlite3.Connection, code: str, *, scan_id: int | None = None, history=None, reviews=None) -> dict:
    """A2 read-only projection of the latest reviewed, non-feedback blind company research."""
    if not stock_codes.KEY_RE.fullmatch(code):
        raise RequestError("公司代码必须为六位数字")
    keys = ",".join(f"'{key}'" for key in report_body.CARD_FIELDS)
    row = conn.execute(
        "SELECT r.id, r.name, r.created_at, COALESCE(u.finished_at,r.created_at) AS completed_at, r.period, "
        f"(SELECT json_group_object(key, r.body -> fullkey) FROM json_each(r.body) WHERE key IN ({keys})) AS body "
        "FROM reports r JOIN runs u ON u.id = r.run_id "
        f"WHERE r.id=({research_queries.LATEST_FORMAL_REPORT_ID})", (code,),
    ).fetchone()
    if row is None:
        raise RequestError("暂无通过复核的非纠错研究报告", 404)
    body = json.loads(row["body"])
    calc = body.get("valuation_calc")
    summary = None
    if isinstance(calc, dict):
        summary = {k: calc[k] for k in ("rule", "zone", "zones", "implied", "consensus", "as_of", "close", "not_priced", "error")
                   if k in calc}
        if "scenarios" in calc:
            summary["scenarios"] = {name: {"annual_return": scenario["annual_return"]}
                                    for name, scenario in calc["scenarios"].items()}
        if isinstance(calc.get("v2"), dict):
            summary["v2"] = {k: calc["v2"][k] for k in ("rule", "probabilities", "annual_return", "zone", "support_below")}
        summary["boundary"] = stance.on_boundary(calc)
        summary["flip_distance"] = stance.flip_distance(calc)
    history = history or ScanHistory(conn, scan_id)
    if reviews is None:
        reviews = event_reviews(conn, code)
    pending = [e for e in reviews if e['review']['state'] not in RESOLVED]
    failure = history.announcements.get(code)
    if failure:
        pending.append(failure)
    current = history.close(code)
    current['valuation'] = (valuation.at(calc, current['last_close'], current['last_close_date'])
                            if current['last_close'] is not None else None)
    if current['valuation'] is not None:
        current['valuation']['boundary'] = stance.on_boundary(current['valuation'])
        rolled = current['valuation']
        # at() omits frozen inputs; restore them using its unchanged-share-count price basis.
        rolled['flip_distance'] = stance.flip_distance({
            **calc, **rolled, 'market_cap': calc['market_cap'] * rolled['close'] / calc['close'],
        }) if rolled.get('v2') is not None else None
    current['current_zone'] = current['valuation']['zone'] if current['valuation'] is not None else None
    if pending:
        current['note'] = '公告扫描未完成，区间暂停解读' if failure else '待复核，区间暂停解读'
    return {"version": VERSION, "code": code, "name": row['name'], "report_id": row["id"], "period": row["period"],
            "created_at": row['created_at'], "completed_at": row['completed_at'], "pending_events": pending, "current": current,
            "status": "待复核" if pending else "有效",
            "checks": card_checks(conn, row["id"]),
            "check_failure": history.checks.get((code, row["id"])),
            **{key: body.get(key) for key in report_body.CARD_FIELDS},
            # Four card fields are reshaped rather than copied from the stored body.
            "risks": [item["text"] for item in body.get("risks", [])[:3]],
            "checkpoints": [{k: item[k] for k in ("text", "forecast") if k in item}
                            for item in body.get("checkpoints", [])],
            "valuation_calc": summary,
            "open_questions": body.get("open_questions", [])}


def card_or_none(conn, code: str, *, scan_id: int | None = None, history=None, reviews=None) -> dict | None:
    try:
        return company_card(conn, code, scan_id=scan_id, history=history, reviews=reviews)
    except RequestError as exc:
        if exc.status != 404:
            raise
        return None


def _closing_prices(conn, closes=None, *, codes=None):
    """Scan closes (supplied by ScanHistory, or looked up for codes), replaced by a subscription close
    of the same or a later date."""
    if closes is None:
        closes = {}
        # Only the newest scan recording each code, instead of decoding every scan.
        for code in codes:
            path = f'$.closes.{code}'
            row = conn.execute('SELECT summary -> ? FROM scans WHERE summary -> ? IS NOT NULL'
                               ' ORDER BY id DESC LIMIT 1', (path, path)).fetchone()
            if row:
                closes[code] = json.loads(row[0])
    query = 'SELECT company_key, last_close, last_close_date FROM subscriptions WHERE last_close IS NOT NULL'
    params = ()
    if codes is not None:
        query += ' AND company_key IN (SELECT value FROM json_each(?))'
        params = (json.dumps(codes),)
    for row in conn.execute(query + ' ORDER BY rowid', params):
        previous = closes.get(row['company_key'])
        if not previous or row['last_close_date'] >= previous['last_close_date']:
            closes[row['company_key']] = {k: row[k] for k in ('last_close', 'last_close_date')}
    return closes


class ScanHistory:
    """Current observations indexed from one snapshot, including legacy report-bound check failures."""

    def __init__(self, conn, scan_id=None, *, fields=('closes', 'failures', 'check_failures', 'coverage_gaps',
                                                      'scope', 'announcements_succeeded', 'checks_succeeded',
                                                      'price_deferred')):
        self.rows = []
        self.announcements = {}
        self.checks = {}
        closes = {}
        paths = ','.join(f"'$.{key}'" for key in fields)
        legacy_sql = (
            "CASE WHEN json_array_length(summary, '$.check_failures') > 0 THEN "
            "(SELECT json_group_object(f.value ->> '$.code', coalesce("
            "json_extract(summary, '$.before.' || (f.value ->> '$.code') || '.report_id'), "
            "json_extract(summary, '$.cards.' || (f.value ->> '$.code') || '.report_id'))) "
            "FROM json_each(summary,'$.check_failures') f WHERE (f.value ->> '$.report_id') IS NULL) "
            "ELSE '{}' END"
            if 'check_failures' in fields else "'{}'"
        )
        # Only old check failures need the report identity in the before/cards snapshots.
        for row in conn.execute(f"""
            SELECT id,status,requested_at,started_at,finished_at,error,json_extract(summary,{paths}) AS observations,
                   {legacy_sql} AS legacy_ids
            FROM scans ORDER BY id
        """):
            values = json.loads(row['observations']) if row['observations'] else []
            summary = {k: v for k, v in zip(fields, values) if v is not None}
            self.rows.append({k: row[k] for k in ('id', 'status', 'requested_at', 'started_at', 'finished_at', 'error')}
                             | {'summary': summary})
            closes.update(summary.get('closes', {}))
            if row['status'] not in ('done', 'failed') and row['id'] != scan_id:
                continue
            for code in summary.get('announcements_succeeded', []):
                self.announcements.pop(code, None)
            if row['status'] == 'done':
                for item in summary.get('scope', []):
                    self.announcements.pop(item['code'], None)
            for failure in reversed(summary.get('failures', [])):
                if failure['stage'] == 'announcements':
                    self.announcements[failure['code']] = {'kind': 'scan_failure', 'scan_id': row['id'], **failure}
            for item in summary.get('checks_succeeded', []):
                self.checks.pop((item['code'], item['report_id']), None)
            if check_failures := summary.get('check_failures'):
                legacy_ids = json.loads(row['legacy_ids'])
                for failure in reversed(check_failures):
                    code = failure['code']
                    report = failure.get('report_id') or legacy_ids.get(code)
                    self.checks[code, report] = {'kind': 'check_failure', **failure, 'report_id': report, 'scan_id': row['id']}
        self.closes = _closing_prices(conn, closes) if 'closes' in fields else {}

    def close(self, code):
        return dict(self.closes.get(code, {'last_close': None, 'last_close_date': None}))


def last_extreme_zones(history: list[dict]) -> dict[str, str]:
    zones = {}
    for scan in history:
        summary = scan['summary']
        # Older v7 summaries can seed the memory from their notices and card snapshots.
        for notice in summary.get('notify', []):
            zone = notice.get('to_zone') if notice.get('to_zone') in EXTREMES else notice.get('from_zone')
            if zone in EXTREMES:
                zones[notice['code']] = zone
        for code, card in summary.get('cards', {}).items():
            zone = ((card or {}).get('current') or {}).get('current_zone')
            if zone in EXTREMES:
                zones[code] = zone
        zones.update(summary.get('last_extreme_zones', {}))
    return zones


def _done_scans(conn, scan_id: int) -> list[dict]:
    return [dict(r) | {'summary': json.loads(r['summary'] or '{}')} for r in conn.execute(
        "SELECT * FROM scans WHERE id<? AND status='done' ORDER BY id", (scan_id,))]


def last_success(history: list[dict], code: str) -> dict | None:
    return next((s for s in reversed(history) if code in s['summary'].get('closes', {})
                 and not any(f['code'] == code for f in s['summary'].get('failures', []))), None)


def coverage(history: list[dict], code: str, at: str) -> dict:
    """Last successful scan and the interval the 30-day lookback can no longer reach; no backfill."""
    successful = last_success(history, code)
    gap = None
    if successful:
        since, reach = instant(successful['started_at']).date(), instant(at).date() - timedelta(days=30)
        if since < reach:
            gap = {'last_success': successful['started_at'], 'uncovered_from': since.isoformat(),
                   'uncovered_to': reach.isoformat()}
    return {'code': code, 'last_success': successful['started_at'] if successful else None, 'gap': gap}


class MarketSources:
    """All network access is confined to the worker's collection boundary."""

    def announcements(self, code, days):
        from a_share_research import sources
        return sources._query_announcements(code, days, '', '', 100)

    def valuation(self, code):
        from a_share_research import sources
        return sources.valuation(code)

    def trade_days(self, start, end):
        from a_share_research import market
        return market.trade_days(market.client(), start.replace('-', ''), end.replace('-', ''))

    def disclosures(self, code: str, periods: list[str]) -> dict:
        from a_share_research import market, material, sources
        pro = market.client()
        ts_code = stock_codes.to_tushare_stock_code(code)
        result = {name: [row for period in periods for row in market.query(
            pro, name, ts_code=ts_code, period=period.replace('-', '')
        ).to_dict(orient='records')] for name in ('forecast', 'express')}
        # Fetch statements for all observed periods. Each express needs its own consolidated basis.
        result['income'] = market.query(pro, 'income', ts_code=ts_code,
                                        report_type='1').to_dict(orient='records')
        fin = sources.financials(code)
        table = material.financial_table(fin, {})
        result['periodic'] = []
        for statement, frame in fin.items():
            rows = material._latest_rows(frame, consolidated=statement in ('income', 'cashflow', 'balance'))
            metric_ids = {f'T.{m[0]}' for m in material.METRICS if m[3] == statement}
            for period, row in rows.iterrows():
                if period in periods:
                    # Provider-normalized nulls must not become NaN date strings.
                    clean = row.astype(object).where(row.notna(), None).to_dict()
                    result['periodic'].append({'statement': statement, 'row': clean | {'end_date': period},
                                              'table': [r for r in table if r['id'] in metric_ids]})
        return result

    def report_rc_window(self, as_of):
        from a_share_research import sources
        return sources.report_rc_window(as_of, include_rows=False)


def normalize_announcements(rows: list[dict], code: str) -> list[dict]:
    from a_share_research import sources
    result = []
    for raw in rows:
        classification = classify(re.sub(r'<[^>]+>', '', raw.get('announcementTitle', '')))
        doc = sources.announcement_document(raw, code)
        if doc is None:
            if raw.get('secCode') != code:
                raise companies.SourceError('公告目录混入其他公司')
            if classification:
                raise companies.SourceError('相关公告缺少可核查的官方 PDF 地址')
            continue
        if classification:
            result.append({'code': code, 'doc_key': str(raw.get('announcementId') or doc.url),
                           'title': doc.title, 'announced': doc.announced, 'url': doc.url,
                           'kind': classification[0], 'severity': classification[1]})
    return result


def normalize_close(row: dict, code: str, at: str) -> dict:
    # External TuShare identifier: a nonstandard form must surface as the source error below.
    if str(row.get('ts_code', code))[:6] != code:
        raise companies.SourceError('估值行情返回其他公司')
    close = float(row['close'])
    day = date.fromisoformat(str(row['trade_date']))
    if not math.isfinite(close) or close <= 0 or day > instant(at).date():
        raise companies.SourceError('收盘价或行情日期无效')
    return {'last_close': close, 'last_close_date': day.isoformat()}


def completed_reviews(conn, since: str | None, at: str) -> list[dict]:
    rows = conn.execute("SELECT DISTINCT u.id,u.code,u.status,u.error,u.finished_at FROM runs u JOIN scan_events e ON e.run_id=u.id "
                        "WHERE u.status IN ('done','failed') AND u.finished_at IS NOT NULL ORDER BY u.id")
    result = []
    for row in rows:
        if instant(row['finished_at']) > instant(at) or (since and instant(row['finished_at']) <= instant(since)):
            continue
        item = dict(row) | {'changed': False}
        if row['status'] == 'done':
            current = conn.execute('SELECT id,body FROM reports WHERE run_id=? AND passed=1', (row['id'],)).fetchone()
            if current is None:
                continue
            previous = conn.execute(
                "SELECT r.body FROM reports r JOIN runs u ON u.id=r.run_id WHERE r.company_key=? "
                f"AND r.id<? AND {research_queries.BLIND_FORMAL_REPORT} ORDER BY r.id DESC LIMIT 1",
                (stock_codes.normalize_key(row['code']), current['id'])).fetchone()
            if previous:
                def judgment(body):
                    body = report_body.load(body)
                    return {'zone': (body.get('valuation_calc') or {}).get('zone'), 'verdict': body.get('verdict')}
                item['change'] = {'before': judgment(previous['body']), 'after': judgment(current['body'])}
                item['changed'] = item['change']['before'] != item['change']['after']
        result.append(item)
    return result


def stored_checks(conn, report_id: int) -> list[dict]:
    """Read append-only evidence in the pure judge's field vocabulary."""
    rows = conn.execute('SELECT * FROM disclosure_checks WHERE report_id=? ORDER BY id', (report_id,))
    return [dict(r) | {'ref': r['item_ref'], 'identity': r['source_identity'],
                      'observed': json.loads(r['observed']),
                      'evidence': json.loads(r['evidence']) if r['evidence'] else None} for r in rows]


def check_detail(check: dict, item: dict, body: dict) -> str:
    row = next((r for r in body.get('table', []) if r['id'] == item['metric']), {})
    label = row.get('label', item['metric'])
    unit = row.get('unit', '')
    observed = check['observed']
    expected = f"[{item['low']}, {item['high']}]" if item['kind'] == 'forecast' else f"{item['op']} {item['value']}"
    direction = {'above': '高于预测区间', 'below': '低于预测区间'}.get(check['direction'], '未达到条件')
    return (f"{label} {item['period']}：披露 [{observed['low']}, {observed['high']}] {unit}，"
            f"原条件 {expected} {unit}，{direction}；{check['source']} {check['announced']}")


def _check_disclosures(conn, source, code: str, card: dict | None, scan_id: int, at: str) -> list[dict] | None:
    if card is None:
        return None
    pending = [e for e in card['pending_events']
               if e['kind'] in ('forecast', 'periodic') and after_card(e, card['completed_at'])]
    if not pending:
        return None
    body = report_body.load(conn.execute('SELECT body FROM reports WHERE id=?', (card['report_id'],)).fetchone()['body'])
    items = disclosure_checks.items(body)
    if not items:
        return None
    raw = source.disclosures(code, sorted({i['period'] for i in items}))
    observations = disclosure_checks.normalize_forecast(raw['forecast'], code)
    express_by_period = defaultdict(list)
    for row in raw['express']:
        express_by_period[date.fromisoformat(str(row['end_date'])).isoformat()].append(row)
    for period, rows in express_by_period.items():
        matches = disclosure_checks.revenue_basis_matches(raw['income'], code=code, period=period)
        observations.extend(disclosure_checks.normalize_express(rows, code, revenue_basis_matches=matches))
    observations.extend(disclosure_checks.normalize_periodic(raw['periodic'], code))
    event = max(pending, key=lambda e: (e['announced'], e['id']))
    inserted = []
    with db.transaction(conn):
        for observation in observations:
            if not after_card(observation, card['completed_at']):
                continue
            for item in items:
                check = disclosure_checks.judge(item, observation)
                if check is None:
                    continue
                evidence = {'value': observation['values'][item['metric']]}
                if 'variants' in observation:
                    evidence['variants'] = observation['variants']
                evidence = json.loads(json.dumps(evidence, default=str))
                history = [c for c in stored_checks(conn, card['report_id'])
                           if c['ref'] == check['ref'] and c['identity'] == check['identity']]
                if history:
                    previous = history[-1]
                    if previous['evidence'] == evidence or (previous['evidence'] is None
                            and all(previous[k] == check[k] for k in ('observed', 'outcome', 'direction', 'reason'))):
                        continue
                    if any(c['reason'] == disclosure_checks.IDENTITY_CONFLICT_REASON or any(
                            c['observed'][k] is not None and check['observed'][k] is not None
                            and Decimal(c['observed'][k]) != Decimal(check['observed'][k])
                            for k in ('low', 'high')) for c in history):
                        check.update(outcome='undetermined', direction=None, observed={'low': None, 'high': None},
                                     reason=disclosure_checks.IDENTITY_CONFLICT_REASON)
                version = history[-1]['version'] + 1 if history else 1
                row = conn.execute(
                    'INSERT INTO disclosure_checks(code,report_id,scan_id,scan_event_id,item_ref,kind,metric,period,'
                    'source,source_identity,announced,outcome,direction,reason,checked_at,observed,version,evidence) '
                    'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING id',
                    (code, card['report_id'], scan_id, event['id'], *[check[k] for k in
                     ('ref', 'kind', 'metric', 'period', 'source', 'identity', 'announced', 'outcome', 'direction', 'reason')],
                     at, json.dumps(check['observed']), version, json.dumps(evidence, ensure_ascii=False))).fetchone()
                inserted.append(check | {'id': row['id'], 'version': version, 'report_id': card['report_id']})
    return inserted


def _dispatch(conn, scan_id: int, at: str, scope: set[str], *, price_deferred=frozenset(),
              history: list[dict] | None = None) -> list[int]:
    scope = {stock_codes.normalize_key(code) for code in scope}
    with db.transaction(conn):
        pending = defaultdict(list)
        for event in events(conn):
            if event['action'] == 'deferred' and event['code'] in scope:
                pending[event['code']].append(event)
        eligible = []
        priority = set()
        for code, items in pending.items():
            report = conn.execute(research_queries.LATEST_FORMAL_REPORT_ID, (code,)).fetchone()
            if report is None:
                conn.executemany("UPDATE scan_events SET action='no_card' WHERE id=?", [(e['id'],) for e in items])
                continue
            unresolved = []
            for event in event_reviews(conn, code, company_events=items):
                if event['review']['state'] in RESOLVED:
                    conn.execute("UPDATE scan_events SET action='covered' WHERE id=?", (event['id'],))
                else:
                    unresolved.append(event)
            if not unresolved or code in price_deferred or conn.execute(
                # A holdings-aware run cannot cover public events for the blind card, so it does not defer them.
                "SELECT 1 FROM runs WHERE company_key=? AND kind='research' AND batch_id IS NULL "
                f"AND status IN ('queued','running') AND NOT ({research_queries.holdings_aware('runs')})", (code,)
            ).fetchone():
                continue
            eligible.extend(unresolved)
            if any(c['outcome'] in ('deviated', 'missed') for c in disclosure_checks.latest(stored_checks(conn, report[0]))):
                priority.add(code)
        # Runs, rather than events, count toward the Shanghai calendar-day budget.
        used = sum(instant(r['created_at']).date() == instant(at).date() for r in conn.execute(
            'SELECT DISTINCT u.id,u.created_at FROM runs u JOIN scan_events e ON e.run_id=u.id'))
        ordered = review_order(eligible, scan_id, priority)
        selected = ordered[:max(0, 5 - used)]
        risks = [e for e in eligible if e['scan_id'] == scan_id and e['kind'] == 'major_risk' and e['severity'] == 3]
        if selected and risks:
            # Use the scan's as-of day for freshness, even if dispatch crosses midnight.
            started = conn.execute('SELECT started_at FROM scans WHERE id=?', (scan_id,)).fetchone()['started_at']
            day = instant(started or at).date()
            history = _done_scans(conn, scan_id) if history is None else history
            fresh = set()
            for event in risks:
                successful = last_success(history, event['code'])
                since = instant(successful['started_at']).date() if successful else day
                first_day = min(day, since + timedelta(days=1))
                if first_day <= instant(event['announced']).date() <= day:
                    fresh.add(event['code'])
            if fresh and fresh.isdisjoint(selected):
                selected[-1] = next(code for code in ordered if code in fresh)
        queued = []
        for code in selected:
            frozen = [event_context(e) for e in eligible if e['code'] == code]
            run_id = research_queries.enqueue_blind_run(conn, f'scan-{scan_id}-{code}', code=code, events=frozen)
            # Explicit at makes offline replay and midnight boundary behavior deterministic.
            conn.execute('UPDATE runs SET created_at=? WHERE id=?', (at, run_id))
            conn.executemany("UPDATE scan_events SET action='queued_review',run_id=? WHERE id=? AND action='deferred'",
                             [(run_id, e['id']) for e in frozen])
            queued.append(run_id)
        return queued


def execute(conn, scan_id: int, *, source=None, at: str | None = None) -> None:
    from a_share_research.policy.registry import PolicyError

    fixed_at = at
    at = at or db.now()
    source = source or MarketSources()
    claimed = conn.execute("UPDATE scans SET status='running',started_at=? WHERE id=? AND status='queued' RETURNING id",
                           (at, scan_id)).fetchone()
    if not claimed:
        return
    summary = {'checks': {}, 'checks_succeeded': [], 'check_failures': [], 'coverage_gaps': [], 'failures': [], 'closes': {}, 'cards': {}, 'notify': [], 'queued_runs': [], 'names': {},
               'announcements_succeeded': []}
    try:
        prefetch = source.report_rc_window((instant(at).date() - timedelta(days=1)).isoformat())
        summary['consensus_prefetch'] = {
            'covered': prefetch['covered_days'], 'missing': prefetch['missing_days'],
            'trading_days': prefetch['trading_days'], 'truncated_days': prefetch['truncated_days'],
            'empty_days': prefetch.get('empty_days', []), 'retry_at': prefetch.get('retry_at')}
        if prefetch.get('reason'):
            summary['consensus_prefetch']['reason'] = prefetch['reason']
            log.info('scan %s consensus prefetch: %s', scan_id, prefetch['reason'])
    except Exception as exc:
        log.exception('scan %s consensus prefetch failed', scan_id)
        summary['consensus_prefetch'] = {'covered': 0, 'missing': [], 'reason': str(exc)}
    try:
        try:
            scope = scan_scope(conn)
        except PolicyError as exc:
            # A failed account verification leaves the public disclosure scan usable.
            log.warning('scan %s could not verify the holding scope: %s', scan_id, exc)
            summary['failures'].append({'code': None, 'stage': 'holding_scope',
                                        'reason': '本次扫描未能核实账户持仓范围'})
            scope = scan_scope(conn, account_sources=False)
        history = _done_scans(conn, scan_id)
        # A code joining an existing scan history looks back 30 days on its first pass; those
        # old filings are recorded and reviewed, but do not each push a pending-review notice.
        entering = {s['code'] for s in scope if history and last_success(history, s['code']) is None}
        previous = history[-1] if history else None
        notices = [n for row in conn.execute(
            "SELECT summary FROM scans WHERE id<? AND status IN ('done','failed') ORDER BY id", (scan_id,))
            for n in json.loads(row['summary'] or '{}').get('notify', [])]
        summary['last_extreme_zones'] = last_extreme_zones(history)
        summary['scope'] = scope
        with db.transaction(conn, immediate=False):
            observations = ScanHistory(conn)
            summary['before'] = {s['code']: card_or_none(conn, s['code'], history=observations) for s in scope}
        for subscription in scope:
            code = subscription['code']
            successful = last_success(history, code)
            days = min(30, max(3, (instant(at).date() - instant(successful['started_at']).date()).days + 2)) if successful else 30
            if gap := coverage(history, code, at)['gap']:
                summary['coverage_gaps'].append({'code': code, **gap})
            try:
                rows, listing = source.announcements(code, days)
                if listing.get('truncated'):
                    raise companies.SourceError('公告目录分页截断，不能确认扫描完整')
                found = normalize_announcements(rows, code)
                if rows:
                    summary['names'][code] = rows[0].get('secName')
                with db.transaction(conn):
                    for event in found:
                        conn.execute('INSERT INTO scan_events(scan_id,code,doc_key,title,announced,url,kind,severity,detected_at,action) '
                                     "VALUES (?,?,?,?,?,?,?,?,?,'deferred') ON CONFLICT(code,doc_key) DO NOTHING",
                                     (scan_id, *[event[k] for k in ('code','doc_key','title','announced','url','kind','severity')],
                                      fixed_at or db.now()))
                summary['announcements_succeeded'].append(code)
            except Exception as exc:
                log.exception('scan %s announcements %s failed', scan_id, code)
                summary['failures'].append({'code': code, 'stage': 'announcements', 'reason': str(exc)})
            try:
                close = normalize_close(source.valuation(code), code, at)
                summary['closes'][code] = close
                conn.execute('UPDATE subscriptions SET last_close=?,last_close_date=? WHERE company_key=?',
                             (close['last_close'], close['last_close_date'], stock_codes.normalize_key(code)))
            except Exception as exc:
                log.exception('scan %s valuation %s failed', scan_id, code)
                summary['failures'].append({'code': code, 'stage': 'valuation', 'reason': str(exc)})
        # Project every card with the close collected in this scan.
        conn.execute('UPDATE scans SET summary=? WHERE id=?', (json.dumps(summary, ensure_ascii=False), scan_id))
        # Scan rows stay unchanged until the next summary write, so one snapshot serves the loop.
        observations = ScanHistory(conn, scan_id)
        price_deferred = set()
        scan_day = instant(at).date()
        for subscription in scope:
            code = subscription['code']
            check_card = None
            try:
                check_card = card_or_none(conn, code, scan_id=scan_id, history=observations)
                checked = _check_disclosures(conn, source, code, check_card, scan_id, fixed_at or db.now())
                summary['checks'][code] = checked or []
                if checked is not None:
                    summary['checks_succeeded'].append({'code': code, 'report_id': check_card['report_id']})
            except Exception as exc:
                log.exception('scan %s disclosure checks %s failed', scan_id, code)
                summary['check_failures'].append({'code': code, 'report_id': check_card['report_id'] if check_card else None,
                                                'stage': 'disclosure_checks', 'reason': str(exc)})
            if subscription['origins'] == ['card']:
                close = summary['closes'].get(code, {}).get('last_close')
                threshold = stance.card_threshold(check_card, scan_day) if check_card else None
                if not stance.within_distance(close, threshold, stance.REFRESH_DISTANCE):
                    price_deferred.add(code)
        summary['price_deferred'] = sorted(price_deferred)
        conn.execute('UPDATE scans SET summary=? WHERE id=?', (json.dumps(summary, ensure_ascii=False), scan_id))
        notified_checks = {c['id'] for n in notices for c in n.get('checks', [])}
        notified_risks = {n['event_id'] for n in notices if n.get('reason') == 'major_risk' and 'event_id' in n}
        summary['queued_runs'] = _dispatch(conn, scan_id, fixed_at or db.now(), {s['code'] for s in scope},
                                           price_deferred=price_deferred, history=history)
        completed = completed_reviews(conn, previous['started_at'] if previous else None, at)
        # Replay discoveries from failed scans, but not risk notices already saved with them.
        new_events = [e for e in events(conn) if e['scan_id'] > (previous['id'] if previous else 0)
                      and not (e['kind'] == 'major_risk' and e['id'] in notified_risks)]
        candidates = []
        observations = ScanHistory(conn, scan_id)
        for code in {s['code'] for s in scope} | {stock_codes.normalize_key(r['code']) for r in completed}:
            card = card_or_none(conn, code, scan_id=scan_id, history=observations)
            summary['cards'][code] = card
            before = (previous['summary'].get('cards', {}).get(code) if previous else None) or summary['before'].get(code)
            if before and summary['before'].get(code) and before['report_id'] != summary['before'][code]['report_id']:
                before = before | {'status': summary['before'][code]['status']}
            if before and previous is None:
                before = before | {'status': '有效'}
            related = [e for e in events(conn, code=code)
                       if e['scan_id'] == scan_id or e['run_id'] in {r['id'] for r in completed}]
            checks = stored_checks(conn, card['report_id']) if card else []
            if checks:
                body = report_body.load(conn.execute('SELECT body FROM reports WHERE id=?', (card['report_id'],)).fetchone()['body'])
                items = {i['ref']: i for i in disclosure_checks.items(body)}
                checks = [c | {'detail': check_detail(c, items[c['ref']], body)} for c in checks if c['ref'] in items]
            for reason in notification_reasons(before, card, [e for e in new_events if e['code'] == code],
                                               [r for r in completed if stock_codes.normalize_key(r['code']) == code],
                                               checks=checks, new_checks=[c for c in checks if c['id'] not in notified_checks],
                                               last_extreme_zone=summary['last_extreme_zones'].get(code)):
                if (code in entering or code in price_deferred) and reason['reason'] == 'pending_review':
                    continue
                candidates.append({'code': code, 'name': (card or {}).get('name') or summary['names'].get(code), **reason,
                                   'card': card, 'path': f'/stock/{code}',
                                   'latencies': [latency(e, at) for e in related], 'notified_at': at})
            zone = ((card or {}).get('current') or {}).get('current_zone')
            old_zone = ((before or {}).get('current') or {}).get('current_zone')
            if zone in EXTREMES:
                summary['last_extreme_zones'][code] = zone
            elif old_zone in EXTREMES:
                summary['last_extreme_zones'][code] = old_zone
        trade_days = []
        # Emergency notices survive even a calendar failure later in this scan.
        summary['notify'] = [item for item in candidates if item.get('bypass_cooldown')]
        cooling = {(c['code'], c['reason']) for c in candidates if not c.get('bypass_cooldown')}
        relevant = [n for n in notices if (n['code'], n['reason']) in cooling]
        if relevant:
            start = max(min(instant(n['notified_at']).date().isoformat() for n in relevant),
                        (instant(at) - timedelta(days=30)).date().isoformat())
            trade_days = [date.fromisoformat(str(d)).isoformat() for d in source.trade_days(start, at[:10])]
        for candidate in candidates:
            if not candidate.get('bypass_cooldown') and allow_notification(candidate, notices, at, trade_days):
                summary['notify'].append(candidate)
        summary['completed_runs'] = [r['id'] for r in completed]
        summary['backlog'] = [dict(e, **latency(e, at)) for e in events(conn)
                              if e['action'] == 'deferred' and e['code'] not in price_deferred]
        conn.execute("UPDATE scans SET status='done',finished_at=?,summary=? WHERE id=?",
                     (db.now(), json.dumps(summary, ensure_ascii=False), scan_id))
    except Exception as exc:
        log.exception('scan %s failed', scan_id)
        conn.execute("UPDATE scans SET status='failed',finished_at=?,error=?,summary=? WHERE id=?",
                     (db.now(), str(exc), json.dumps(summary, ensure_ascii=False), scan_id))


def view(conn, scan_id: int, *, compact: bool = False) -> dict:
    columns = '*' if not compact else """
        id,status,requested_at,started_at,finished_at,error,
        (SELECT COUNT(*) FROM scan_events WHERE scan_id=scans.id) AS event_count,
        COALESCE(json_array_length(summary,'$.notify'),0) AS notification_count,
        json_extract(summary,'$.failures') AS failures,
        json_extract(summary,'$.check_failures') AS check_failures,
        json_extract(summary,'$.coverage_gaps') AS coverage_gaps
    """
    row = conn.execute(f'SELECT {columns} FROM scans WHERE id=?', (scan_id,)).fetchone()
    if row is None:
        raise RequestError('扫描不存在', 404)
    if compact:
        data = dict(row)
        gaps = [gap for key in ('failures', 'check_failures', 'coverage_gaps')
                for gap in json.loads(data.pop(key) or '[]')]
        if row['error']:
            gaps.append({'reason': row['error']})
        return {'version': VERSION, **data, 'gaps': gaps, 'path': f'/scans/{scan_id}'}
    summary = json.loads(row['summary'] or '{}')
    if isinstance(summary.get('notify'), list):
        summary['notify'] = [
            {k: v for k, v in item.items() if k != 'card_path'} if isinstance(item, dict) else item
            for item in summary['notify']
        ]
    return {'version': VERSION, **dict(row), 'summary': summary,
            'events': [dict(e, **latency(e, db.now())) for e in events(conn, scan_id=scan_id)],
            'notify': summary.get('notify', [])}


def weekly(conn, *, at: str | None = None, compact: bool = False) -> dict:
    with nullcontext() if conn.in_transaction else db.transaction(conn, immediate=False):
        return _weekly(conn, at or db.now(), compact)


def _weekly(conn, at, compact):
    from a_share_research.policy.registry import PolicyError

    since = instant(at) - timedelta(days=7)
    history = ScanHistory(conn)
    subscriptions = subscription_scope(conn)
    all_events = events(conn)
    by_company = defaultdict(list)
    for event in all_events:
        by_company[stock_codes.normalize_key(event['code'])].append(event)
    items = []
    pending = []
    for item in subscriptions.values():
        code = item['code']
        reviews = event_reviews(conn, code, company_events=by_company[code])
        if not compact:
            pending.extend(e for e in reviews if e['review']['state'] not in RESOLVED)
        items.append(item | {'card': card_or_none(conn, code, history=history, reviews=reviews)})
    recent = [dict(e, **latency(e, at)) for e in all_events if instant(e['detected_at']) >= since]
    failures, gaps = [], []
    rows = history.rows
    for row in rows:
        if instant(row['requested_at']) >= since:
            failures.extend({'scan_id': row['id'], 'kind': 'check_failure' if key == 'check_failures' else 'scan_failure', **f}
                            for key in ('failures', 'check_failures')
                            for f in row['summary'].get(key, []))
            # A gap stays reported for the week even after a later scan succeeds: it was never backfilled.
            gaps.extend(row['summary'].get('coverage_gaps', []))
            if row['status'] == 'failed':
                failures.append({'scan_id': row['id'], 'reason': row['error']})
    done = [r for r in rows if r['status'] == 'done']
    checkpoints = [{'code': item['code'], 'report_id': item['card']['report_id'], **checkpoint}
                   for item in items if item['card'] for checkpoint in item['card']['checkpoints']]
    current = [coverage(done, s['code'], at) for s in items]
    failed_reviews = [e for e in all_events if e['run_status'] == 'failed'
                      and e['judgment_completed_at'] and instant(e['judgment_completed_at']) >= since]
    try:
        holdings = _holding_codes(conn, True)
    except PolicyError as exc:
        log.warning('weekly scan report could not verify the holding scope: %s', exc)
        failures.append({'code': None, 'stage': 'holding_scope', 'reason': '本次周报未能核实账户持仓范围'})
        holdings = []
    result = {'version': VERSION, 'since': since.isoformat(), 'as_of': at,
            'status_distribution': dict(Counter((s['card'] or {}).get('status', '无论点卡') for s in items)),
            'zone_distribution': dict(Counter(((s['card'] or {}).get('current') or {}).get('current_zone') or '未测算' for s in items)),
            'checkpoint_count': len(checkpoints),
            'forecast_count': sum(bool(c.get('forecast')) for c in checkpoints),
            'failures': failures,
            'last_scan': {k: done[-1][k] for k in ('id', 'started_at', 'finished_at')} if done else None,
            'coverage_gaps': list({(g['code'], g['uncovered_from']): g for g in
                                   gaps + [c | c['gap'] for c in current if c['gap']]}.values())}
    deferred_by_price = set(done[-1]['summary'].get('price_deferred', [])) if done else set()
    if compact:
        latest = rows[-1] if rows else None
        return result | {'scan_id': latest['id'] if latest else None, 'status': latest['status'] if latest else 'no_scans',
                         'event_count': len(recent),
                         'backlog_count': sum(e['action'] == 'deferred' and e['code'] not in deferred_by_price for e in all_events),
                         'review_failure_count': len(failed_reviews), 'path': '/scans/weekly'}
    origins = {s['code']: dict(code=s['code'], origin=s['origin'], origins=s['origins'].copy()) for s in items}
    return result | {'subscriptions': items, 'scan_scope': _scan_companies(conn, origins, holdings),
            'coverage': current, 'events': recent, 'checkpoints': checkpoints,
            'backlog': [dict(e, **latency(e, at)) for e in all_events
                        if e['action'] == 'deferred' and e['code'] not in deferred_by_price],
            'open_events': [dict(e, **latency(e, at)) for e in pending],
            'review_failures': [dict(e, **latency(e, at)) for e in failed_reviews]}
