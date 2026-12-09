"""Shared research submission and public evidence views; no model or account actions."""

import hashlib
import json
import logging
import re
import sqlite3
from contextlib import nullcontext
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field
from requests import RequestException

from a_share_research import report as report_body
from a_share_research import api_keys, batches, companies, db, stance as stances
from a_share_research import model_profile, stock_codes
from a_share_research.evidence import report_source_view, projection
from a_share_research.reviewing import legacy_issue_view, audit_view, issue_view, binding_view

VERSION = "research-v1"


class RequestError(ValueError):
    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


class ResearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    code: str = Field(pattern=stock_codes.KEY_PATTERN)
    request_id: str = Field(min_length=1, max_length=128)
    question: str = Field(default="", max_length=4000,
                          description="公开研究问题，不写股数、成本等账户信息；需结合持仓时设 holdings_context=true，由服务冻结持仓快照")
    parent_report_id: int | None = Field(default=None, gt=0)
    holdings_context: bool = False
    independent: bool = Field(
        default=False,
        description="仅在候选处于‘缺独立二检’需补做无议题开仓盲研二检时设为 true（须保持 question 为空，且不得与 parent_report_id 或 holdings_context 同时使用），常规研究勿传",
    )


def _validate_independent(independent: bool, *, question: str = "", parent_report_id: int | None = None,
                          feedback: dict | None = None, holdings_context: bool | None = None) -> None:
    if independent and (bool(question.strip()) or parent_report_id is not None
                        or feedback is not None or holdings_context is True):
        raise RequestError("独立盲研不能同时指定自定义问题、前序报告、反馈核查或知仓上下文", 400)


class FeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    request_id: str = Field(min_length=1, max_length=128)
    location: str = Field(min_length=1, max_length=80)
    text: str = Field(min_length=1, max_length=4000, description="纠错内容与公开证据，不写股数、成本等账户信息")


def requester(conn: sqlite3.Connection, principal: api_keys.Principal) -> str:
    """The existing web/scan identity for a persistent credential."""
    if not api_keys.is_active(conn, principal.key_id):
        raise RequestError("研究凭据无效或已撤销", 403)
    token_hash = conn.execute("SELECT token_hash FROM api_keys WHERE id=?", (principal.key_id,)).fetchone()[0]
    # PATs keep the pre-v25 digest identity so earlier requests still replay; OAuth grants hold no PAT.
    return "key:" + token_hash if token_hash else f"grant:{principal.key_id}"


def _request_key(requester: str, request_id: str) -> str:
    if not 1 <= len(request_id) <= 128:
        raise RequestError("请求编号须为 1–128 字")
    # Longer than any client ID, so a legacy lookup can never match a scoped key.
    digest = hashlib.sha512(f"{requester}\0{request_id}".encode()).hexdigest()
    return f"research:{digest}"


def _previous_request(conn, requester: str, request_id: str, *, status_only: bool = False):
    key = _request_key(requester, request_id)
    fields = "id" if status_only else "id, kind, company_key, name, request"
    # Legacy web research and feedback shared bare IDs with system-generated tasks.
    return conn.execute(
        f"SELECT {fields} FROM runs u WHERE request_id=? "
        "OR (request_id=? AND kind='research' AND request_id NOT GLOB 'batch-*' "
        "AND request_id NOT GLOB 'scan-*' AND request_id NOT GLOB 'ready:*' AND request_id NOT GLOB 'web-retry:*') "
        "ORDER BY request_id=? DESC LIMIT 1", (key, request_id, key),
    ).fetchone()


def _intent(request: str | None) -> dict:
    """What a request asked for; the server's holdings snapshot is not part of it."""
    saved = json.loads(request or "null") or {}
    saved.pop("holdings_snapshot", None)
    return saved


def run_input_mode(conn, run_id: int) -> str | None:
    row = conn.execute(f"SELECT {db.INPUT_MODE} FROM runs u WHERE u.id=?", (run_id,)).fetchone()
    return row[0] if row else None


def report_input_mode(conn, report_id: int) -> str | None:
    row = conn.execute(f"SELECT {db.INPUT_MODE} FROM reports r JOIN runs u ON u.id=r.run_id WHERE r.id=?",
                       (report_id,)).fetchone()
    return row[0] if row else None


def snapshot_summary(snapshot: dict | None) -> dict | None:
    """The frozen position in one line of fields; theses and account details stay in the stored snapshot."""
    if not snapshot:
        return None
    position = snapshot.get("position") or {}
    return {"status": snapshot["status"], "frozen_at": snapshot["frozen_at"], "reason": snapshot.get("reason"),
            **{key: position.get(key) for key in ("shares", "cost_price", "buy_date", "holding_days")},
            "weight_pct": (snapshot.get("weight") or {}).get("weight_pct"),
            "weight_reason": (snapshot.get("weight") or {}).get("reason"),
            "thesis_versions": [thesis["version"] for thesis in position.get("theses", [])],
            "monitor_evaluation_id": (snapshot.get("monitor") or {}).get("evaluation_id")}


def mode_view(request: str | None) -> dict:
    saved = json.loads(request or "null") or {}
    mode = db.input_mode(saved)
    return {"input_mode": mode,
            "holdings_snapshot": snapshot_summary(saved.get("holdings_snapshot")) if mode != "blind" else None}


def _form_query(query: str) -> str:
    return re.sub(r"\s+", "", query).upper().removesuffix(".SH").removesuffix(".SZ").removesuffix(".BJ")


def run_link(run_id: int) -> dict:
    return {"run_id": run_id, "path": f"/runs/{run_id}"}


_CAPITAL_REQUEST_RE = re.compile(r'^capital:(.+?)(?:#v([1-9][0-9]*))?:([0-9]{4}-[0-9]{2}-[0-9]{2})$')


def capital_request_id(scope: str, close_day: str, *, version: int | None = None) -> str:
    suffix = f'#v{version}' if version is not None else ''
    return f'capital:{scope}{suffix}:{close_day}'


