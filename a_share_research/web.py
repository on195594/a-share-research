"""Owner web pages, OAuth authorization and the public MCP endpoint."""

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import uuid
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import Annotated, Self, get_args
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, FastAPI, Form, Request, Query
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.encoders import jsonable_encoder
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from a_share_research import report as report_body
from a_share_research import charts, db, facts, batches, companies as company_data, service, reading
from a_share_research import api_keys, oauth, oauth_store, template_filters
# Policy views pull in pandas and most of the package: load them at startup, not inside the first page request.
from a_share_research import candidates, daily_review, model_profile, overview, portfolio_analysis, research_queries, scans
from a_share_research.account import LedgerError, ledger
from a_share_research.account.nav import cumulative_returns
from a_share_research.policy import registry as policies
from a_share_research.policy.presentation import owner_view
from a_share_research.research_tools import method_cards, method_cards_dir
from a_share_research.tools.registry import TOOLS, authorize_tool
from a_share_research.core import stock_codes
from a_share_research.core.market_data import ProviderTransportError
from a_share_research import web_account, web_auth
from a_share_research.web_auth import login_required
from a_share_research.tools import Context, ToolError
from a_share_research.tools.control import Gate
from a_share_research.tools.remote_mcp import mcp_router
from a_share_research.evidence import report_source_view, citation_link

HERE = Path(__file__).parent
STEPS = {"gather": "取资料", "author": "取证与撰写", "check": "核查引文", "review": "独立复核",
         "resumed": "恢复运行", "explore": "补读披露与计算", "compose": "撰写报告", "repair": "按复核意见修改"}
@dataclass(frozen=True)
class Settings:
    base_url: str
    session_secret: str
    dev_login: bool
    github_client_id: str
    github_client_secret: str
    github_user_id: str

    @classmethod
    def from_env(cls) -> Self:
        base_url = os.environ.get("PUBLIC_BASE_URL", "")
        try:
            url = urlsplit(base_url)
            # Accessing port also validates its syntax and range.
            _ = url.port
            valid = (url.scheme in ("http", "https") and url.hostname and url.username is None
                     and url.path in ("", "/") and "?" not in base_url and "#" not in base_url)
        except ValueError:
            valid = False
        if not valid:
            raise SystemExit("PUBLIC_BASE_URL must be an absolute http(s) origin")
        settings = cls(
            base_url=base_url.rstrip("/"),
            session_secret=os.environ.get("SESSION_SECRET", ""),
            dev_login=os.environ.get("DEV_LOGIN") == "1",
            github_client_id=os.environ.get("GITHUB_CLIENT_ID", ""),
            github_client_secret=os.environ.get("GITHUB_CLIENT_SECRET", ""),
            github_user_id=os.environ.get("GITHUB_USER_ID", ""),
        )
        if len(settings.session_secret) < 32:
            raise SystemExit("SESSION_SECRET must be at least 32 characters")
        if settings.dev_login and url.hostname not in ("127.0.0.1", "localhost"):
            raise SystemExit("DEV_LOGIN is only allowed on a loopback PUBLIC_BASE_URL")
        if not settings.dev_login and not (
            settings.github_client_id and settings.github_client_secret and settings.github_user_id.isdigit()
        ):
            raise SystemExit("GitHub OAuth settings are required")
        return settings

    @property
    def secure(self) -> bool:
        return urlsplit(self.base_url).scheme == "https"


def _open_web_database(path: Path, *, read_only=False, timeout=30) -> sqlite3.Connection:
    connection = db.open(path, read_only=read_only, timeout=timeout)
    try:
        api_keys.assert_no_active_research_keys(connection)
    except (sqlite3.Error, RuntimeError):
        connection.close()
        raise
    return connection


class ThreadLocalConnectionProxy:
    """Forward connection access to one SQLite connection per calling thread."""

    def __init__(self, path: Path | None = None):
        self._path = path or db.DATA / "app.db"
        self._local = threading.local()

    def __getattr__(self, name):
        connection = getattr(self._local, "conn", None)
        if connection is None:
            connection = self._local.conn = _open_web_database(self._path)
        return getattr(connection, name)


settings = Settings.from_env()
pages = APIRouter()
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.filters.update(template_filters.FILTERS)
# Busts browser caches of the stylesheet and script on each deploy that changes them.
ASSET_VERSION = hashlib.sha256(b"".join(path.read_bytes() for path in sorted((HERE / "static").iterdir())
                                        if path.suffix in (".js", ".css"))).hexdigest()[:12]
templates.env.globals.update(asset_version=ASSET_VERSION, funnel_chart=charts.funnel, citation_link=citation_link,
                             report_source_view=report_source_view,
                             batch_status_labels=batches.STATUS_LABELS)
conn = ThreadLocalConnectionProxy()


def _page_conn(request: Request | None):
    if request is not None and (instance := request.scope.get("app")) and instance.state.page_conn is not None:
        return instance.state.page_conn
    return conn


def _page_settings(request: Request | None):
    if request is not None and (instance := request.scope.get("app")) and instance.state.settings is not None:
        return instance.state.settings
    return settings


def render(request: Request, name: str, session: str | None, status: int = 200, **context) -> HTMLResponse:
    context |= {"csrf": csrf_token(session, request) if session else "", "steps": STEPS}
    return templates.TemplateResponse(request, name, context, status_code=status)


