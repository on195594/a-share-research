"""Research selection, disclosure evidence queries and durable request identities."""

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timedelta

from pydantic import ValidationError

from a_share_research import db, evidence, report
from a_share_research.core import stock_codes
from a_share_research.errors import RequestError
from a_share_research.report import CITED_SECTIONS, RESOLVED, REVIEW_LABELS, event_evidence, load_report_body

VERSION = "research-v1"


RESEARCH_ORIGINAL = "u.kind = 'research' AND u.replay_of IS NULL AND NOT u.is_feedback"
FORMAL_REPORT = f"{RESEARCH_ORIGINAL} AND r.passed = 1 AND u.status = 'done'"


def report_fields_sql(fields: tuple[str, ...], *, column: str = "r.body") -> str:
    """Project fixed report paths in the same order load_report_body decodes them."""
    paths = ", ".join(f"'$.{field}'" for field in ("schema_version", *fields))
    return f"json_extract({column}, {paths})"


def holdings_aware(alias: str = "u") -> str:
    """A run accepted with holdings_context; older requests omit the key and are blind."""
    return f"COALESCE(json_extract({alias}.request, '$.holdings_context'), 0) = 1"


HOLDINGS_AWARE = holdings_aware()
INPUT_MODE = f"CASE WHEN {HOLDINGS_AWARE} THEN 'holdings_context' ELSE 'blind' END"
# Blind research never reads a holdings-aware run's report, feedback or methods.
RESEARCH_BLIND = f"{RESEARCH_ORIGINAL} AND NOT ({HOLDINGS_AWARE})"
BLIND_FORMAL_REPORT = f"{RESEARCH_BLIND} AND r.passed = 1 AND u.status = 'done'"


def blind_report_at(company: str, moment: str) -> str:
    """SQL for the id of the newest formal blind report of `company` that could be read at `moment`."""
    return (f"SELECT r.id FROM reports r JOIN runs u ON u.id = r.run_id"
            f" WHERE r.company_key = {company} AND {BLIND_FORMAL_REPORT}"
            f" AND r.created_at <= {moment} AND (u.finished_at IS NULL OR u.finished_at <= {moment})"
            f" ORDER BY r.created_at DESC, r.id DESC LIMIT 1")