def parse_capital_request_id(request_id: str) -> tuple[str, str, int | None] | None:
    match = _CAPITAL_REQUEST_RE.fullmatch(request_id)
    if match is None:
        return None
    scope, raw_version, close_day = match.groups()
    return scope, close_day, int(raw_version) if raw_version is not None else None


def latest_capital_task(conn: sqlite3.Connection, scope: str | None,
                        close_day: str | None = None) -> tuple[sqlite3.Row | None, str | None]:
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


def _aware_shanghai(stamp: str) -> datetime:
    parsed = datetime.fromisoformat(stamp)
    return parsed.replace(tzinfo=db.SHANGHAI) if parsed.tzinfo is None else parsed.astimezone(db.SHANGHAI)


def request_capital_decision(conn: sqlite3.Connection, principal: api_keys.Principal) -> dict:
    """Queue the bound pool once per exchange close, or append a rerun after newer ledger postings."""
    from a_share_research import capital_snapshot
    from a_share_research.account import nav
    from a_share_research.policy import account_view, registry
    from a_share_research.policy.v0 import domain

    registry._authorize(conn, principal)
    account = account_view.bound_account_id(conn)
    opened, = conn.execute('SELECT opened_at FROM account_books WHERE account_id=?', (account,)).fetchone()
    close_day = max(capital_snapshot.trading_days(opened, domain.cst_now(), nav.CloseHistory())).isoformat()
    with db.transaction(conn):
        registry._authorize(conn, principal)
        if account_view.bound_account_id(conn) != account:
            raise RequestError('取得交易日历期间账户绑定已变化，请重新发起', 409)
        scope, = conn.execute("SELECT watermark ->> '$.account_scope' FROM account_source WHERE id=1").fetchone()
        book_version, = conn.execute('SELECT version FROM account_books WHERE account_id=?', (account,)).fetchone()
        latest, _ = latest_capital_task(conn, scope, close_day)
        if latest is None:
            key = capital_request_id(scope, close_day)
            conn.execute("""INSERT INTO capital_decision_tasks(request_id,created_by,created_at,status,calls)
                            VALUES(?,?,?,'queued','[]')""",
                         (key, principal.key_id, db.now()))
        elif latest['status'] == 'failed':
            key = latest['request_id']
            conn.execute("UPDATE capital_decision_tasks SET status='queued',error=NULL WHERE id=?", (latest['id'],))
        elif latest['status'] in ('queued', 'running'):
            key = latest['request_id']
        else:
            key = latest['request_id']
            rec_id = latest['recommendation_id']
            snapshot_as_of = None
            if rec_id is not None:
                rec_row = conn.execute(
                    "SELECT snapshot ->> '$.as_of' AS as_of FROM capital_recommendations WHERE id=?",
                    (rec_id,),
                ).fetchone()
                snapshot_as_of = rec_row['as_of'] if rec_row is not None else None
            latest_batch = conn.execute(
                "SELECT created_at FROM account_batches WHERE account_id=? AND status='posted' ORDER BY id DESC LIMIT 1",
                (account,),
            ).fetchone()
            if (snapshot_as_of is not None and latest_batch is not None
                    and _aware_shanghai(latest_batch['created_at']) > _aware_shanghai(snapshot_as_of)
                    and book_version > 0):
                candidate_key = capital_request_id(scope, close_day, version=book_version)
                exists = conn.execute(
                    'SELECT 1 FROM capital_decision_tasks WHERE request_id=?', (candidate_key,),
                ).fetchone()
                if exists is None:
                    key = candidate_key
                    conn.execute("""INSERT INTO capital_decision_tasks(request_id,created_by,created_at,status,calls)
                                    VALUES(?,?,?,'queued','[]')""",
                                 (key, principal.key_id, db.now()))
        return dict(conn.execute('SELECT id AS task_id,status,recommendation_id,error FROM capital_decision_tasks '
                                 'WHERE request_id=?', (key,)).fetchone())


def request_research(conn, requester: str, request_id: str, code: str, *, question: str = "",
                     parent_report_id: int | None = None, holdings_context: bool = False,
                     independent: bool = False, form: bool = False, again: bool = False) -> dict:
    """Replay the accepted intent before consulting the directory, including browser name searches."""
    _validate_independent(independent, question=question, parent_report_id=parent_report_id,
                          holdings_context=holdings_context)
    query = _form_query(code) if form else code
    previous = _previous_request(conn, requester, request_id)
    if previous:
        saved = _intent(previous["request"])
        queries = (previous["company_key"], saved.get("company_query", previous["name"]))
        if (previous["kind"] != "research" or query not in queries or saved.get("feedback") or saved.get("events")
                or saved.get("question", "") != question.strip() or saved.get("parent_report_id") != parent_report_id
                or db.input_mode(saved) != db.input_mode({"holdings_context": holdings_context})
                or bool(saved.get("independent")) != independent):
            raise RequestError("请求编号已用于不同内容，请换一个编号", 409)
        return run_link(previous["id"])

    try:
        if form:
            company, choices = companies.resolve(query)
            if company is None:
                error = "找到多家公司，请选择一家" if choices else "没有找到这家公司，请输入 6 位代码或简称"
                return {"q": code, "error": error, "choices": choices}
        else:
            company = companies.company(code)
    except companies.SourceError as exc:
        raise RequestError(str(exc)) from exc
    except RequestException as exc:
        raise RequestError("暂时无法连接巨潮资讯，请稍后重试", 503) from exc
    name = company["zwjc"].replace(" ", "")
    if companies.FINANCIAL_NAME.search(company["zwjc"]):
        if form:
            return {"q": code, "error": f"{name}属于银行、保险、券商等金融类公司，暂不支持研究。"}
        raise RequestError("金融类公司暂不支持研究")
    if form and not again and not question.strip() and parent_report_id is None and not holdings_context and not independent:
        from a_share_research import reading
        if recent := reading.recent_report(conn, company["code"]):
            return {"q": company["code"], "recent": recent}
    run_id = submit(conn, company["code"], request_id, name=name, question=question, parent_report_id=parent_report_id,
                    holdings_context=holdings_context, independent=independent, requester=requester,
                    company_query=query if query != company["code"] else None)
    return run_link(run_id)