def not_found(request: Request, session: str | None, text: str = "这个页面不存在，可能链接有误。") -> HTMLResponse:
    return message(request, session, "没有找到", text, 404)


def _models_path(request: Request) -> Path:
    instance = request.scope.get("app")
    database = getattr(instance.state, "database", None) if instance is not None else None
    return Path(database).parent / "models.json" if database is not None else model_profile.override_path()


def connections_page(request: Request, session: str, status: int = 200, **fields):
    conn = _page_conn(request)
    settings = _page_settings(request)
    device = auth.active_device(request)
    device_until = datetime.fromtimestamp(device["expires_at"], db.SHANGHAI).strftime("%Y-%m-%d %H:%M") if device else ""
    defaults = model_profile.PROFILE
    revision = None
    try:
        raw = model_profile.read_override(_models_path(request))
        revision = model_profile.override_revision(raw)
        active = model_profile.resolve_override(raw)
        current, override = active.profile, active.override_used
    except (OSError, ValueError):
        current, override = defaults, True
        fields.setdefault("model_error", "当前 models.json 无效，请核对配置文件或全部恢复默认。")
    pending = fields.pop("pending_profile", None)
    edited = pending if fields.pop("pending_revision", None) == revision and pending else current
    label = edited.stage_model("announcement_label")
    generators = (*defaults.roles.values(), *edited.roles.values())
    classifiers = (*defaults.classifiers.values(), *edited.classifiers.values())
    return render(request, "connections.html", session, status, account=overview.account_source(conn), clients=oauth_store.clients(conn),
                  grants=oauth_store.mcp_grants(conn), resource=settings.base_url + "/mcp",
                  device_until=device_until, active_profile=current, models_revision=revision,
                  roles=edited.roles, defaults=defaults.roles, announcement_label=label,
                  announcement_label_overridden=edited.announcement_label_overridden,
                  classifiers=edited.classifiers, default_classifiers=defaults.classifiers, override=override,
                  candidates=sorted({m.model for m in generators}),
                  classifier_candidates=sorted({m.model for m in classifiers}),
                  providers=sorted({m.provider for m in (*generators, *classifiers)}),
                  reasoning_levels=get_args(model_profile.Reasoning), **fields)


@pages.get("/connections")
def connections(request: Request):
    session = current_session(request)
    return connections_page(request, session) if session else login_required()


def _model_edits(form, current) -> bytes | None:
    """Merge only submitted purposes. A revoke button always edits just its named purpose."""
    roles = {role: current.roles[role] for role in model_profile.ROLES}
    label = current.roles.get("announcement_label")
    classifiers = dict(current.classifiers)
    revoke = form.get("revoke")
    if revoke:
        if revoke in roles:
            roles[revoke] = model_profile.PROFILE.roles[revoke]
        elif revoke == "announcement_label":
            label = None
        elif revoke in {f"classifier:{key}" for key in classifiers}:
            purpose = revoke.split(":")[1]
            classifiers[purpose] = model_profile.PROFILE.classifiers[purpose]
        else:
            raise ValueError("未知撤销目标")
    else:
        def read(prefix, cls):
            keys = {f"{prefix}_{key}": key for key in cls.model_fields}
            values = {key: str(form[k]).strip() for k, key in keys.items() if k in form}
            if "max_tokens" in values:
                return cls.model_validate(values | {"max_tokens": int(values["max_tokens"])})
            return cls.model_validate(values)

        submitted = set(form) - {"csrf", "models_revision", "action", "purpose"}
        allowed = {f"{role}_{key}" for role in (*roles, "announcement_label") for key in model_profile.Model.model_fields}
        allowed.update(f"classifier_{p}_{key}" for p in classifiers for key in model_profile.ClassifierModel.model_fields)
        if not submitted or submitted - allowed - {"announcement_label_mode"}:
            raise ValueError("请只提交对应模型类型支持的字段")
        for role in roles:
            if any(k.startswith(role + "_") for k in submitted):
                roles[role] = read(role, model_profile.Model)
        for purpose in classifiers:
            prefix = f"classifier_{purpose}"
            if any(k.startswith(prefix + "_") for k in submitted):
                classifiers[purpose] = read(prefix, model_profile.ClassifierModel)
        if any(k.startswith("announcement_label_") for k in submitted):
            mode = form.get("announcement_label_mode", "custom")
            if mode not in ("follow", "custom"):
                raise ValueError("未知公告标注选模方式")
            label = read("announcement_label", model_profile.Model) if mode == "custom" else None
    return model_profile.encode_override(roles=roles, announcement_label=label, classifiers=classifiers)