def active_research_codes(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT DISTINCT company_key FROM runs WHERE kind='research' AND status IN ('queued','running')")
    return {row[0] for row in rows}


def recent_blind_run_days(conn) -> dict[str, str]:
    """Latest blind research run creation date (YYYY-MM-DD) per company_key."""
    return dict(conn.execute(f"""
        SELECT u.company_key, MAX(substr(u.created_at, 1, 10)) AS latest_day
        FROM runs u WHERE {RESEARCH_BLIND} GROUP BY u.company_key HAVING length(latest_day) > 0
    """))


def active_blind_codes(conn: sqlite3.Connection) -> set[str]:
    """Companies whose card may still change; a holdings-aware run never becomes one."""
    return {row[0] for row in conn.execute(
        f"SELECT DISTINCT u.company_key FROM runs u WHERE {RESEARCH_BLIND} AND u.status IN ('queued','running')")}


def input_mode(request: dict | None) -> str:
    """Scoring and display label of a saved request; the key is omitted (blind) unless set."""
    return "holdings_context" if (request or {}).get("holdings_context") is True else "blind"


def referenced_pdfs(conn: sqlite3.Connection) -> list[str]:
    """Original document hashes in report bodies, including extra sources."""
    hashes = set()

    for (raw,) in conn.execute('SELECT body FROM reports'):
        column = 'reports.body'
        try:
            body = load_report_body(raw, only=('document', 'sources', 'evidence_index'))
        except ValidationError as exc:
            if any(error['loc'][-1:] == ('sha256',) for error in exc.errors(include_input=False)):
                raise ValueError(f'{column}: invalid SHA256 reference') from exc
            raise ValueError(f'{column}: expected JSON object') from exc
        except ValueError as exc:
            raise ValueError(f'{column}: expected JSON object') from exc
        if 'evidence_index' in body:
            for key, pages in evidence.cited_pages(body['evidence_index']).items():
                if key not in body['sources'] or not set(pages).issubset(body['sources'][key].get('pages', [])):
                    raise ValueError(f'{column}: missing disclosure source or pages for {key}')
        documents = [source['document'] for source in body['sources'].values()]
        if 'document' in body:
            documents.append(body['document'])
        for document in documents:
            if sha := document.get('sha256'):
                if not re.fullmatch(r'[0-9a-f]{64}', sha):
                    raise ValueError(f'{column}: invalid SHA256 reference')
                hashes.add(sha)
    return sorted(hashes)


# Resolve the winning row before projecting JSON, even when several reports match.
# Cards, scan reviews and entry decisions read blind research only; holdings-aware reports sit beside them.
_FORMAL_ORDER = "r.created_at DESC, r.id DESC"
LATEST_FORMAL_REPORT_ID = (
    "SELECT r.id FROM reports r JOIN runs u ON u.id=r.run_id "
    f"WHERE r.company_key=? AND {BLIND_FORMAL_REPORT} ORDER BY {_FORMAL_ORDER} LIMIT 1"
)


def ready(status: str, passed: int) -> bool:
    """A report is final only when its run agrees: reviewed and done, or failed."""
    return (status, passed) in (("done", 1), ("failed", 0))


def request_key(requester: str, request_id: str) -> str:
    """Scope a client request ID to its authenticated requester."""
    if not 1 <= len(request_id) <= 128:
        raise RequestError("请求编号须为 1–128 字")
    # Longer than any client ID, so a legacy lookup can never match a scoped key.
    digest = hashlib.sha512(f"{requester}\0{request_id}".encode()).hexdigest()
    return f"research:{digest}"


def aware_shanghai(stamp: str) -> datetime:
    """Normalize a stored timestamp to Shanghai time, including legacy naive values."""
    parsed = datetime.fromisoformat(stamp)
    return parsed.replace(tzinfo=db.SHANGHAI) if parsed.tzinfo is None else parsed.astimezone(db.SHANGHAI)


def events(conn, *, scan_id: int | None = None, code: str | None = None) -> list[dict]:
    """Read matching announcements and their linked research outcomes in discovery order."""
    if code is not None:
        code = stock_codes.normalize_key(code)
    where, params = [], []
    for column, value in (('e.scan_id', scan_id), ('e.company_key', code)):
        if value is not None:
            where.append(column + '=?')
            params.append(value)
    rows = conn.execute(
        'SELECT e.id,e.scan_id,e.code,e.doc_key,e.title,e.announced,e.url,e.kind,e.severity,e.detected_at,e.action,e.run_id,'
        'u.status AS run_status,u.finished_at AS judgment_completed_at,r.passed '
        'FROM scan_events e LEFT JOIN runs u ON u.id=e.run_id LEFT JOIN reports r ON r.run_id=u.id '
        + ('WHERE ' + ' AND '.join(where) if where else '') + ' ORDER BY e.id', params)
    return [dict(r) for r in rows]


def event_reviews(conn, code: str, *, company_events=None, include_no_card=False) -> list[dict]:
    """Every dispatchable event of a company with its handling state; read-only."""
    code = stock_codes.normalize_key(code)
    if company_events is None:
        company_events = events(conn, code=code)
    actions = {'deferred', 'queued_review', 'covered'}
    if include_no_card:
        actions.add('no_card')
    items = [e for e in company_events if e['severity'] >= 2 and e['action'] in actions]
    if not items:
        return []
    first = min(aware_shanghai(e['announced']).date() for e in items)
    fields = ('document', 'sources', 'evidence_index', 'open_questions', *CITED_SECTIONS, 'methods', 'valuation', 'stance')
    # The coarse SQL date bound includes offset timestamps; compare Shanghai dates below.
    reports = [dict(r) for r in conn.execute(
        'SELECT r.id, r.run_id, COALESCE(u.finished_at, r.created_at) AS completed_at FROM reports r '
        f'JOIN runs u ON u.id=r.run_id WHERE r.company_key=? AND {BLIND_FORMAL_REPORT} '
        'AND completed_at >= ? ORDER BY r.id DESC', (code, (first - timedelta(days=2)).isoformat()))]

    def evidence(record, event):
        """Read and decode only the reports an event needs, once across all events for this company."""
        if 'body' not in record:
            sections, = conn.execute(f'SELECT {report_fields_sql(fields)} FROM reports r WHERE r.id=?',
                                     (record['id'],)).fetchone()
            record['body'] = load_report_body(sections, fields=fields)
        return event_evidence(record['body'], event)

    result = []
    for event in items:
        candidates = [r for r in reports if aware_shanghai(r['completed_at']).date() >= aware_shanghai(event['announced']).date()]
        found = next(((r, ev) for r in candidates if (ev := evidence(r, event))['state'] in RESOLVED), None)
        own = next((r for r in candidates if r['run_id'] == event['run_id']), None)
        if found:
            report, review = found
        elif event['action'] == 'no_card':
            # Preserve the discovery-time record until a formal report actually settles it.
            continue
        elif event['action'] == 'deferred':
            report, review = None, {'state': 'awaiting_research'}
        elif event['run_status'] in ('queued', 'running'):
            report, review = None, {'state': 'researching'}
        elif event['run_status'] == 'failed':
            report, review = None, {'state': 'research_failed'}
        elif report := own or (candidates[0] if candidates else None):
            review = evidence(report, event)
        else:
            review = {'state': 'not_read'}
        review = {'sources': [], 'items': []} | review | {
            'label': REVIEW_LABELS[review['state']], 'report_id': report['id'] if report else None}
        result.append(event | {'review': review})
    return result


def open_events(conn, code: str) -> list[dict]:
    """Events still awaiting a resolved disposition or historical citation coverage."""
    return [e for e in event_reviews(conn, code) if e['review']['state'] not in RESOLVED]


def request_intent(request: str | None) -> dict:
    """User-visible input, normalized across old explicit defaults and compact v32 requests."""
    saved = json.loads(request or "null") or {}
    return {k: v for k, v in saved.items() if v is not None and k not in ("holdings_snapshot", "independent")
            and (k != "question" or v != "") and (k != "holdings_context" or v)}


def validate_independent(independent: bool, *, question: str = "", parent_report_id: int | None = None,
                          holdings_context: bool | None = None) -> None:
    """Reject competing research intents on an independent blind request."""
    if independent and (bool(question.strip()) or parent_report_id is not None
                        or holdings_context is True):
        raise RequestError("独立盲研不能同时指定自定义问题、前序报告或知仓上下文", 400)


def submission_code(code: str, request_id: str, question: str = "", *, parent_report_id: int | None = None) -> str:
    valid_code = stock_codes.normalize_key(code) if stock_codes.CODE_RE.fullmatch(code) else ""
    if (not valid_code and (code or parent_report_id is None)) or not 1 <= len(request_id) <= 128 or len(question) > 4000:
        raise RequestError("需要 6 位公司代码、1–128 字请求编号；问题不超过 4000 字")
    return valid_code


def insert_research_run(conn: sqlite3.Connection, code: str, request_id: str, name: str | None, created_at: str,
                        run_request: report.RunRequest) -> int:
    """A repeated key must describe the same intent and inputs, excluding the server's snapshot."""
    fields = run_request.db_fields()
    run_id = db.create_run(conn, code, request_id, name=name, created_at=created_at, **fields)
    previous = conn.execute("SELECT kind, intent, company_key, request FROM runs WHERE id=?", (run_id,)).fetchone()
    request = fields["payload"]
    request.pop("holdings_snapshot", None)
    if (previous["kind"] != "research" or previous["intent"] != run_request.intent
            or previous["company_key"] != code or request_intent(previous["request"]) != request):
        raise RequestError("请求编号已用于不同内容，请换一个编号", 409)
    return run_id


BlindRun = report.BatchScreenRun | report.DiscoveryScreenRun | report.BlindSecondCheckRun | report.EventReviewRun


def enqueue_blind_run(conn: sqlite3.Connection, request_id: str, *, code: str, run_request: BlindRun,
                      name: str | None = None, requester: str | None = None) -> int:
    """Queue public research once, without account access or inheritance from a prior report."""
    if not isinstance(run_request, BlindRun):
        raise RequestError("此入口仅受理盲研分派任务")
    code = submission_code(code, request_id)
    key = request_key(requester, request_id) if requester is not None else request_id
    return insert_research_run(conn, code, key, name, db.now(), run_request)


def blind_report_ids(conn: sqlite3.Connection) -> dict[str, int]:
    """The complete card set in one read, including a company's first report and cards pending review."""
    return dict(conn.execute(f"""
        SELECT company_key, id FROM (
            SELECT r.company_key, r.id, row_number() OVER (PARTITION BY r.company_key ORDER BY {_FORMAL_ORDER}) AS rank
            FROM reports r JOIN runs u ON u.id=r.run_id WHERE {BLIND_FORMAL_REPORT}
        ) WHERE rank=1 ORDER BY company_key"""))


def blind_card_codes(conn):
    return [row[0] for row in conn.execute(
        f"SELECT DISTINCT r.company_key FROM reports r JOIN runs u ON u.id = r.run_id "
        f"WHERE {BLIND_FORMAL_REPORT} ORDER BY r.company_key")]


def stored_checks(conn, report_id: int) -> list[dict]:
    """Read append-only evidence in the pure judge's field vocabulary."""
    rows = conn.execute('SELECT * FROM disclosure_checks WHERE report_id=? ORDER BY id', (report_id,))
    return [dict(r) | {'ref': r['item_ref'], 'identity': r['source_identity'],
                      'observed': json.loads(r['observed']),
                      'evidence': json.loads(r['evidence']) if r['evidence'] else None} for r in rows]


def card_checks(conn: sqlite3.Connection, report_id: int) -> list[dict]:
    """Public effective disclosure checks; storage identities stay internal."""
    from a_share_research import disclosure_checks

    fields = ('ref', 'kind', 'metric', 'period', 'source', 'announced',
              'observed', 'outcome', 'direction', 'reason')
    return [{key: check[key] for key in fields}
            for check in disclosure_checks.latest(stored_checks(conn, report_id))]


def company_card(conn: sqlite3.Connection, code: str, *, scan_id: int | None = None, history=None, reviews=None) -> dict:
    """A2 read-only projection of the latest reviewed, non-feedback blind company research."""
    from a_share_research import stance, valuation

    if not stock_codes.KEY_RE.fullmatch(code):
        raise RequestError("公司代码必须为六位数字")
    row = conn.execute(
        "SELECT r.id, r.name, r.created_at, COALESCE(u.finished_at,r.created_at) AS completed_at, r.period, "
        f"{report_fields_sql(report.CARD_FIELDS)} AS body "
        "FROM reports r JOIN runs u ON u.id = r.run_id "
        f"WHERE r.id=({LATEST_FORMAL_REPORT_ID})", (code,),
    ).fetchone()
    if row is None:
        raise RequestError("暂无通过复核的非纠错研究报告", 404)
    body = load_report_body(row["body"], fields=report.CARD_FIELDS)
    calc = body["valuation_calc"]
    summary = None
    if calc is not None:
        summary = {k: calc[k] for k in ("rule", "zone", "zones", "implied", "consensus", "as_of", "close", "not_priced", "error",
                                        "profit_base")
                   if k in calc}
        if "scenarios" in calc:
            summary["scenarios"] = {name: {"annual_return": scenario["annual_return"]}
                                    for name, scenario in calc["scenarios"].items()}
        if calc.get("v2") is not None:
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
            **{key: body.get(key) for key in report.CARD_FIELDS},
            # Four card fields are reshaped rather than copied from the stored body.
            "risks": [item["text"] for item in body["risks"][:3]],
            "checkpoints": [{k: item[k] for k in ("text", "forecast") if k in item}
                            for item in body["checkpoints"]],
            "valuation_calc": summary,
            "open_questions": body["open_questions"]}