def request_feedback(conn, requester: str, report_id: int, request_id: str, location: str, text: str,
                     *, code: str = "", holdings_snapshot: dict | None = None) -> dict:
    feedback = {"location": location, "text": text.strip()}
    previous = _previous_request(conn, requester, request_id)
    if previous:
        saved = _intent(previous["request"])
        if (previous["kind"] != "research" or (code and previous["company_key"] != code)
                or saved.get("parent_report_id") != report_id or saved.get("feedback") != feedback):
            raise RequestError("请求编号已用于不同内容，请换一个编号", 409)
        run_id = previous["id"]
    else:
        run_id = submit(conn, code, request_id, requester=requester, parent_report_id=report_id, feedback=feedback,
                        holdings_snapshot=holdings_snapshot)
    return run_link(run_id)


def submit(conn, code: str, request_id: str, *, name: str | None = None,
           question: str = "", parent_report_id: int | None = None, feedback: dict | None = None,
           events: list[dict] | None = None, requester: str | None = None, company_query: str | None = None,
           holdings_context: bool | None = None, holdings_snapshot: dict | None = None,
           independent: bool = False) -> int:
    """Queue one research run. holdings_context=None follows the parent for feedback and is blind otherwise;
    a holdings-aware run freezes the target's position in the same write transaction unless a retry passes
    the original snapshot."""
    valid_code = stock_codes.normalize_key(code) if stock_codes.CODE_RE.fullmatch(code) else ""
    if (not valid_code and (code or parent_report_id is None)) or not 1 <= len(request_id) <= 128 or len(question) > 4000:
        raise RequestError("需要 6 位公司代码、1–128 字请求编号；问题不超过 4000 字")
    code = valid_code
    question = question.strip()
    scoped_id = _request_key(requester, request_id) if requester is not None else request_id
    if independent and question:
        if conn.execute("SELECT 1 FROM runs WHERE request_id=?", (scoped_id,)).fetchone() is not None:
            raise RequestError("请求编号已用于不同内容，请换一个编号", 409)
    _validate_independent(independent, question=question, parent_report_id=parent_report_id,
                          feedback=feedback, holdings_context=holdings_context)
    if parent_report_id is not None:
        parent = conn.execute(
            f"SELECT r.company_key, r.name, r.passed, r.body, u.status, u.kind, {db.INPUT_MODE} AS input_mode"
            " FROM reports r JOIN runs u ON u.id = r.run_id WHERE r.id = ?", (parent_report_id,),
        ).fetchone()
        if parent is None:
            raise RequestError("原报告不存在", 404)
        if not ready(parent["status"], parent["passed"]):
            raise RequestError("报告尚未就绪或状态不一致", 409)
        if parent["kind"] != "research":
            raise RequestError("诊断结果不能作为正式研究的追问或纠错基础", 409)
        code = code or parent["company_key"]
        name = name or parent["name"]
        if parent["company_key"] != code:
            raise RequestError("原报告与研究公司不一致")
        parent_aware = parent["input_mode"] == "holdings_context"
        if feedback is not None:
            if holdings_context is not None and holdings_context != parent_aware:
                raise RequestError("纠错沿用原报告的输入模式，不能切换 holdings_context", 409)
            holdings_context = parent_aware
        elif parent_aware and not holdings_context:
            raise RequestError("知仓报告不能作为盲研究的追问基础；请改用知仓模式或选择盲研究报告", 409)
        if feedback is not None:
            location, text = feedback.get("location", ""), feedback.get("text", "").strip()
            body = report_body.load(parent["body"])
            content = body if "summary" in body else body.get("facts", {})
            match = re.fullmatch(r"(answer|risks|business|financial|methods|checkpoints|prior_status)\[(\d{1,4})\]", location)
            valid = location == "summary" and bool(content.get("summary"))
            if match:
                valid = int(match[2]) < len(content.get(match[1], []))
            if not valid or not 1 <= len(text) <= 4000:
                raise RequestError("请指定报告中的有效段落位置，并提供 1–4000 字纠错说明")
            feedback = {"location": location, "text": text}
            question = f"核查原报告 {location}：{text}。判断反馈是否成立，说明证据、根因与最小改进建议。"
    elif feedback is not None:
        raise RequestError("纠错必须关联原报告")
    request = {"question": question, "parent_report_id": parent_report_id, "feedback": feedback}
    if requester is not None:
        request_id = _request_key(requester, request_id)
    if company_query is not None:
        request["company_query"] = company_query
    if events:
        # Frozen public announcement identities from the scanner; older requests keep their exact payload.
        request["events"] = events
    if holdings_context:
        # Blind requests omit the key, so their payloads stay byte-identical to earlier ones.
        request["holdings_context"] = True
    elif holdings_snapshot is not None:
        raise RequestError("盲研究不能携带持仓快照")
    if independent:
        request["independent"] = True
    # Only a freshly captured snapshot needs a write transaction around the account read.
    capture = holdings_context and holdings_snapshot is None
    with db.transaction(conn) if capture and not conn.in_transaction else nullcontext():
        created_at = db.now()
        payload = request
        if holdings_context:
            from a_share_research import overview  # account reads stay out of service import time
            previous = conn.execute("SELECT id FROM runs WHERE request_id=?", (request_id,)).fetchone()
            if previous is None:
                snapshot = (overview.holdings_snapshot(conn, code, frozen_at=created_at)
                            if capture else holdings_snapshot)
                payload = request | {"holdings_snapshot": snapshot}
        row = conn.execute(
            "INSERT INTO runs (request_id, kind, code, name, status, created_at, request)"
            " VALUES (?, 'research', ?, ?, 'queued', ?, ?) ON CONFLICT(request_id) DO NOTHING RETURNING id",
            (request_id, code, name, created_at, json.dumps(payload, ensure_ascii=False, sort_keys=True)),
        ).fetchone()
        if row:
            return row["id"]
        previous = conn.execute("SELECT id, kind, company_key, request FROM runs WHERE request_id=?",
                                (request_id,)).fetchone()
        if previous["kind"] != "research" or previous["company_key"] != code or _intent(previous["request"]) != request:
            raise RequestError("请求编号已用于不同内容，请换一个编号", 409)
        return previous["id"]