@pages.post("/connections/models")
async def save_models(request: Request):
    form = await request.form()
    session = current_session(request)
    if error := owner_form_error(request, session, str(form.get("csrf", ""))):
        return error
    assert session is not None  # owner_form_error rejects unauthenticated requests
    conn = _page_conn(request)
    path = _models_path(request)
    candidate = None
    purpose = form.get("purpose")  # Names the settings row that should show an error; never selects what is written.
    try:
        raw = model_profile.read_override(path)
        revision = model_profile.override_revision(raw)
        # Every write, revoke and reset must prove which settings the owner saw; a missing revision is stale.
        if form.get("models_revision") != revision:
            raise model_profile.StaleOverrideError("模型设置已变更或页面已过期，未保存。请刷新页面，核对最新配置后再提交。")
        if form.get("action") != "reset":
            current = model_profile.resolve_override(raw).profile
            candidate = _model_edits(form, current)
        model_profile.publish_override_locked(conn, candidate, target=path, expected_revision=revision)
    except model_profile.StaleOverrideError as exc:
        return connections_page(request, session, 409, model_error=str(exc), model_purpose=purpose)
    except model_profile.InFlightTaskError as exc:
        return connections_page(request, session, 409, model_error=f"暂不能切换模型：{exc}", model_purpose=purpose,
                                pending_revision=revision,
                                pending_profile=model_profile.resolve_override(candidate).profile if candidate else None)
    except (OSError, ValueError):
        return connections_page(request, session, 400, model_purpose=purpose,
                                model_error="模型配置无效：请核对各用途的模型类型、参数和当前配置文件。")
    return RedirectResponse("/connections", status_code=303)


auth = web_auth.AuthRouter(_page_conn, _page_settings, render, connections_page, asset_version=ASSET_VERSION)
message = auth.message
current_session = auth.current_session
csrf_token = auth.csrf_token
owner_form_error = auth.owner_form_error


# ---------- pages ----------

def _prefers_json(request: Request) -> bool:
    # These owner pages default to HTML. Clients may explicitly prefer the original JSON view;
    # ?format=json lets a plain link open it without inlining a large record into the page.
    if request.query_params.get("format") == "json":
        return True
    weights = {}
    for item in request.headers.get("accept", "").lower().split(","):
        media_type, *params = (part.strip() for part in item.split(";"))
        if media_type not in ("text/html", "application/json"):
            continue
        quality = next((p[2:] for p in params if p.startswith("q=")), "1")
        if re.fullmatch(r"(?:0(?:\.\d{0,3})?|1(?:\.0{0,3})?)", quality):
            weights[media_type] = float(quality)
    return weights.get("application/json", 0) > weights.get("text/html", 0)


def _owner_read(request, template, read, *args, extra=None, json_extra=None):
    conn = _page_conn(request)
    if not (session := current_session(request)):
        return login_required()
    as_json = template is None or _prefers_json(request)
    try:
        with nullcontext() if conn.in_transaction else db.transaction(conn, immediate=False):
            view = read(conn, *args)
            extras = ((json_extra(conn, view) if json_extra else {}) if as_json
                      else (extra(conn, view) if extra else {}))
    except service.RequestError as exc:
        response = (JSONResponse({"detail": str(exc)}, status_code=exc.status) if as_json else
                    message(request, session, "无法读取记录", str(exc), exc.status))
    else:
        payload = view | extras if (as_json and extras) else view
        response = (JSONResponse(jsonable_encoder(payload, custom_encoder={Decimal: str})) if as_json
                    else render(request, template, session, view=view, **extras))
    if template is not None:
        response.headers["Vary"] = "Accept"
    return response


@pages.get("/portfolio/overview")
@pages.get("/")
def home(request: Request, analysis: Annotated[int | None, Query(gt=0, le=2**63 - 1)] = None):
    # Analyses were opened here before they had their own page; saved links still work.
    if analysis is not None:
        return RedirectResponse(f"/portfolio/analysis/{analysis}", status_code=301)
    return _owner_read(request, "home.html", overview.home_overview, extra=lambda conn, _view: {
        "failed_runs": [run for run in reading.active_runs(conn) if run["status"] == "failed"]})


def _analysis_view(conn, task_id=None):
    if not (actor := web_account.principal(conn)):
        raise service.RequestError("持仓分析需要已配置的账户代理和绑定账本", 403)
    try:
        task = (portfolio_analysis.request(conn, actor, task_id=task_id) if task_id is not None
                else portfolio_analysis.latest(conn, actor))
        history = portfolio_analysis.history(conn, actor)
    except LedgerError as exc:
        raise service.RequestError(str(exc), exc.status) from exc
    # An answer about an older ledger waits in the list; its own link still opens it.
    if task_id is None and task and task["status"] == "done" and task["stale"]:
        task = None
    return dict(analysis=task, history=history)


def _analysis_page(request, task_id=None):
    def form(_conn, view):
        task = view["analysis"]
        pending = task and task["status"] in ("queued", "running")
        return dict(analysis_request=uuid.uuid4().hex, max_question=portfolio_analysis.MAX_QUESTION,
                    refresh=5 if pending else None, refresh_key=f"{task['task_id']}:{task['status']}" if task else "")

    return _owner_read(request, "analysis.html", _analysis_view, task_id, extra=form)


@pages.get("/portfolio/analysis")
def analysis_page(request: Request):
    return _analysis_page(request)


@pages.get("/portfolio/analysis/{task_id}")
def analysis_detail(request: Request, task_id: int):
    return _analysis_page(request, task_id)


