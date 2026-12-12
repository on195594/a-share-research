"""Research selection, disclosure evidence queries and durable request identities."""

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timedelta

from a_share_research import db, gate, report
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


def referenced_pdfs(conn: sqlite3.Connection) -> list[str]:
    """Original document hashes in frozen report bodies and run material, including extra sources."""
    hashes = set()

    def obj(value, column):
        if not isinstance(value, dict):
            raise ValueError(f'{column}: expected JSON object')
        return value

    def documents(document, sources, column):
        sources = {} if sources is None else obj(sources, column)
        for doc in [document, *(obj(source, column).get('document') for source in sources.values())]:
            if doc is None:
                continue  # An explicitly unrecorded document identity.
            sha = obj(doc, column).get('sha256', '')
            if sha == '':
                continue
            if not isinstance(sha, str) or not re.fullmatch(r'[0-9a-f]{64}', sha):
                raise ValueError(f'{column}: invalid SHA256 reference')
            hashes.add(sha)

    for (raw,) in conn.execute('SELECT material FROM runs WHERE material IS NOT NULL'):
        column = 'runs.material'
        snapshot = obj(gate.loads_strict(raw), column)
        data = obj(snapshot.get('data'), column)
        if 'doc' not in data:
            raise ValueError(f'{column}: material missing document')
        documents(data['doc'], obj(data.get('extra', {}), column).get('sources'), column)
    for (raw,) in conn.execute('SELECT body FROM reports'):
        column = 'reports.body'
        body = obj(gate.loads_strict(raw), column)
        documents(body.get('document'), body.get('sources'), column)
    return sorted(hashes)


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


_CAPITAL_REQUEST_RE = re.compile(r'capital(-base)?:(.+):([0-9]{4}-[0-9]{2}-[0-9]{2})', re.DOTALL)
_CAPITAL_VERSION = re.compile(r'#v([1-9][0-9]*)$')


def capital_request_id(scope: str, close_day: str, *, version: int | None = None) -> str:
    """Build the durable task key for a scope and exchange close."""
    # Otherwise the first decision for "pool#v1" would reuse the rerun key for "pool".
    if version is None and _CAPITAL_VERSION.search(scope):
        return f'capital-base:{scope}:{close_day}'
    suffix = f'#v{version}' if version is not None else ''
    return f'capital:{scope}{suffix}:{close_day}'


def parse_capital_request_id(request_id: str) -> tuple[str, str, int | None] | None:
    """Read the scope, close day and optional ledger version from a task key."""
    match = _CAPITAL_REQUEST_RE.fullmatch(request_id)
    if match is None:
        return None
    base, scope, close_day = match.groups()
    if not base and (suffix := _CAPITAL_VERSION.search(scope)) and suffix.start():
        return scope[:suffix.start()], close_day, int(suffix[1])
    return scope, close_day, None


def latest_capital_task(conn: sqlite3.Connection, scope: str | None,
                        close_day: str | None = None) -> tuple[sqlite3.Row | None, str | None]:
    """Find the latest task in the requested scope, optionally for a single close."""
    if scope is None:
        return None, None
    for row in conn.execute("""
        SELECT id, request_id, status, recommendation_id, error
        FROM capital_decision_tasks
        ORDER BY id DESC
    """):
        parsed = parse_capital_request_id(row['request_id'])
        if parsed is None:
            continue
        row_scope, row_day, _ = parsed
        if row_scope == scope and (close_day is None or row_day == close_day):
            return row, row_day
    return None, None


def capital_postings(conn, account_id: str, snapshot: dict) -> tuple[bool, int]:
    """New economic postings and still-effective trades. Old snapshots have only a clock boundary."""
    last = snapshot.get('posted_batch_id')
    rows = conn.execute("""
        SELECT b.created_at, count(j.id)
        FROM account_batches b LEFT JOIN account_journal j ON j.batch_id=b.id
            AND j.event ->> '$.kind' IN ('buy','sell')
            AND NOT EXISTS (SELECT 1 FROM account_voids v WHERE v.event_id=j.id)
        WHERE b.account_id=? AND b.status='posted' AND b.id > ?
            AND (b.receipt ->> '$.added' > 0 OR b.receipt ->> '$.voided' > 0)
        GROUP BY b.id
    """, (account_id, last or 0))
    # Old batches mix second and microsecond precision, even within one second.
    if last is None:
        frozen_at = aware_shanghai(snapshot['as_of'])
        rows = ((stamp, count) for stamp, count in rows if aware_shanghai(stamp) > frozen_at)
    counts = [count for _, count in rows]
    return bool(counts), sum(counts)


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
        if manifest['schema_version'] == identity.SCHEMA_VERSION:
            identity.verify(manifest)
        elif manifest['schema_version'] in (1, 2, 3):
            manifest = {key: manifest[key] for key in ('schema_version', 'policy', 'parameters', 'identity')}
        else:
            raise identity.IdentityError('未知政策身份版本')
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
    fields = ('document', 'sources', 'open_questions', *CITED_SECTIONS, 'methods', 'valuation', 'stance')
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
    """Events still awaiting a resolved disposition or historical citation coverage."""
    return [e for e in event_reviews(conn, code) if e['review']['state'] not in RESOLVED]


def request_intent(request: str | None) -> dict:
    """User-visible input, normalized across old explicit defaults and compact v32 requests."""
    saved = json.loads(request or "null") or {}
    return {k: v for k, v in saved.items() if v is not None and k not in ("holdings_snapshot", "independent")
            and (k != "question" or v != "") and (k != "holdings_context" or v)}