def ready(status: str, passed: int) -> bool:
    """A report is final only when its run agrees: reviewed and done, or failed."""
    return (status, passed) in (("done", 1), ("failed", 0))


def feedback_retry_payload(run) -> dict | None:
    """Only an explicitly saved, failed feedback task can retry its original question."""
    if run['kind'] != 'research' or run['status'] != 'failed':
        return None
    if run['replay_of'] is not None:
        return None
    request = json.loads(run['request'] or '{}') or {}
    parent, feedback = request.get('parent_report_id'), request.get('feedback')
    if type(parent) is not int or not isinstance(feedback, dict):
        return None
    if not all(isinstance(feedback.get(key), str) and feedback[key].strip() for key in ('location', 'text')):
        return None
    return {'parent_report_id': parent, 'feedback': feedback}


def retry_feedback(conn, run_id: int) -> int:
    """Retry a failed feedback check once; every entry point lands on the same new task."""
    run = conn.execute('SELECT kind, company_key, status, request, replay_of FROM runs WHERE id=?', (run_id,)).fetchone()
    if run is None:
        raise RequestError('核查任务不存在', 404)
    if feedback_retry_payload(run) is None:
        raise RequestError('仅支持重试已失败且保留完整原反馈的核查任务', 409)
    return retry_run(conn, run_id)


def retry_view(run) -> dict:
    """What the retry button says; a batch stays linked to the failed run, so its retry stands alone."""
    if run['kind'] == 'price':
        label = '重试价格参考'
    else:
        label = '重试原研究问题' if (json.loads(run['request'] or '{}') or {}).get('question') else '重新运行这次研究'
    note = '重试会新建独立任务，结果不回填本批次，该候选在批次中仍显示失败、不可选；调用上限按普通研究计算。'
    return {'label': label, 'note': note if run['batch_id'] is not None else None}


def retry_run(conn, run_id: int) -> int:
    """Retry the saved task once, even across refreshed pages or concurrent clicks."""
    run = conn.execute('SELECT kind, code, company_key, name, status, replay_of, request FROM runs WHERE id=?',
                       (run_id,)).fetchone()
    if run is None:
        raise RequestError('任务不存在', 404)
    if run['status'] != 'failed' or run['replay_of'] is not None or run['kind'] not in ('research', 'price'):
        raise RequestError('仅支持重试已失败的研究或价格参考', 409)
    key = f'web-retry:{run_id}'
    with db.transaction(conn):
        previous = conn.execute('SELECT id, kind, code, company_key FROM runs WHERE request_id=?', (key,)).fetchone()
        if run['kind'] == 'price':
            if previous and (previous['kind'] != 'price' or previous['code'] != run['code']):
                raise RequestError('重试编号已用于不同任务', 409)
            return submit_price(conn, run['code'], key)
        if previous is not None:
            # The retry key is owned by run_id, so an existing research retry is this task's receipt even when
            # another version serialized its request differently (e.g. independent before and after contract 25).
            if previous['kind'] != 'research' or previous['company_key'] != run['company_key']:
                raise RequestError('重试编号已用于不同任务', 409)
            conn.execute('UPDATE scan_events SET run_id=? WHERE run_id=?', (previous['id'], run_id))
            return previous['id']
        payload = json.loads(run['request'] or '{}') or {}
        retried = submit(conn, run['code'], key, name=run['name'], question=payload.get('question') or '',
                         parent_report_id=payload.get('parent_report_id'), feedback=payload.get('feedback'),
                         events=payload.get('events'),
                         holdings_context=None if payload.get('feedback') else payload.get('holdings_context') is True,
                         holdings_snapshot=payload.get('holdings_snapshot'),
                         independent=payload.get('independent') is True)
        # Scan events follow the retry, so their pending state tracks the task that can still finish.
        conn.execute('UPDATE scan_events SET run_id=? WHERE run_id=?', (retried, run_id))
        return retried


def _table_periods(body: dict) -> list[str]:
    rows = body.get("table")
    return sorted({p for row in (rows if isinstance(rows, list) else [])
                   if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"].startswith("T.")
                   and isinstance(row.get("values"), dict) for p in row["values"] if isinstance(p, str)})