@pages.post("/portfolio/analysis")
async def request_portfolio_analysis(request: Request, request_id: str = Form(""), question: str = Form(""),
                                     csrf: str = Form("")):
    session = current_session(request)
    if error := owner_form_error(request, session, csrf):
        return error
    try:
        result = await web_account.invoke(request, "account_portfolio_analysis",
                                          {"request_id": request_id, "question": question.replace("\r\n", "\n")})
    except ToolError as exc:
        return message(request, session, "无法提交持仓分析", str(exc), exc.status)
    return RedirectResponse(result["path"], status_code=303)


@pages.get("/usage")
def model_usage(request: Request):
    return _owner_read(request, "usage.html", reading.model_usage)


@pages.get("/stock/{code}/overview")
def company_overview(request: Request, code: str):
    if _prefers_json(request):
        response = _owner_read(request, None, overview.company_overview, code)
    else:
        if not (session := current_session(request)):
            return login_required()
        try:
            key = stock_codes.normalize_key(code)
        except ValueError as exc:
            response = message(request, session, "无法读取记录", str(exc), 422)
        else:
            response = RedirectResponse(f"/stock/{key}", status_code=301)
    response.headers["Vary"] = "Accept"
    return response


@pages.get("/policy/evaluations/{evaluation_id}")
def monitor_detail(request: Request, evaluation_id: int):
    return _owner_read(request, "monitor_detail.html", overview.monitor_detail, evaluation_id)


@pages.get("/account/receipts/{receipt_id}")
def receipt_detail(request: Request, receipt_id: int):
    return _owner_read(request, "receipt_detail.html", overview.receipt_detail, receipt_id,
                       extra=lambda conn, view: {"names": overview.code_names(
                           conn, view["account_id"], view["before"]["positions"].keys() | view["after"]["positions"].keys())})


@pages.get("/capital/{recommendation_id}")
def capital_detail(request: Request, recommendation_id: int):
    return _owner_read(request, "capital.html", overview.capital_detail, recommendation_id,
                       extra=lambda conn, _view: {"holdings_actions": _holdings_actions(request)})


@pages.post("/capital/{recommendation_id}/response")
async def capital_respond(request: Request, recommendation_id: int, response: str = Form(""),
                          note: str = Form(""), csrf: str = Form("")):
    session = current_session(request)
    if error := owner_form_error(request, session, csrf, "请返回资金建议页面重新提交。"):
        return error
    try:
        await web_account.invoke(request, "capital_decision_respond", {
            "recommendation_id": recommendation_id,
            "response": response,
            "note": note or None,
        })
    except ToolError as exc:
        if exc.status in (403, 404):
            return message(request, session, "无法登记处理结果", str(exc), exc.status)
        conn = _page_conn(request)
        try:
            with db.transaction(conn, immediate=False):
                view = overview.capital_detail(conn, recommendation_id)
        except service.RequestError as read_exc:
            return message(request, session, "无法读取记录", str(read_exc), read_exc.status)
        return render(request, "capital.html", session, exc.status, view=view,
                      holdings_actions=_holdings_actions(request), response_error=str(exc))
    return RedirectResponse(f"/capital/{recommendation_id}#response", status_code=303)


def _nav_chart(days: list[dict]) -> dict | None:
    if len(days) < 2:
        return None
    periods = cumulative_returns(days)
    dates = [p['end'] for p in periods]
    return charts.lines(dates, [day[5:] for day in dates], [
        dict(label=label, texts=[format(Decimal(p[field]) * 100, '+.2f') for p in periods])
        for label, field in [('账户', 'account_return'), ('基准', 'benchmark_return')]
    ])


@pages.get("/account/nav")
async def account_nav(request: Request, day: date | None = None):
    conn = _page_conn(request)
    if not (session := current_session(request)):
        return login_required()
    context = dict(view=None, error=None, closed=None, closed_error=None, daily=None, daily_error=None)
    if not _holdings_actions(request):
        context["error"] = "Web 账户读取未启用"
    else:
        try:
            context["view"] = await web_account.invoke(
                request, "account_nav", {} if day is None else {"day": day.isoformat()})
        except ToolError as exc:
            context["error"] = str(exc)
        try:
            context["closed"] = await web_account.invoke(request, "account_cycle_review", {})
        except ToolError as exc:
            context["closed_error"] = str(exc)
    with db.transaction(conn, immediate=False):
        scope = overview.bound_scope(conn)
        codes: set[str] = set()
        if view := context["view"]:
            shown = view["day"]
            closes = [item["date"] for item in view["days"]] + view["pending_days"]
            try:
                context["daily"] = daily_review.read(conn, scope, view["account_id"], shown["date"],
                                                     [close for close in closes if close < shown["date"]])
                codes |= context["daily"]["codes"]
            except policies.PolicyError as exc:
                context["daily_error"] = str(exc)
            codes |= {item["code"] for item in (shown["result"] or {}).get("contributions", ())}
        names = overview.code_names(conn, ledger.bound_account(conn)["account_id"], codes) if codes else {}
    trend = _nav_chart(context["view"]["days"]) if context["view"] else None
    return render(request, "nav.html", session, names=names, trend=trend, **context)


def _policy_page(request: Request, session: str, status: int = 200, **extra):
    conn = _page_conn(request)
    try:
        view=owner_view(conn)
    except sqlite3.Error:
        logging.getLogger(__name__).exception('Policy page storage read failed')
        return message(request,session,"暂时无法读取政策","政策记录暂时无法读取，请稍后重试。",503)
    parameters=(view['manifest'] or {}).get('parameters',{})
    return render(request,"policy.html",session,status,policy=view,parameters=parameters,
                  parameters_json=json.dumps(parameters,ensure_ascii=False,indent=2),
                  adjust_request_id=uuid.uuid4().hex,**extra)