def validate_independent(independent: bool, *, question: str = "", parent_report_id: int | None = None,
                          feedback: dict | None = None, holdings_context: bool | None = None) -> None:
    """Reject competing research intents on an independent blind request."""
    if independent and (bool(question.strip()) or parent_report_id is not None
                        or feedback is not None or holdings_context is True):
        raise RequestError("独立盲研不能同时指定自定义问题、前序报告、反馈核查或知仓上下文", 400)


def submission_code(code: str, request_id: str, question: str = "", *, parent_report_id: int | None = None) -> str:
    valid_code = stock_codes.normalize_key(code) if stock_codes.CODE_RE.fullmatch(code) else ""
    if (not valid_code and (code or parent_report_id is None)) or not 1 <= len(request_id) <= 128 or len(question) > 4000:
        raise RequestError("需要 6 位公司代码、1–128 字请求编号；问题不超过 4000 字")
    return valid_code


def insert_research_run(conn: sqlite3.Connection, code: str, request_id: str, name: str | None, created_at: str,
                        run_request: report.RunRequest) -> int:
    """A repeated key must describe the same intent and inputs, excluding the server's snapshot."""
    if isinstance(run_request, (report.PriceRun, report.DiagnosticRun)):
        raise RequestError("此入口仅受理研究任务")
    fields = run_request.db_fields()
    run_id = db.create_run(conn, code, request_id, name=name, created_at=created_at, **fields)
    previous = conn.execute("SELECT kind, intent, company_key, request FROM runs WHERE id=?", (run_id,)).fetchone()
    request = fields["payload"]
    request.pop("holdings_snapshot", None)
    if (previous["kind"] != "research" or previous["intent"] != run_request.intent
            or previous["company_key"] != code or request_intent(previous["request"]) != request):
        raise RequestError("请求编号已用于不同内容，请换一个编号", 409)
    return run_id


BlindRun = (report.BatchScreenRun | report.DiscoveryScreenRun | report.BlindSecondCheckRun
            | report.EventReviewRun | report.CapitalFollowupRun)


def enqueue_blind_run(conn: sqlite3.Connection, request_id: str, *, code: str, run_request: BlindRun,
                      name: str | None = None, requester: str | None = None) -> int:
    """Queue public research once, without account access or inheritance from a prior report."""
    if not isinstance(run_request, BlindRun):
        raise RequestError("此入口仅受理盲研分派任务")
    question = run_request.question if isinstance(run_request, report.CapitalFollowupRun) else ""
    code = submission_code(code, request_id, question)
    key = request_key(requester, request_id) if requester is not None else request_id
    return insert_research_run(conn, code, key, name, db.now(), run_request)


def subscription_scope(conn):
    items = {}
    for row in conn.execute(
        'SELECT company_key, origin, added_at, last_close, last_close_date '
        'FROM subscriptions ORDER BY company_key, rowid'
    ):
        code = row['company_key']
        if code not in items:
            items[code] = dict(code=code, origin=row['origin'], added_at=row['added_at'],
                               last_close=row['last_close'], last_close_date=row['last_close_date'], origins=[])
        item = items[code]
        if row['origin'] not in item['origins']:
            item['origins'].append(row['origin'])
        item['added_at'] = min(item['added_at'], row['added_at'])
        if row['last_close'] is not None and (
            item['last_close'] is None or (row['last_close_date'] or '') >= (item['last_close_date'] or '')
        ):
            item['last_close'], item['last_close_date'] = row['last_close'], row['last_close_date']
    return items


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
    from a_share_research import report as report_body, stance, valuation

    if not stock_codes.KEY_RE.fullmatch(code):
        raise RequestError("公司代码必须为六位数字")
    keys = ",".join(f"'{key}'" for key in report_body.CARD_FIELDS)
    row = conn.execute(
        "SELECT r.id, r.name, r.created_at, COALESCE(u.finished_at,r.created_at) AS completed_at, r.period, "
        f"(SELECT json_group_object(key, r.body -> fullkey) FROM json_each(r.body) WHERE key IN ({keys})) AS body "
        "FROM reports r JOIN runs u ON u.id = r.run_id "
        f"WHERE r.id=({LATEST_FORMAL_REPORT_ID})", (code,),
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


def closing_prices(conn, closes=None, *, codes=None):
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
    """Current observations and report-bound check failures from one snapshot."""

    def __init__(self, conn, scan_id=None, *, fields=('closes', 'failures', 'check_failures', 'coverage_gaps',
                                                      'scope', 'announcements_succeeded', 'checks_succeeded',
                                                      'price_deferred')):
        self.rows = []
        self.announcements = {}
        self.checks = {}
        closes = {}
        paths = ','.join(f"'$.{key}'" for key in fields)
        for row in conn.execute(f"""
            SELECT id,status,requested_at,started_at,finished_at,error,json_extract(summary,{paths}) AS observations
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
            for failure in reversed(summary.get('check_failures') or []):
                self.checks[failure['code'], failure['report_id']] = {'kind': 'check_failure', **failure, 'scan_id': row['id']}
        self.closes = closing_prices(conn, closes) if 'closes' in fields else {}

    def close(self, code):
        return dict(self.closes.get(code, {'last_close': None, 'last_close_date': None}))


def monitor_cards(conn, holding_codes) -> dict:
    scope = {item['code']: item['origin'] for item in subscription_scope(conn).values()}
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