def report_view(conn: sqlite3.Connection, report_id: int, *, compact: bool = False) -> dict:
    # One SELECT gives a consistent task/report snapshot while a worker is saving a result.
    row = conn.execute(
        "SELECT r.id, r.run_id, r.code, r.name, r.created_at, r.period, r.passed, r.body,"
        " u.kind AS purpose, u.status, u.error, u.identity, u.material, u.request,"
        " (SELECT json_group_array(identity) FROM calls WHERE run_id = r.run_id) AS call_identities FROM reports r"
        " JOIN runs u ON u.id = r.run_id WHERE r.id = ?", (report_id,),
    ).fetchone()
    if row is None:
        raise RequestError("报告不存在", 404)
    if not ready(row["status"], row["passed"]):
        raise RequestError("报告尚未就绪或状态不一致", 409)
    body = report_body.load(row["body"])
    if "review_audit" in body:
        body["review_audit"] = audit_view(body["review_audit"])
    material = json.loads(row["material"] or "null")
    data = material["data"] if material else {}
    extra = data.get("extra", {})
    evidence = {"table": body.get("table", []),
                "market_date": body.get("market_date"), "material_sha256": body.get("material_sha256"),
                "methods_used": extra.get("methods_used", [])}
    source_view = report_source_view(body, data)
    evidence["sources"] = projection(source_view["sources"], catalog=True, raw=True)
    evidence["source_error"] = source_view["error"]
    result = {"version": VERSION, "id": row["id"], "run_id": row["run_id"], "code": row["code"],
            "name": row["name"], "created_at": row["created_at"], "status": row["status"],
            "passed": bool(row["passed"]), "error": row["error"],
            "question": (json.loads(row["request"] or "{}") or {}).get("question", ""),
            **mode_view(row["request"]),
            "report": body if row["passed"] else {key: body.get(key, default) for key, default in
                                                   zip(report_body.FAILED_FIELDS, ({}, None, []))} |
                                                   ({'producer': body['producer']} if 'producer' in body else {}),
            "purpose": row["purpose"], "evidence": evidence, "identity": json.loads(row["identity"] or "null"),
            "model_calls": [{key: identity[key] for key in
                             ("requested", "actual", "pi_version", "node_version", "model_source", "extension",
                              "request_parameters", "parameters", "stop_reason", "prompt_sha256",
                              "profile_sha256", "code_commit") if key in identity}
                            if (identity := json.loads(value or "null")) else None
                            for value in json.loads(row["call_identities"])],
            "coverage": {"periods": _table_periods(body),
                         "missing": body.get("gaps", extra.get("gaps", [])),
                         "announcement_searches": extra.get("announcement_searches", []),
                         "limits": "覆盖已读取的披露和财务数据；公告检索范围单独列出，历史结果不自动刷新。"}}
    result["diagnostics"] = diagnostics(row["status"], body, gaps=extra.get("gaps"),
                                        announcement_searches=extra.get("announcement_searches"))
    if not compact:
        return result  # Keep the original full evidence wire contract.
    result["view"] = "compact"
    result["report"] = ({key: body[key] for key in
                         report_body.COMPACT_FIELDS if key in body} if row["passed"] else result["report"])
    result["evidence"] = {"market_date": evidence["market_date"],
                          "material_sha256": evidence["material_sha256"],
                          "source_error": evidence["source_error"],
                          "sources": {key: {"document": source["document"],
                                              "pages_available": source["read_pages"], "state": source["state"]}
                                      for key, source in evidence["sources"].items()}}
    result.pop("identity")
    result.pop("model_calls")
    result["budget"] = run_budget(conn, row["run_id"])
    result["continuation"] = continuation(conn, row, body, extra)
    return result


def card_checks(conn: sqlite3.Connection, report_id: int) -> list[dict]:
    """Public effective disclosure checks; storage identities stay internal."""
    from a_share_research import disclosure_checks, scans

    fields = ('ref', 'kind', 'metric', 'period', 'source', 'announced',
              'observed', 'outcome', 'direction', 'reason')
    return [{key: check[key] for key in fields}
            for check in disclosure_checks.latest(scans.stored_checks(conn, report_id))]


# Resolve the winning row before projecting JSON, even when several reports match.
# Cards, scan reviews and entry decisions read blind research only; holdings-aware reports sit beside them.
LATEST_FORMAL_REPORT_ID = (
    "SELECT r.id FROM reports r JOIN runs u ON u.id=r.run_id "
    f"WHERE r.company_key=? AND {db.BLIND_FORMAL_REPORT} ORDER BY r.created_at DESC,r.id DESC LIMIT 1"
)