@pages.get("/policy")
def policy_page(request: Request):
    session = current_session(request)
    return _policy_page(request, session) if session else login_required()


def _form_number(text: str, label: str):
    text = text.strip()
    if not text:
        return None
    if not re.fullmatch(r"\d+(\.\d+)?", text):
        raise ValueError(f"{label}须为非负数字，不带千分位")
    value = Decimal(text)
    return int(value) if value == value.to_integral_value() else float(value)


@pages.post("/policy/parameters")
async def adjust_policy(request: Request):
    form = await request.form()
    session = current_session(request)
    if error := owner_form_error(request, session, str(form.get("csrf", ""))):
        return error
    try:
        changes = {field: _form_number(str(form.get(field, "")), label) for field, label in policies.ADJUSTABLE.items()
                   if field != "untradable_boards"}
        changes["untradable_boards"] = [str(value) for value in form.getlist("untradable_boards")]
        expected_id = int(str(form.get("expected_id", "")))
        request_id = str(form.get("request_id", ""))
        conn = _page_conn(request)
        policies.adjust(conn, changes, expected_id=expected_id, request_id=request_id)
    except ValueError as exc:
        status = exc.status if isinstance(exc, policies.PolicyError) else 422
        return _policy_page(request, session, status, adjust_error=str(exc))
    return RedirectResponse("/policy#policy-parameters", status_code=303)


@pages.get("/research-library")
def research_library(request: Request, q: str = "", page: int = Query(1, ge=1, le=10000), recent: bool = False):
    if not (session := current_session(request)):
        return login_required()
    return _research_page(request, session, uuid.uuid4().hex, q=q.strip(), page=page, recent=recent)


def _research_page(request, session, request_id, *, q, page=1, recent=False, status=200, submission=None):
    conn = _page_conn(request)
    if not q or submission:
        if submission and submission.get("recent"):
            submission = submission | {"independent_rerun": candidates.rerun_is_independent(conn, submission["recent"]["code"])}
        return render(request, "research_library.html", session, status, q=q, recent=recent,
                      request_id=request_id, submission=submission, active=reading.active_runs(conn),
                      reminders=overview.research_reminders(conn), **candidates.library(conn, recent=recent))
    results = reading.library_results(conn, q, page=page)
    unresearched = _unresearched(q) if page == 1 and not results["companies"] else []
    return render(request, "research_library.html", session, q=q, page=page, **results,
                  unresearched=unresearched, request_id=request_id,
                  previous_url="/research-library?" + urlencode({"q": q, "page": page - 1}),
                  next_url="/research-library?" + urlencode({"q": q, "page": page + 1}))


def _unresearched(q: str) -> list[dict]:
    """Listed companies the query names that have no research yet, so the library can start one."""
    query = service._form_query(q)
    if not query or " " in q.strip():
        return []
    try:
        company, choices = company_data.resolve(query)
    except ProviderTransportError:
        logging.getLogger(__name__).warning("Company directory unavailable for library search", exc_info=True)
        return []
    return [c | {"name": c["zwjc"].replace(" ", ""), "financial": bool(company_data.FINANCIAL_NAME.search(c["zwjc"]))}
            for c in ([company] if company else choices)]


@pages.get("/research")
def new_research(request: Request):
    return RedirectResponse("/research-library", status_code=301) if current_session(request) else login_required()


@pages.post("/research")
def start_research(request: Request, q: str = Form(""), request_id: str = Form(""), csrf: str = Form(""),
                   again: str = Form(""), question: str = Form(""), parent_report_id: int | None = Form(None),
                   independent: str = Form("")):
    conn = _page_conn(request)
    session = current_session(request)
    if error := owner_form_error(request, session, csrf, "请打开“研究”重新提交。"):
        return error
    status = 200
    try:
        result = service.request_research(conn, "web-owner", request_id, q, question=question,
                                          parent_report_id=parent_report_id, form=True, again=bool(again),
                                          independent=bool(independent))
    except service.RequestError as exc:
        if exc.status != 503:
            return message(request, session, "无法提交研究", str(exc), exc.status)
        status = exc.status
        result = {"q": q, "error": str(exc)}
    if "run_id" in result:
        return RedirectResponse(result["path"], status_code=303)
    return _research_page(request, session, request_id, q=result["q"], status=status,
                          submission=result | {"question": question})


def _holdings_actions(request: Request | None = None) -> bool:
    return web_account.principal(_page_conn(request)) is not None


def _holdings_refusal(request: Request, session: str, mode: str | None):
    if mode != "holdings_context" or _holdings_actions(request):
        return None
    return message(request, session, "无法提交知仓任务",
                   "网页核查与重试需要已配置的账户代理和绑定账本；知仓研究也可通过 MCP 发起。", 403)


