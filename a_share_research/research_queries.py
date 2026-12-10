"""Research selection, disclosure evidence queries and durable request identities."""

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timedelta

from a_share_research import db
from a_share_research.core import stock_codes
from a_share_research.report import CITED_SECTIONS, RESOLVED, REVIEW_LABELS, event_evidence

VERSION = "research-v1"


class RequestError(ValueError):
    """A request failure with its public HTTP status."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


RESEARCH_ORIGINAL = "u.kind = 'research' AND u.replay_of IS NULL AND NOT u.is_feedback"
FORMAL_REPORT = f"{RESEARCH_ORIGINAL} AND r.passed = 1 AND u.status = 'done'"


def holdings_aware(alias: str = "u") -> str:
    """A run accepted with holdings_context; older requests omit the key and are blind."""
    return f"COALESCE(json_extract({alias}.request, '$.holdings_context'), 0) = 1"


HOLDINGS_AWARE = holdings_aware()
INPUT_MODE = f"CASE WHEN {HOLDINGS_AWARE} THEN 'holdings_context' ELSE 'blind' END"
# Blind research never reads a holdings-aware run's report, feedback or methods.
RESEARCH_BLIND = f"{RESEARCH_ORIGINAL} AND NOT ({HOLDINGS_AWARE})"
BLIND_FORMAL_REPORT = f"{RESEARCH_BLIND} AND r.passed = 1 AND u.status = 'done'"


def isolated_blind_material_sql(column: str = "u.material") -> str:
    """SQLite JSON predicate proving a blind run's material carries no prior report, context or holdings."""
    return (
        f"(json_type({column},'$.data.extra.context')='array'"
        f" AND json_array_length({column},'$.data.extra.context')=0"
        f" AND json_extract({column},'$.data.extra.prior') IS NULL"
        f" AND NOT COALESCE(json_extract({column},'$.data.extra.holdings_context'),0)"
        f" AND json_extract({column},'$.data.extra.holdings_snapshot') IS NULL)"
    )


def input_mode(request: dict | None) -> str:
    """Scoring and display label of a saved request; the key is omitted (blind) unless set."""
    return "holdings_context" if (request or {}).get("holdings_context") is True else "blind"


# A report's financial coverage: the later of its period and its newest T.* table period. Reports
# saved before period tracked the table recorded only the base document's period (e.g. a prior
# annual report while the table already held the half year). Expects the reports table aliased r.
COVERAGE = ("MAX(r.period, COALESCE((SELECT MAX(v.key) FROM json_each(r.body, '$.table') t,"
            " json_each(t.value, '$.values') v WHERE json_extract(t.value, '$.id') LIKE 'T.%'), ''))")