def company_card(conn: sqlite3.Connection, code: str, *, scan_id: int | None = None, history=None, reviews=None) -> dict:
    """A2 read-only projection of the latest reviewed, non-feedback blind company research."""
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
        summary["boundary"] = stances.on_boundary(calc)
        summary["flip_distance"] = stances.flip_distance(calc)
    from a_share_research import scans, valuation
    history = history or scans.ScanHistory(conn, scan_id)
    if reviews is None:
        reviews = scans.event_reviews(conn, code)
    pending = [e for e in reviews if e['review']['state'] not in scans.RESOLVED]
    failure = history.announcements.get(code)
    if failure:
        pending.append(failure)
    current = history.close(code)
    current['valuation'] = (valuation.at(calc, current['last_close'], current['last_close_date'])
                            if current['last_close'] is not None else None)
    if current['valuation'] is not None:
        current['valuation']['boundary'] = stances.on_boundary(current['valuation'])
        rolled = current['valuation']
        # at() omits frozen inputs; restore them using its unchanged-share-count price basis.
        rolled['flip_distance'] = stances.flip_distance({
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


def verified_research_account(conn: sqlite3.Connection, *, verify_evidence: bool = True) -> str:
    """Resolve the account in the caller's snapshot with the source checks used for research."""
    from a_share_research.account.mirror import target_directory
    from a_share_research.policy import monitor, registry

    try:
        source, _ = monitor._source(conn, target_directory(conn), require_v0_projection=False,
                                    verify_evidence=verify_evidence)
    except registry.PolicyError as exc:
        raise RequestError(str(exc), exc.status) from exc
    return source['watermark']['account_id']


def research_untradable_boards(conn: sqlite3.Connection) -> list[str]:
    """Research uses the permissions from the verified, installed policy."""
    from a_share_research.policy import registry

    try:
        _, manifest = registry._active_policy(conn)
    except registry.PolicyError as exc:
        raise RequestError(str(exc), exc.status) from exc
    return manifest['parameters'].get('untradable_boards', [])


def company_cards(conn: sqlite3.Connection, *, holdings: bool = False, verify_evidence: bool = True) -> dict:
    """Read subscribed cards, adding verified holdings and blind cards for the policy monitor."""
    with nullcontext() if conn.in_transaction else db.transaction(conn, immediate=False):
        return _company_cards(conn, holdings, verify_evidence=verify_evidence)


def _company_cards(conn, holdings, *, verify_evidence: bool):
    from a_share_research import scans

    scope = {s['code']: s['origin'] for s in scans.subscription_scope(conn).values()}
    result = {'version': VERSION}
    if holdings:
        from a_share_research.policy import account_view, registry
        from a_share_research.policy.v0.domain import BENCHMARK

        try:
            holding_codes = account_view.current_holding_codes(conn, verify_evidence=verify_evidence)
        except (registry.PolicyError, sqlite3.Error, OSError) as exc:
            logging.getLogger(__name__).warning('Could not verify holdings for policy research cards: %s', exc)
            result['holdings_available'] = False
        else:
            result['holdings_available'] = True
            for code in holding_codes:
                key = stock_codes.normalize_key(code)
                if key != BENCHMARK:
                    scope.setdefault(key, 'external')
            for code in scans.blind_card_codes(conn):
                scope.setdefault(code, 'card')
    cards, missing = [], []
    history = scans.ScanHistory(conn) if scope else None
    for code, origin in scope.items():
        card = scans.card_or_none(conn, code, history=history)
        if card is None:
            missing.append({'code': code, 'origin': origin})
        else:
            cards.append(card | {'origin': origin})
    return result | {'cards': cards, 'missing': missing}


def run_budget(conn, run_id: int | None = None) -> dict:
    default_limit = model_profile.PROFILE.limits.model_calls
    if run_id is not None:
        limit, profile, count = conn.execute(
            "SELECT json_extract(r.identity, '$.effective_model_call_limit'), "
            "json_extract(r.identity, '$.profile_sha256'), count(c.id) "
            "FROM runs r LEFT JOIN calls c ON c.run_id = r.id WHERE r.id = ?", (run_id,),
        ).fetchone()
    else:
        limit, count = default_limit, None
        try:
            profile = model_profile.load_active().sha256
        except (OSError, ValueError) as exc:
            logging.getLogger(__name__).warning("读取生效模型配置失败，预算摘要标为配置无效：%s", exc)
            profile = "配置无效"
    return {"model_call_limit": limit if limit is not None else default_limit,
            "profile_sha256": profile or "未记录", "model_calls_recorded": count, "run_id": run_id,
            "scope": "run" if run_id is not None else "configuration",
            "limit_kind": "loop_guard_not_money_cap", "cost": None, "cost_status": "unavailable",
            "automatic_paid_restart": False,
            "note": "调用上限不是金额预算；无法据调用次数推算账单。失败后不自动创建新任务。"}


def diagnostics(status: str, body: dict, *, gaps: list | None = None,
                announcement_searches: list | None = None, report_available: bool = True) -> dict:
    problems = body.get("problems", [i for i in (body.get("review_audit") or {}).get("issues", [])
                                     if i.get("status") == "unresolved"])
    problems = [issue_view(i) for i in problems if isinstance(i, dict)]
    missing = body.get("gaps", gaps or [])
    gaps_basis = "report" if "gaps" in body else "material_snapshot" if gaps is not None else "unavailable"
    next_step = "历史报告不自动刷新；追问先核查是否有新披露。"
    if status in {"queued", "running"}:
        next_step = "任务处理中；按原任务编号间隔查询，不重新提交。"
    elif status == "failed":
        next_step = ("先查看 error、具体核查问题与已取证材料，缩小到一个关键缺口；继续研究须另行确认，不自动重跑。"
                     if report_available else "尚未形成报告；先查看 error 与 diagnostics.gaps，缩小到一个关键缺口；继续研究须另行确认，不自动重跑。")
    return {"status": "passed" if status == "done" else "review_failed" if status == "failed" and problems else status,
            "problems": problems, "issue_states": legacy_issue_view(problems),
            "failure": body.get("failure"), "review_audit": audit_view(body.get("review_audit")),
            "review_binding": binding_view(body.get("review_binding")),
            "stop_reasons": body.get("stop_reasons", []), "gaps": missing, "gaps_basis": gaps_basis, "next_step": next_step,
            "announcement_searches": body.get("announcement_searches", announcement_searches or []),
            "limits": "缺口与预算提示仅反映本次运行状态。"}


def continuation(conn, row, body: dict, extra: dict) -> dict:
    from a_share_research import reading

    compared = reading.comparison(conn, row)
    parent = compared.get("old", {})
    previous = report_body.load(parent["body"]) if parent else {}
    baseline_status = compared["baseline_status"]
    changes = {key: compared[key] for key in ("diff", "excluded", "missing", "reason") if key in compared}
    if not row["passed"] or baseline_status != "ready":
        changes.pop("diff", None)
        changes.setdefault("reason", "至少一份报告未通过核查，不形成已核查报告差值。")
    documents = [source["document"] for source in extra.get("sources", {}).values()]
    documents += [body.get("document") or {}]
    return {"parent_report_id": compared["parent_report_id"],
            "baseline_status": baseline_status,
            "baseline": {"generated_at": parent.get("created_at"),
                         "financial_period": max([parent.get("period") or "", *_table_periods(previous)]) or None,
                         "market_date": previous.get("market_date"),
                         "document": previous.get("document"),
                         "announcement_searches": previous.get("announcement_searches", []),
                         "status": parent.get("status"), "passed": bool(parent["passed"]) if parent else None},
            "previous_checkpoints": previous.get("checkpoints", []) if baseline_status == "ready" else [],
            "previous_checkpoints_basis": "agenda_to_recheck_not_current_facts",
            "previous_risks": previous.get("risks", []) if baseline_status == "ready" else [],
            "current_checkpoints": body.get("checkpoints", []) if row["passed"] else [],
            "table_changes": changes,
            "generated_at": row["created_at"], "financial_period": max([row["period"], *_table_periods(body)]),
            "market_date": body.get("market_date"),
            "disclosures": [{key: doc.get(key) for key in ("title", "period", "announced", "url")}
                            for doc in documents if doc],
            "announcement_searches": extra.get("announcement_searches", []),
            "freshness_status": "historical_not_live_checked",
            "limits": "仅对比已存表格变化；观察条件须重新取证。"}


def run_view(conn, *, run_id: int | None = None, request_id: str | None = None) -> dict:
    if request_id is not None and not 1 <= len(request_id) <= 128:
        raise RequestError("请求编号须为 1–128 字")
    field, value = ("request_id", request_id) if request_id is not None else ("id", run_id)
    row = conn.execute("SELECT u.id, u.kind, u.code, u.name, u.status, u.step, u.error, u.created_at, u.finished_at,"
                       " u.material, u.identity, u.request, r.id AS report_id, r.body AS report_body FROM runs u LEFT JOIN reports r ON r.run_id = u.id"
                       f" WHERE u.{field} = ? AND u.kind IN ('research', 'diagnostic')", (value,)).fetchone()
    if row is None:
        raise RequestError("研究任务不存在；未找到不代表原提交确定失败，请勿换编号重复提交", 404)
    body = report_body.load(row["report_body"]) if row["report_body"] else {}
    material = (json.loads(row["material"]) or {}) if row["material"] else {}
    extra = material.get("data", {}).get("extra", {})
    metadata = json.loads(row["identity"] or "{}") or {}
    for key in ("failure", "review_audit", "stop_reasons"):
        if key not in body and key in metadata | extra:
            body[key] = (extra | metadata)[key]
    public = {key: row[key] for key in row.keys() if key not in {"report_body", "material", "identity", "request"}}
    return {"version": VERSION, **public, **mode_view(row["request"]),
            "budget": run_budget(conn, row["id"]),
            "diagnostics": diagnostics(row["status"], body, gaps=extra.get("gaps"),
                                       announcement_searches=extra.get("announcement_searches"),
                                       report_available=row["report_id"] is not None)}


def run_summary(conn, run_id: int, *, include_gaps: bool = False) -> dict:
    from a_share_research import reading
    row = reading.api_run(conn, run_id, include_gaps=include_gaps)
    if row is None:
        raise RequestError("任务不存在", 404)
    result = {"version": VERSION, **dict(row),
              **mode_view(conn.execute("SELECT request FROM runs WHERE id=?", (run_id,)).fetchone()[0])}
    if include_gaps:
        gaps = json.loads(result["gaps"] or "[]")
        result["gaps"] = ([row["error"]] if row["error"] else []) + gaps
    return result


def research_status(conn, *, requester: str | None = None, request_id: str | None = None,
                    run_id: int | None = None, compact: bool = True) -> dict:
    from a_share_research import reading
    if (run_id is None) == (request_id is None):
        raise RequestError("run_id 与 request_id 须提供且仅提供一个")
    with nullcontext() if conn.in_transaction else db.transaction(conn, immediate=False):
        if request_id is not None:
            previous = _previous_request(conn, requester, request_id, status_only=True)
            if previous is None:
                raise RequestError("研究任务不存在；未找到不代表原提交确定失败，请勿换编号重复提交", 404)
            run_id = previous["id"]
        kind = conn.execute("SELECT kind FROM runs WHERE id=?", (run_id,)).fetchone()
        if kind is None or kind[0] not in ("research", "diagnostic", "price"):
            raise RequestError("研究任务不存在", 404)
        if kind[0] != "price" and not compact:
            view = run_view(conn, run_id=run_id)
        else:
            view = run_summary(conn, run_id, include_gaps=True)
        if kind[0] == "price":
            row = conn.execute("SELECT body FROM prices WHERE run_id=?", (run_id,)).fetchone()
            view["price"] = json.loads(row["body"]) if row else None
        if view["status"] == "queued":
            view["queue_ahead"] = reading.queue_ahead(conn, run_id)[0]
            view["queue_blockers"] = reading.queue_blockers(conn, kind[0])
        return view


def create_batch(conn, request_id: str, *, created_at: str | None = None,
                 principal: api_keys.Principal | None = None) -> int:
    """Queue one live batch per Shanghai calendar year, freezing the screening rule at admission."""
    if principal is not None and not api_keys.is_active(conn, principal.key_id):
        raise RequestError("研究凭据无效或已撤销", 403)
    created_at = created_at or db.now()
    year = datetime.fromisoformat(created_at).astimezone(db.SHANGHAI).strftime("%Y")
    row = conn.execute(
        "INSERT INTO batches (request_id, status, created_at, rule) SELECT ?, 'queued', ?, ?"
        " WHERE NOT EXISTS (SELECT 1 FROM batches WHERE strftime('%Y', created_at, '+8 hours') = ? AND status != 'failed')"
        " ON CONFLICT(request_id) DO NOTHING RETURNING id",
        (request_id, created_at, json.dumps(batches.NEW_RULE, ensure_ascii=False), year),
    ).fetchone()
    if row:
        return row["id"]
    existing = conn.execute("SELECT id FROM batches WHERE request_id = ?", (request_id,)).fetchone()
    if existing:
        return existing["id"]
    raise RequestError("本年度已有未失败批次", 409)


def research_search(conn, q: str, *, code: str | None = None, section: str | None = None,
                    history: bool = False, page: int = 1, library: bool = False, whole_library: bool = False) -> dict:
    """Search saved research. The library view also recognizes company names and codes."""
    from urllib.parse import urlencode
    from a_share_research import reading

    if code is not None and not stock_codes.KEY_RE.fullmatch(code):
        raise RequestError("公司代码必须为六位数字")
    matched_companies = []
    if library and code is None and section is None:
        found = reading.library_results(conn, q.strip(), history=history, whole_library=whole_library, page=page)
        if found["error"]:
            raise RequestError(found["error"])
        for row in found["companies"]:
            matched_companies.append({key: row[key] for key in ("code", "name", "created_at", "coverage", "verdict", "passed")} |
                                     {"report_id": row["id"], "path": f"/stock/{row['code']}"})
        items, more = found["hits"], found["more"]
    else:
        items, more = reading.search_items(conn, q, code=code, section=section, history=history, page=page)
    result = {"version": VERSION, "page": page, "more": more}
    if not library:
        return result | {"items": items}

    hits = []
    for hit in items:
        text = hit["text"]
        item = {key: hit[key] for key in ("report_id", "code", "name", "created_at", "period", "location")}
        item.update(excerpt=text[:200] + ("…" if len(text) > 200 else ""),
                    path=reading.item_link(hit["report_id"], hit["location"]))
        latest = hit.get("latest")
        if latest and latest["id"] != hit["report_id"]:
            item.update(latest_report_id=latest["id"], latest_passed=bool(latest["passed"]))
        hits.append(item)
    result |= {"companies": matched_companies, "items": hits, "queried_at": db.now(),
               "status": "found" if matched_companies or hits else "empty",
               "gaps": [] if matched_companies or hits else ["本页没有匹配的已有研究"]}
    if code is None and section is None:
        # The library page has no company or section filter, so a filtered list keeps only its item links.
        params = ({"q": q, "page": page} | ({"history": "true"} if history else {})
                  | ({"scope": "all"} if whole_library else {}))
        result["path"] = "/research-library?" + urlencode(params)
    return result


def _annual_admission_day(year: str, stamp: str) -> date:
    day = datetime.fromisoformat(stamp).astimezone(db.SHANGHAI).date()
    if day.strftime("%Y") != year:
        raise RequestError("仅限上海当前年度，不补跑历史年份", 409)
    return day


def _annual_window(year: int) -> tuple[date, date]:
    from a_share_research.account.ledger import LedgerError
    from a_share_research.account.nav import CloseHistory

    try:
        sessions = sorted(CloseHistory().trading_days(date(year, 5, 1), date(year, 5, 31)))
    except LedgerError as exc:
        raise RequestError(str(exc), exc.status) from exc
    if len(sessions) < 3:
        raise RequestError(f"交易日历缺少 {year} 年 5 月的第三个交易日，请稍后重试", 503)
    return sessions[2], date(year, 11, 30)


def annual_batch(conn, year: str, *, submit: bool = False, principal: api_keys.Principal | None = None) -> dict:
    """Return annual status, optionally admitting a batch if the year has no live one."""
    if not re.fullmatch(r"[0-9]{4}", year):
        raise RequestError("年份须为 YYYY", 422)
    query = """SELECT id, status, error, created_at, frozen_at, as_of, q20, s10,
                      json_extract(universe, '$.research_gaps') AS research_gaps FROM batches
               WHERE strftime('%Y', created_at, '+8 hours') = ?"""
    query += " ORDER BY status = 'failed', id DESC LIMIT 1" if submit else " ORDER BY id DESC LIMIT 1"
    day = _annual_admission_day(year, db.now()) if submit else None
    row = conn.execute(query, (year,)).fetchone()
    created = False
    if day is not None and 5 <= day.month <= 11 and (row is None or row["status"] == "failed"):
        first, last = _annual_window(day.year)
        if first <= day <= last:
            # Calendar collection can race a manual admission or the end of the window.
            with db.transaction(conn):
                stamp = db.now()
                day = _annual_admission_day(year, stamp)
                row = conn.execute(query, (year,)).fetchone()
                if first <= day <= last and (row is None or row["status"] == "failed"):
                    request_id = f"annual:{year}" if row is None else f"annual:{year}:{row['id']}"
                    create_batch(conn, request_id, created_at=stamp, principal=principal)
                    row = conn.execute(query, (year,)).fetchone()
                    created = True
    summary = dict(row) if row else None
    if summary is not None:
        summary["research_gaps"] = json.loads(row["research_gaps"] or "[]")
        for key in ("q20", "s10"):
            if row[key] is not None:
                summary[key] = [member["code"] for member in json.loads(row[key])]
    return {"version": VERSION, "year": year, "created": created, "batch": summary}


def submit_price(conn, code: str, request_id: str) -> int:
    if not request_id or not request_id.strip():
        raise RequestError("价格参考请求编号不能为空", 400)
    try:
        key = stock_codes.normalize_key(code)
    except ValueError as exc:
        raise RequestError("需要6位数字或带合法交易所后缀的股票代码", 400) from exc
    report = conn.execute(
        "SELECT code, name FROM reports WHERE company_key = ? ORDER BY id DESC LIMIT 1",
        (key,),
    ).fetchone()
    if report is None:
        raise RequestError("请先研究这家公司。", 404)
    run_code = report["code"] if "." in report["code"] else stock_codes.infer_ts_code(code)
    return db.create_run(conn, run_code, request_id, kind="price", name=report["name"])


def request_price(conn, requester: str, request_id: str, code: str) -> dict:
    """Queue a price reference under the caller's own request ID; a replay returns the accepted task."""
    try:
        key = stock_codes.normalize_key(code)
    except ValueError as exc:
        raise RequestError("需要6位数字或带合法交易所后缀的股票代码", 400) from exc
    if not request_id.strip():
        raise RequestError("价格参考请求编号不能为空", 400)
    with db.transaction(conn):
        previous = _previous_request(conn, requester, request_id)
        if previous:
            if previous["kind"] != "price" or previous["company_key"] != key:
                raise RequestError("请求编号已用于不同内容，请换一个编号", 409)
            return run_link(previous["id"])
        return run_link(submit_price(conn, code, _request_key(requester, request_id)))


def request_batch(conn, requester: str, request_id: str, *, principal: api_keys.Principal | None = None) -> int:
    """Owner admission of this year's batch, allowed again after a failed one; replays by caller-scoped ID."""
    if not request_id.strip():
        raise RequestError("初筛请求编号不能为空", 400)
    key = _request_key(requester, request_id)
    day = datetime.fromisoformat(db.now()).astimezone(db.SHANGHAI).date()
    previous = conn.execute(
        "SELECT id, request_id FROM batches WHERE request_id=? OR "
        "(strftime('%Y', created_at, '+8 hours')=? AND status!='failed') ORDER BY request_id=? DESC LIMIT 1",
        (key, str(day.year), key),
    ).fetchone()
    if previous:
        if previous["request_id"] == key:
            return previous["id"]
        raise RequestError("本年度已有未失败批次", 409)
    if day.month == 12:
        raise RequestError("本年度受理已结束，请在下一年 4 月 30 日后的第三个交易日起提交", 409)
    first, last = _annual_window(day.year)
    with db.transaction(conn):
        stamp = db.now()
        day = _annual_admission_day(str(day.year), stamp)
        if not first <= day <= last:
            raise RequestError(f"本年度受理日期为 {first} 至 {last}（上海时间），请在窗口内提交", 409)
        return create_batch(conn, key, created_at=stamp, principal=principal)