@pages.get("/runs/{run_id}")
def run_page(request: Request, run_id: int):
    conn = _page_conn(request)
    if not (session := current_session(request)):
        return login_required()
    run = reading.run(conn, run_id)
    if run is None:
        return not_found(request, session)
    if run["kind"] != "research" or run["intent"] in ("price", "diagnostic"):
        return message(request, session, "该类任务已下线", service.RETIRED_RUN_MESSAGE, 410)
    report = reading.report_for_run(conn, run_id)
    if report and run["status"] in ("done", "failed"):
        return RedirectResponse(f"/reports/{report['id']}", status_code=303)
    ahead, blocker_key, blocker_text = 0, "", ""
    if run["status"] == "queued":
        ahead = reading.queue_ahead(conn, run_id)[0]
        blocker = reading.queue_blockers(conn, "research")
        blocker_key = ",".join(f"{key}:{count}" for key, count in blocker.items())
        blocker_text = "、".join(f"当前有{label}正在执行" for key, label in (
            ("scan", "披露扫描"), ("batch", "候选初筛")
        ) if blocker.get(key))
    return render(request, "run.html", session, run=run, ahead=ahead, elapsed=_elapsed(run),
                  blocker_text=blocker_text, blocker_key=blocker_key,
                  diagnostics=service.run_view(conn, run_id=run_id)["diagnostics"]
                  if run["status"] == "failed" else None,
                  retry=service.retry_view(run),
                  mode=service.mode_view(run["request"]), holdings_actions=_holdings_actions(request),
                  request_id=uuid.uuid4().hex)


def _retry_page(request: Request, run_id: int, csrf: str, retry, expired: str, title: str):
    conn = _page_conn(request)
    session = current_session(request)
    if error := owner_form_error(request, session, csrf, expired):
        return error
    if refused := _holdings_refusal(request, session, service.run_input_mode(conn, run_id)):
        return refused
    try:
        next_run = retry(conn, run_id)
    except service.RequestError as exc:
        return message(request, session, title, str(exc), exc.status)
    return RedirectResponse(f'/runs/{next_run}', status_code=303)


@pages.post('/runs/{run_id}/retry')
def retry_run(request: Request, run_id: int, csrf: str = Form('')):
    return _retry_page(request, run_id, csrf, service.retry_run, '请返回任务页面重新提交。', '无法重试')


def _elapsed(run) -> int | None:
    if not run["started_at"]:
        return None
    end = datetime.fromisoformat(run["finished_at"]) if run["finished_at"] else datetime.now(db.SHANGHAI)
    return int((end - datetime.fromisoformat(run["started_at"])).total_seconds())


@pages.get("/reports/{report_id}")
def report_page(request: Request, report_id: int):
    conn = _page_conn(request)
    if not (session := current_session(request)):
        return login_required()
    row = reading.report(conn, report_id)
    if row is None:
        return not_found(request, session)
    run = reading.report_run(conn, row["run_id"])
    if not service.ready(run["status"], row["passed"]):
        return message(request, session, "报告尚未就绪", "报告尚未就绪或状态不一致", 409)
    latest = reading.latest_reports(conn, codes=[row['code']]) if run['kind'] == 'research' else []
    newer_report = latest[0] if latest and latest[0]['id'] > report_id else None
    last_passed = None
    if not row['passed'] and latest and latest[0]['id'] == report_id:
        last_passed = reading.last_passed_report(conn, row['code'])
    body = report_body.load_report_body(row["body"], conn)
    feedback = json.loads(run["request"])["feedback"] if run["intent"] == "feedback" else None
    feedback_label = ""
    if feedback:
        section, _, index = feedback["location"].partition("[")
        feedback_label = {"summary": "一句话结论", "answer": "问题回答", "risks": "风险与反证",
                          "business": "业务", "financial": "财务", "methods": "研究方法",
                          "checkpoints": "下期检查点", "prior_status": "旧议程状态"}[section]
        if index:
            feedback_label += f"第 {int(index[:-1]) + 1} 条"
    evidence = reading.evidence_context(body, row['coverage'])
    comparison = reading.compare_with_parent(conn, row, body, run)
    mode = service.mode_view(run["request"])
    judgment = reading.report_judgment(row, body)
    if run["kind"] == "research" and mode["input_mode"] == "blind":
        head = dict(row) | {"intent": run["intent"], "replay_of": run["replay_of"]}
        judgment["decision_change"] = reading.decision_change(conn, head, judgment, comparison)
    rows = {r["id"]: r for r in body["table"]}
    fin = [r for r in body["table"] if r["id"].startswith("T.")]
    independent_rerun = (candidates.rerun_is_independent(conn, row["code"])
                         if run["kind"] == "research" and not run["replay_of"] and row["passed"] else False)
    return render(request, "report.html", session, report=row, body=body["stored"], evidence=evidence, run=run,
                  judgment=judgment, newer_report=newer_report, last_passed=last_passed,
                  source_view=report_source_view(body, facts.load_material(conn, run["material"]).get("data")),
                  figures=charts.financial_charts(body, fin), vitals=charts.vitals(body.get("series")),
                  peer_snapshots=reading.peer_snapshots(body) if row['passed'] else [],
                  retry=service.retry_view(run),
                  feedback=feedback, feedback_label=feedback_label, comparison=comparison,
                  mode=mode,
                  holdings_actions=_holdings_actions(request),
                  independent_rerun=independent_rerun,
                  rows=rows, request_id=uuid.uuid4().hex,
                  market=[r for r in body["table"] if r["id"].startswith("M.")],
                  fin=fin,
                  prior_agenda=reading.prior_agenda(conn, body) if row['passed'] else [],
                  revisions=reading.assumption_revisions(conn, body) if row['passed'] else None,
                  followups=reading.followups(conn, row['code'], report_id),
                  usage=reading.run_usage(conn, row["run_id"]))