def card_or_none(conn, code: str, *, scan_id: int | None = None, history=None, reviews=None) -> dict | None:
    try:
        return company_card(conn, code, scan_id=scan_id, history=history, reviews=reviews)
    except RequestError as exc:
        if exc.status != 404:
            raise
        return None


def closing_prices(conn, *, codes):
    """Latest scan close recorded for each requested code."""
    closes = {}
    # Only the newest scan recording each code, instead of decoding every scan.
    for code in codes:
        key = stock_codes.normalize_key(code)
        if key is None:
            continue
        path = f'$.closes.{key}'
        row = conn.execute('SELECT summary -> ? FROM scans WHERE summary -> ? IS NOT NULL'
                           ' ORDER BY id DESC LIMIT 1', (path, path)).fetchone()
        if row:
            closes[key] = json.loads(row[0])
    return closes


class ScanHistory:
    """Current observations and report-bound check failures from one snapshot."""

    # Matches the scans_observations index, so reading history never parses the summaries.
    FIELDS = ('closes', 'failures', 'check_failures', 'coverage_gaps', 'scope', 'announcements_succeeded',
              'checks_succeeded', 'price_deferred')
    OBSERVATIONS = f"CAST(json_extract(summary, {', '.join(f"'$.{key}'" for key in FIELDS)}) AS TEXT)"

    def __init__(self, conn, scan_id=None):
        self.rows = []
        self.announcements = {}
        self.checks = {}
        closes = {}
        for row in conn.execute(f"""
            SELECT id,status,requested_at,started_at,finished_at,error,{self.OBSERVATIONS} AS observations
            FROM scans ORDER BY id
        """):
            values = json.loads(row['observations']) if row['observations'] else []
            summary = {k: v for k, v in zip(self.FIELDS, values) if v is not None}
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
            for failure in reversed(summary.get('check_failures') or []):
                self.checks[failure['code'], failure['report_id']] = {'kind': 'check_failure', **failure, 'scan_id': row['id']}
        self.closes = closes

    def close(self, code):
        return dict(self.closes.get(code, {'last_close': None, 'last_close_date': None}))


def monitor_cards(conn, holding_codes) -> dict:
    scope: dict[str, str] = {}
    for code in holding_codes:
        scope.setdefault(code, 'external')
    for code in blind_card_codes(conn):
        scope.setdefault(code, 'card')
    history = ScanHistory(conn) if scope else None
    cards, missing = [], []
    for code, origin in scope.items():
        card = card_or_none(conn, code, history=history)
        if card is None:
            missing.append(dict(code=code, origin=origin))
        else:
            cards.append(card | dict(origin=origin))
    return dict(status='ok', cards=cards, missing=missing)