# Resolve the winning row before projecting JSON, even when several reports match.
# Cards, scan reviews and entry decisions read blind research only; holdings-aware reports sit beside them.
LATEST_FORMAL_REPORT_ID = (
    "SELECT r.id FROM reports r JOIN runs u ON u.id=r.run_id "
    f"WHERE r.company_key=? AND {BLIND_FORMAL_REPORT} ORDER BY r.created_at DESC,r.id DESC LIMIT 1"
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


_CAPITAL_REQUEST_RE = re.compile(r'^capital:(.+?)(?:#v([1-9][0-9]*))?:([0-9]{4}-[0-9]{2}-[0-9]{2})$')


def capital_request_id(scope: str, close_day: str, *, version: int | None = None) -> str:
    """Build the durable task key for a scope and exchange close."""
    suffix = f'#v{version}' if version is not None else ''
    return f'capital:{scope}{suffix}:{close_day}'


def parse_capital_request_id(request_id: str) -> tuple[str, str, int | None] | None:
    """Read the scope, close day and optional ledger version from a task key."""
    match = _CAPITAL_REQUEST_RE.fullmatch(request_id)
    if match is None:
        return None
    scope, raw_version, close_day = match.groups()
    return scope, close_day, int(raw_version) if raw_version is not None else None


def latest_capital_task(conn: sqlite3.Connection, scope: str | None,
                        close_day: str | None = None) -> tuple[sqlite3.Row | None, str | None]:
    """Find the latest task in the requested scope, optionally for a single close."""
    if scope is None:
        return None, None
    for row in conn.execute("""
        SELECT id, request_id, status, recommendation_id, error
        FROM capital_decision_tasks
        WHERE substr(request_id, 1, 8) = 'capital:'
        ORDER BY id DESC
    """):
        parsed = parse_capital_request_id(row['request_id'])
        if parsed is None:
            continue
        row_scope, row_day, _ = parsed
        if row_scope == scope and (close_day is None or row_day == close_day):
            return row, row_day
    return None, None


def aware_shanghai(stamp: str) -> datetime:
    """Normalize a stored timestamp to Shanghai time, including legacy naive values."""
    parsed = datetime.fromisoformat(stamp)
    return parsed.replace(tzinfo=db.SHANGHAI) if parsed.tzinfo is None else parsed.astimezone(db.SHANGHAI)


def read_policy_version(conn: sqlite3.Connection, selected: str, *, error_cls=RequestError) -> dict:
    """Verify a registered manifest against the identity used to select it."""
    from a_share_research.policy import identity

    row = conn.execute('SELECT manifest FROM policy_versions WHERE identity=?', (selected,)).fetchone()
    if row is None:
        raise error_cls('政策身份未登记；不能将旧投影 profile 当作完整政策', 404)
    try:
        manifest = json.loads(row[0])
        if (not isinstance(manifest, dict) or type(manifest.get('schema_version')) is not int
                or not isinstance(manifest.get('policy'), str)
                or not isinstance(manifest.get('parameters'), dict) or not manifest['parameters']
                or manifest.get('identity') != selected):
            raise identity.IdentityError('policy manifest malformed or differs from key')
        if manifest['schema_version'] not in (1, 2):
            identity.verify(manifest)
    except (ValueError, KeyError, TypeError) as exc:
        raise error_cls(f'政策身份记录损坏：{exc}', 409) from None
    return manifest


def read_policy_activation(conn: sqlite3.Connection) -> dict | None:
    cursor = conn.execute('SELECT * FROM policy_activations ORDER BY id DESC LIMIT 1')
    row = cursor.fetchone()
    return dict(zip((column[0] for column in cursor.description), row)) if row is not None else None


def read_policy_state(conn: sqlite3.Connection, *, error_cls=RequestError) -> dict:
    """Read the current pointer and its verified manifest, including archived versions."""
    from a_share_research.policy import identity

    activation = read_policy_activation(conn)
    if activation is None:
        return dict(activation=None, manifest=None, installed=False)
    manifest = read_policy_version(conn, activation['identity'], error_cls=error_cls)
    return dict(activation=activation, manifest=manifest, installed=identity.installed(manifest))


def read_active_policy(conn: sqlite3.Connection, *, error_cls=RequestError) -> tuple[dict, dict]:
    state = read_policy_state(conn, error_cls=error_cls)
    if state['activation'] is None:
        raise error_cls('生效政策尚未启用，请先读取当前指针', 409)
    if not state['installed']:
        raise error_cls('当前生效政策的身份版本与运行版本不一致，须重新登记并启用', 409)
    return state['activation'], state['manifest']


def active_untradable_boards(conn: sqlite3.Connection) -> list[str]:
    """Read the board restrictions bound to the verified, installed policy identity."""
    _, manifest = read_active_policy(conn)
    return manifest['parameters'].get('untradable_boards', [])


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
    fields = ('document', 'sources', 'open_questions', *CITED_SECTIONS)
    paths = ','.join(f"'$.{field}'" for field in fields)
    # The coarse SQL date bound includes offset timestamps; compare Shanghai dates below.
    reports = [dict(r) for r in conn.execute(
        'SELECT r.id, r.run_id, COALESCE(u.finished_at, r.created_at) AS completed_at, '
        f'json_extract(r.body,{paths}) AS sections FROM reports r '
        f'JOIN runs u ON u.id=r.run_id WHERE r.company_key=? AND {BLIND_FORMAL_REPORT} '
        'AND completed_at >= ? ORDER BY r.id DESC', (code, (first - timedelta(days=2)).isoformat()))]

    def evidence(report, event):
        """Decode report sections once across all events for this company."""
        if 'body' not in report:
            report['body'] = dict(zip(fields, json.loads(report.pop('sections'))))
        return event_evidence(report['body'], event)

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
    """Events not yet shown to be read and cited by a published report: they stay visible until then."""
    return [e for e in event_reviews(conn, code) if e['review']['state'] not in RESOLVED]


def request_intent(request: str | None) -> dict:
    """What a request asked for; the server's holdings snapshot is not part of it."""
    saved = json.loads(request or "null") or {}
    saved.pop("holdings_snapshot", None)
    return saved


def validate_independent(independent: bool, *, question: str = "", parent_report_id: int | None = None,
                          feedback: dict | None = None, holdings_context: bool | None = None) -> None:
    """Reject competing research intents on an independent blind request."""
    if independent and (bool(question.strip()) or parent_report_id is not None
                        or feedback is not None or holdings_context is True):
        raise RequestError("独立盲研不能同时指定自定义问题、前序报告、反馈核查或知仓上下文", 400)


def prepare_run_request(code: str, request_id: str, question: str, *, parent_report_id: int | None = None,
                        feedback: dict | None = None, events: list[dict] | None = None,
                        company_query: str | None = None, independent: bool = False,
                        holdings_context: bool | None = None) -> tuple[str, dict]:
    """Validate common submission fields and build the request without any account snapshot."""
    valid_code = stock_codes.normalize_key(code) if stock_codes.CODE_RE.fullmatch(code) else ""
    if (not valid_code and (code or parent_report_id is None)) or not 1 <= len(request_id) <= 128 or len(question) > 4000:
        raise RequestError("需要 6 位公司代码、1–128 字请求编号；问题不超过 4000 字")
    code = valid_code
    question = question.strip()
    validate_independent(independent, question=question, parent_report_id=parent_report_id,
                          feedback=feedback, holdings_context=holdings_context)
    request = {"question": question, "parent_report_id": parent_report_id, "feedback": feedback}
    if company_query is not None:
        request["company_query"] = company_query
    if events:
        # Frozen public announcement identities from the scanner; older requests keep their exact payload.
        request["events"] = events
    if independent:
        request["independent"] = True
    return code, request


def insert_research_run(conn, code: str, request_id: str, name: str | None, created_at: str, payload: dict) -> int:
    """Insert a run or return its receipt when the same request was already accepted."""
    row = conn.execute(
        "INSERT INTO runs (request_id, kind, code, name, status, created_at, request)"
        " VALUES (?, 'research', ?, ?, 'queued', ?, ?) ON CONFLICT(request_id) DO NOTHING RETURNING id",
        (request_id, code, name, created_at, json.dumps(payload, ensure_ascii=False, sort_keys=True)),
    ).fetchone()
    if row:
        return row["id"]
    previous = conn.execute("SELECT id, kind, company_key, request FROM runs WHERE request_id=?",
                            (request_id,)).fetchone()
    request = {k: v for k, v in payload.items() if k != "holdings_snapshot"}
    if previous["kind"] != "research" or previous["company_key"] != code or request_intent(previous["request"]) != request:
        raise RequestError("请求编号已用于不同内容，请换一个编号", 409)
    return previous["id"]


def enqueue_blind_run(conn, request_id: str, *, code: str, name: str | None = None, question: str = "",
                      events: list[dict] | None = None, requester: str | None = None, independent: bool = False) -> int:
    """Queue public research once, without account access or inheritance from a prior report."""
    code, request = prepare_run_request(code, request_id, question, events=events, independent=independent)
    key = request_key(requester, request_id) if requester is not None else request_id
    return insert_research_run(conn, code, key, name, db.now(), request)