@pages.get('/scans/weekly')
def weekly_scan_detail(request: Request):
    return _owner_read(request, None, scans.weekly)


@pages.get('/scans/{scan_id}')
def scan_detail(request: Request, scan_id: int):
    return _owner_read(request, None, scans.view, scan_id)


@pages.get("/stock/{code}")
def stock_page(request: Request, code: str):
    conn = _page_conn(request)
    if not (session := current_session(request)):
        return login_required()
    try:
        code = stock_codes.normalize_key(code)
    except ValueError:
        return not_found(request, session, "公司代码不存在。")
    with db.transaction(conn, immediate=False):
        reports = reading.stock_reports(conn, code)
        scan_history = research_queries.ScanHistory(conn)
        company = overview.company_overview(conn, code, history=scan_history)
        if not reports and not (company["held"] or company["announcements"]):
            return message(request, session, "还没有研究过这家公司", code, 404)
        blind = [r for r in reports if r["input_mode"] == "blind"]
        ordered = sorted(blind, key=lambda r: (bool(r["replay_of"]), bool(r["feedback_text"])))
        head = ordered[0] if ordered else None

        @cache
        def full(report_id):
            record = reading.report(conn, report_id)
            return record, report_body.load_report_body(record['body'], conn)

        latest = next(((r, v) for r in ordered if (v := charts.vitals(r['operating_series']))), (None, None))
        card = None
        if head is not None:
            before = (next((r for r in ordered if r["passed"] and not r["replay_of"]), None)
                      if not head["passed"] else None)
            card = reading.card(head, full(head['id'])[1], before, checks=research_queries.card_checks(conn, head["id"])) | {
                "check_failure": scan_history.checks.get((code, head["id"])),
                "coverage": head["coverage"],
                "created_at": head["created_at"]}
            card['decision_change'] = reading.decision_change(conn, head, card, reading.comparison(conn, full(head['id'])[0]))
        independent_rerun = candidates.rerun_is_independent(conn, code)
    return render(request, "stock.html", session, reports=reports, code=code, request_id=uuid.uuid4().hex, card=card,
                  company_overview=company, independent_rerun=independent_rerun,
                  holdings_actions=_holdings_actions(request),
                  due=company_data.due_report(datetime.now(db.SHANGHAI).date()),
                  vitals=latest[1], vitals_report=latest[0],
                  track=charts.verdict_track(blind))


@pages.post("/stock/{code}/stop-acknowledgement")
async def stock_stop_acknowledge(request: Request, code: str, action: str = Form("acknowledge"),
                                 reason: str = Form(""), review_on: str = Form(""),
                                 recheck_price: str = Form(""), csrf: str = Form("")):
    session = current_session(request)
    if error := owner_form_error(request, session, csrf, "请返回公司页面重新提交。"):
        return error
    try:
        key = stock_codes.normalize_key(code)
    except ValueError:
        return not_found(request, session, "公司代码不存在。")
    payload: dict = {"action": action, "code": key, "reason": reason.strip() or None}
    if action == "acknowledge":
        payload["review_on"] = review_on.strip() or None
        payload["recheck_price"] = recheck_price.strip() or None
    try:
        await web_account.invoke(request, "account_stop_acknowledge", payload)
    except ToolError as exc:
        return message(request, session, "无法更新第一档止损登记", str(exc), exc.status)
    return RedirectResponse(f"/stock/{key}#stop-ack", status_code=303)


@pages.get("/methods/{slug}")
def method_page(request: Request, slug: str):
    if not (session := current_session(request)):
        return login_required()

    card = next((item for item in method_cards(method_cards_dir()) if item["card"] == slug), None)
    if card is None:
        return not_found(request, session, "没有找到这张方法卡。")
    return render(request, "method.html", session, card=card)


# ---------- candidate batches ----------

@pages.get("/candidates")
def candidate_library():
    # The candidate list merged into the research library; keep old bookmarks working.
    return RedirectResponse("/research-library", status_code=301)


@pages.get("/batches")
def batches_page(request: Request):
    conn = _page_conn(request)
    if not (session := current_session(request)):
        return login_required()
    rows = reading.batch_list(conn)
    return render(request, "batches.html", session, batches=[batches.load(r) for r in rows])


@pages.get("/batches/{batch_id}")
def batch_page(request: Request, batch_id: int):
    conn = _page_conn(request)
    if not (session := current_session(request)):
        return login_required()
    row = reading.batch(conn, batch_id)
    if row is None:
        return not_found(request, session)
    batch = batches.load(row)
    annual = batch["rule"]["version"] == batches.ANNUAL_VERSION
    dual = "small" in batch["rule"]
    groups = batch["groups"]
    definitions = [("Q20", "Q5", "L5", "", "大市值组 · Q20" if annual else "大市值组 · Q20 / Q5",
                    "总市值 ≥100 亿元，近 20 日日均成交额 ≥1 亿元。", "前五")]
    if dual:
        # An untracked small-cap candidate pool is stored on its tracked mechanical group.
        candidate_group = "S10" if "S10" in groups else "SQ3"
        definitions.append((candidate_group, "SQ3", "SL3", "small-", "小市值组 · S10" if annual else "小市值组 · S10 / SQ3",
                            "30 亿元 ≤ 总市值 <100 亿元，近 20 日日均成交额 ≥3000 万元。", "前三"))
    candidates = [row for key, *_ in definitions for row in groups.get(key, {}).get("candidates", [])]
    linked = [row for row in candidates if row.get("run_id")]
    existing = reading.existing_run_ids(conn, [row["run_id"] for row in linked])
    for row in linked:
        if row["run_id"] not in existing:
            row["run_id"] = None
    names = {row["code"]: row["name"] for row in candidates}
    pools = []
    for key, mechanical_key, selected_key, prefix, label, description, short in definitions:
        rows = groups.get(key, {}).get("candidates", [])
        universe = batch["universe"] if not prefix else (batch["universe"] or {}).get("small")
        pools.append(dict(candidates=rows, selected=groups.get(selected_key), mechanical_codes=groups.get(mechanical_key, {}).get("codes", []),
                          ranking=batch["h1_meta"] if not prefix else None, universe=universe, prefix=prefix,
                          label=label, description=description, mechanical_label="机械" + short, mechanical_short=short,
                          overview=charts.batch_overview(batch, key, selected_key), sparks=charts.candidate_sparks(rows),
                          market_strip=charts.market_strip({"universe": universe})))
    results = batches.returns(batch)
    return render(request, "batch.html", session, batch=batch, pools=pools, annual=annual,
                  mechanical=not (batch["h1_meta"] or "L5" in groups or "SL3" in groups),
                  results=results, names=names, performance=charts.batch_returns(batch, results, names),
                  frozen_by=batches.FROZEN_BY,
                  cyclical_industries=batch["rule"].get("cyclical_industries", batches.NEW_RULE["cyclical_industries"]))


def create_app(database: Path | None = None, *, gate: Gate | None = None,
               settings_override: Settings | None = None) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings_override
    app.state.page_conn = ThreadLocalConnectionProxy(database) if database is not None else None
    database = (database or db.DATA / "app.db").resolve()
    gate = gate or Gate()
    app.state.gate = gate
    app.state.database = database

    @contextmanager
    def connection(mode):
        try:
            opened = _open_web_database(database, read_only=(mode == "ro"), timeout=15)
        except RuntimeError as exc:
            raise sqlite3.OperationalError(str(exc)) from exc
        with closing(opened):
            yield opened

    app.state.connection = connection

    @contextmanager
    def context(principal: api_keys.Principal, name=None, arguments=None):
        tool = TOOLS.get(name)
        try:
            with gate.acquire(limited=False):
                write = tool is not None and tool.writes(arguments)
                with connection("rw" if write else "ro") as opened:
                    ctx = Context(opened, database, principal, nonblocking_schedule_lock=True)
                    if tool is not None:
                        authorize_tool(ctx, tool)
                    with gate.slot() if tool and (write or tool.collects) else nullcontext():
                        yield ctx
        except sqlite3.Error:
            logging.getLogger(__name__).exception("Tool database unavailable")
            account_tool = tool is not None and tool.name.startswith("account_")
            raise ToolError("service_failure" if account_tool else "unavailable",
                            "工具数据库不可用；未返回成功回执，可用原请求重试", 503) from None

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/ready")
    def ready():
        result = dict(status="not-ready", schema_version=None,
                      database_ready=False, **gate.status())
        try:
            with closing(db.probe(database, timeout=1)) as probe, db.transaction(probe, immediate=False):
                result["schema_version"] = db.check_ready(probe)
                if db.journal_mode(probe) != "wal":
                    return JSONResponse(result, status_code=503)
                api_keys.assert_no_active_research_keys(probe)
        except (sqlite3.Error, RuntimeError):
            return JSONResponse(result, status_code=503)
        return result | {"status": "ready", "database_ready": True}

    app.middleware("http")(auth.guard)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    app.include_router(auth)
    app.include_router(pages)
    current = settings_override or settings
    app.router.routes.extend(oauth.routes(oauth.Provider(connection, current.base_url, current.session_secret)))
    app.include_router(mcp_router(current.base_url + "/mcp", connection, context, gate,
                                  log_dir=database.parent / "mcp-calls"))
    return app


# Keep probes available before migration, while refusing legacy research credentials at startup.
def _check_startup_grants(database: Path):
    if database.is_file():
        try:
            with closing(db.probe(database)) as probe:
                api_keys.assert_no_active_research_keys(probe)
        except sqlite3.Error:
            logging.getLogger(__name__).warning("Could not inspect startup grants; check /ready", exc_info=True)


_check_startup_grants(db.DATA / "app.db")
# uvicorn configures only its own loggers; send the one-line MCP call audit to stderr (docker logs).
_call_log = logging.getLogger("a_share_research.tools.remote_mcp.calls")
_call_log.setLevel(logging.INFO)
_call_handler = logging.StreamHandler()
_call_handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
_call_log.addHandler(_call_handler)
app = create_app()
