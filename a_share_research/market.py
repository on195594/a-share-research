"""TuShare gateway: clients, raw-response cache and shared upstream pacing."""

import hashlib
import itertools
import json
import logging
import os
import sqlite3
import time
import threading
from collections.abc import Callable
from typing import Any
from datetime import date, datetime, timedelta
from decimal import Decimal

import pandas as pd
from a_share_research.core.market_data import EMPTY_RESPONSE, UNKNOWN_ERROR, MarketDataError, MarketDataResult
from a_share_research.core.providers.http_common import redact_credentials
from a_share_research.core.providers.tushare_common import checked_client, classify_tushare_exception
from a_share_research.core.stock_codes import to_tushare_stock_code

from a_share_research import db
from a_share_research.db import SHANGHAI
from a_share_research.companies import SourceError

log = logging.getLogger(__name__)


def client():
    return checked_client(os.environ["TUSHARE_TOKEN"])


def redact_error(exc: Exception) -> str:
    """Preserve the upstream message while removing the configured credential."""
    return redact_credentials(str(exc), os.environ.get("TUSHARE_TOKEN"))


FINANCIAL_APIS = {"fina_indicator", "income", "cashflow", "fina_audit", "balancesheet"}
HISTORICAL_APIS = {"daily", "daily_basic", "adj_factor", "fund_daily", "fund_adj", "etf_limit", "index_daily",
                   "stk_limit", "suspend_d", "trade_cal", "report_rc"}
CONDITION_APIS = {"index_member_all", "fut_basic", "fut_mapping", "fut_daily", "cn_pmi", "cn_m", "sf_month",
                  "shibor", "shibor_lpr", "cn_cpi", "cn_ppi", "us_tycr", "fx_daily"}
_condition_last_call = 0.0
REPORT_RC_DAILY_BUDGET = 8
REPORT_RC_ROW_CAP = 3000  # 上限未经官方文档核实，达到即视为可能截断
REPORT_RC_MIN_INTERVAL = 61  # Leave margin around TuShare's one-request-per-minute quota.
REPORT_RC_CONTROL_KEY = "report_rc:cooldown-v1"


def _tushare_cache_key(api: str, params: dict) -> str | None:
    if os.environ.get("TUSHARE_CACHE") == "0":
        return None
    today = datetime.now(SHANGHAI).date()
    if api in CONDITION_APIS:
        # A dated snapshot also covers catalogs and monthly publication/revision lag.
        key = {"api": api, "params": params, "snapshot_day": today.isoformat()}
        return hashlib.sha256(json.dumps(key, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    bound = params.get("trade_date") or params.get("end_date")
    try:
        historical = bool(bound) and date.fromisoformat(str(bound)) < today
    except ValueError:
        return None
    if not historical or api not in FINANCIAL_APIS | HISTORICAL_APIS:
        return None
    key = {"api": api, "params": params}
    return hashlib.sha256(json.dumps(key, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def cached_response(api: str, params: dict) -> pd.DataFrame | None:
    key = _tushare_cache_key(api, params)
    if key is None:
        return None
    try:
        if not (db.DATA / "tushare_cache.db").exists():
            return None
        conn = _cache_connection()
        row = conn.execute("SELECT data,created_at FROM tushare_cache WHERE key=?", (key,)).fetchone()
        if row:
            saved = json.loads(row[0])
            if not isinstance(saved, dict) or set(saved) != {"data", "index", "columns"}:
                raise ValueError("TuShare cache is not a split DataFrame")
            frame = pd.DataFrame(**saved)
            if api == "report_rc" and frame.empty:
                if _report_rc_expired(params["end_date"], row[1]):
                    return None
            return frame
    except (OSError, sqlite3.Error, ValueError, TypeError):
        log.warning("TuShare %s cache read failed; fetching upstream", api, exc_info=True)
    return None


class ReportRCBudgetExhausted(SourceError):
    pass


class ReportRCCoolingDown(SourceError):
    pass


_connections = threading.local()


def tushare_connect():
    """Return an owned connection; callers may safely use contextlib.closing."""
    path = (db.DATA / "tushare_cache.db").resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA temp_store=MEMORY")
        try:
            db._enable_wal(conn, 5)  # concurrent first openers get BUSY without waiting
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("CREATE TABLE IF NOT EXISTS tushare_cache (key TEXT PRIMARY KEY, data TEXT, created_at TEXT)")
            conn.execute("CREATE TABLE IF NOT EXISTS report_rc_budget (day TEXT PRIMARY KEY, calls INTEGER)")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode & 0xFF != sqlite3.SQLITE_READONLY:
                raise  # a read-only cache still serves hits
    except BaseException:
        conn.close()
        raise
    return conn


def _cache_connection():
    """Keep one internal connection per thread, reopening when DATA points elsewhere."""
    path = (db.DATA / "tushare_cache.db").resolve()
    if getattr(_connections, "path", None) != path:
        previous = getattr(_connections, "conn", None)
        _connections.conn = _connections.path = None
        if previous is not None:
            previous.close()
        _connections.conn = tushare_connect()
        _connections.path = path
    return _connections.conn


def _report_rc_expired(day, created_at):
    # A recent empty response can be publication lag, not no coverage.
    age = datetime.now(SHANGHAI).date() - date.fromisoformat(str(day))
    ttl = timedelta(days=1 if age.days <= 7 else 7)
    return datetime.now(SHANGHAI) - datetime.fromisoformat(created_at) >= ttl


def _report_rc_control(conn) -> dict:
    row = conn.execute("SELECT data FROM tushare_cache WHERE key=?", (REPORT_RC_CONTROL_KEY,)).fetchone()
    return json.loads(row[0]) if row else {}


def _save_report_rc_control(conn, value: dict, at: datetime) -> None:
    conn.execute("INSERT OR REPLACE INTO tushare_cache VALUES (?,?,?)",
                 (REPORT_RC_CONTROL_KEY, json.dumps(value, ensure_ascii=False), at.isoformat()))


def report_rc_status() -> dict:
    """Read shared pacing state without an upstream request or quota reservation."""
    at = datetime.now(SHANGHAI)
    budget = int(os.environ.get("REPORT_RC_DAILY_BUDGET", REPORT_RC_DAILY_BUDGET))
    conn = _cache_connection()
    state = _report_rc_control(conn)
    row = conn.execute("SELECT calls FROM report_rc_budget WHERE day=?", (at.date().isoformat(),)).fetchone()
    used = row[0] if row else 0
    retry = datetime.fromisoformat(state["retry_at"]) if state.get("retry_at") else at
    if used >= budget:
        retry = max(retry, datetime.combine(at.date() + timedelta(days=1), datetime.min.time(), SHANGHAI))
    return {"used": used, "limit": budget, "retry_at": max(at, retry).isoformat(), "reason": state.get("reason")}


def _defer_report_rc(exc: Exception) -> None:
    at = datetime.now(SHANGHAI)
    reason = redact_error(exc)
    if any(part in reason for part in ("每天", "每日", "次/天", "次/日")):
        retry = datetime.combine(at.date() + timedelta(days=1), datetime.min.time(), SHANGHAI)
    elif "小时" in reason:
        retry = at + timedelta(hours=1, seconds=1)
    else:
        retry = at + timedelta(seconds=REPORT_RC_MIN_INTERVAL if _report_rc_limited(exc) else 300)
    with _cache_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        state = _report_rc_control(conn)
        if state.get("retry_at"):
            retry = max(retry, datetime.fromisoformat(state["retry_at"]))
        _save_report_rc_control(conn, {"retry_at": retry.isoformat(), "reason": reason}, at)


def _reserve_report_rc_call() -> None:
    """Atomically reserve the daily budget AND minute slot across processes/restarts."""
    budget = int(os.environ.get("REPORT_RC_DAILY_BUDGET", REPORT_RC_DAILY_BUDGET))
    with _cache_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        at = datetime.now(SHANGHAI)
        day = at.date().isoformat()
        row = conn.execute("SELECT calls FROM report_rc_budget WHERE day=?", (day,)).fetchone()
        if (row and row[0] >= budget) or budget <= 0:
            raise ReportRCBudgetExhausted(f"卖方预测每日上游调用预算已用尽（{budget} 次）")
        state = _report_rc_control(conn)
        if state.get("retry_at") and datetime.fromisoformat(state["retry_at"]) > at:
            raise ReportRCCoolingDown(f"卖方预测冷却至 {state['retry_at']}：{state.get('reason') or '每分钟一次'}")
        conn.execute("INSERT INTO report_rc_budget VALUES (?,1) ON CONFLICT(day) DO UPDATE SET calls=calls+1", (day,))
        _save_report_rc_control(conn, {"retry_at": (at + timedelta(seconds=REPORT_RC_MIN_INTERVAL)).isoformat()}, at)


def cached_query(api: str, params: dict[str, Any], fetcher: Callable[[], Any],
                 decode: Callable[[Any], MarketDataResult[pd.DataFrame]] | None = None) -> Any:
    """Store raw responses; a provider accepts hits and misses through its endpoint decoder."""
    return query(None, api, fetcher=fetcher, normalize=decode, **params)


def market_data_provider():
    """TuShare quotes, calendars and index bars through the shared raw-response cache."""
    from a_share_research.core.providers.tushare_quotes import TushareMarketDataProvider
    return TushareMarketDataProvider(query_cache=cached_query)


CSI_800_TOTAL_RETURN = 'H00906.CSI'
Closes = dict[date, Decimal]


class CloseHistory:
    """Unadjusted TuShare closes, trading sessions and full-day suspensions."""

    def __init__(self):
        self.provider = market_data_provider()

    @staticmethod
    def _closes(result: MarketDataResult[pd.DataFrame], label: str) -> Closes:
        if result.status == 'failed' and result.error_code == EMPTY_RESPONSE:
            return {}
        if result.status != 'ok' or result.value is None:
            raise MarketDataError(f'{label} 行情暂不可用（{result.error_code or result.status}），稍后重试')
        return {date.fromisoformat(str(row['date'])[:10]): Decimal(str(row['close']))
                for row in result.value.to_dict('records')}

    def index(self, start: date, end: date) -> Closes:
        result = self.provider.fetch_index_bars(CSI_800_TOTAL_RETURN, start.isoformat(), end.isoformat())
        return self._closes(result, CSI_800_TOTAL_RETURN)

    def closes(self, code: str, start: date, end: date) -> Closes:
        return self._closes(self.provider.fetch_daily_bars(code, start.isoformat(), end.isoformat()), code)

    def trading_days(self, start: date, end: date) -> set[date]:
        result = self.provider.fetch_trading_calendar(start.isoformat(), end.isoformat())
        if result.status != 'ok' or result.value is None:
            raise MarketDataError(f'交易日历暂不可用（{result.error_code or result.status}），稍后重试')
        return set(result.value.loc[result.value['is_open'].eq('1'), 'cal_date'])

    def suspended(self, code: str, start: date, end: date) -> set[date]:
        result = self.provider.fetch_suspended_days(code, start.isoformat(), end.isoformat())
        if result.status != 'ok' or result.value is None:
            raise MarketDataError(f'{code} 停牌记录暂不可用（{result.error_code or result.status}），稍后重试')
        return {date.fromisoformat(str(day)) for day in result.value['trade_date']}


def query(pro, api: str, *, normalize: Callable[[Any], MarketDataResult[pd.DataFrame]] | None = None,
          fetcher: Callable[[], Any] | None = None, **params) -> pd.DataFrame | MarketDataResult[pd.DataFrame]:
    """Cache raw rows; normalize both hits and fresh responses before accepting them."""
    cached = cached_response(api, params)
    if cached is not None:
        cached.attrs["cache_hit"] = True
        if normalize is None:
            return cached
        result = normalize(cached)
        if result.status == "ok":
            return result
        log.warning("TuShare %s cached frame rejected (%s); refetching", api, result.error_code)
    frame = fetcher() if fetcher is not None else _upstream_query(pro, api, params)
    result = normalize(frame) if normalize is not None else frame
    key = _tushare_cache_key(api, params)
    if key is None or (normalize is not None and result.status != "ok"):
        return result
    # Only report_rc caches empty historical days, with a bounded retry TTL.
    if isinstance(frame, pd.DataFrame) and (not frame.empty or api == "report_rc"):
        try:
            # Python's JSON float encoding preserves precision and leaves date/code strings intact.
            data = json.dumps(frame.to_dict(orient="split"), ensure_ascii=False)
            _cache_connection().execute("INSERT OR REPLACE INTO tushare_cache VALUES (?, ?, ?)", (key, data, db.now()))
        except Exception:
            log.warning("TuShare %s cache write failed", api, exc_info=True)
    return result


def _upstream_query(pro, api: str, params: dict) -> pd.DataFrame:
    if api == "report_rc":
        _reserve_report_rc_call()
    if api == "shibor_lpr":
        # This account permits one upstream request per hour, shared across workers.
        with _cache_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            at = datetime.now(SHANGHAI)
            row = conn.execute("SELECT created_at FROM tushare_cache WHERE key='shibor_lpr:last-call'").fetchone()
            if row and at < datetime.fromisoformat(row[0]) + timedelta(seconds=3601):
                retry = datetime.fromisoformat(row[0]) + timedelta(seconds=3601)
                raise SourceError(f"LPR 每小时一次，冷却至 {retry.isoformat()}；请先使用其他宏观系列，勿重复查询")
            conn.execute("INSERT OR REPLACE INTO tushare_cache VALUES ('shibor_lpr:last-call', '{}', ?)", (at.isoformat(),))
    if api in CONDITION_APIS:
        global _condition_last_call
        time.sleep(max(0, 0.35 - (time.monotonic() - _condition_last_call)))
        _condition_last_call = time.monotonic()
    try:
        frame = pro.query(api, **params)
        if api == "report_rc":
            day = params.get("end_date") if params.get("start_date") == params.get("end_date") else None
            validate_report_rc_day(frame, day)
    except Exception as exc:
        if api == "report_rc":
            _defer_report_rc(exc)
        if isinstance(exc, SourceError):
            raise
        code, message = classify_tushare_exception(exc, os.environ.get("TUSHARE_TOKEN"))
        if code == UNKNOWN_ERROR and message == str(exc):
            raise
        raise SourceError(f"{code} {message}") from (exc if message == str(exc) else None)
    return frame


def validate_report_rc_day(frame: pd.DataFrame, day: str | None = None) -> pd.DataFrame:
    """Validate a report_rc response and return its required columns with dates and np normalized.

    With day, a daily query must never silently lend coverage to a different date.
    """
    if not isinstance(frame, pd.DataFrame):
        raise SourceError("TuShare report_rc 返回的不是数据表")
    if frame.empty:
        return frame
    required = {"ts_code", "report_date", "org_name", "quarter", "np"}
    if not required <= set(frame.columns):
        raise SourceError("TuShare report_rc 缺少 ts_code、report_date、org_name、quarter 或 np")
    dates = pd.to_datetime(frame["report_date"], errors="raise")
    if day is not None and not dates.dt.date.eq(date.fromisoformat(str(day))).all():
        raise SourceError(f"report_rc {day} 返回了其他日期的预测")
    return frame[sorted(required)].assign(report_date=dates.dt.strftime("%Y-%m-%d"),
                                          np=pd.to_numeric(frame["np"], errors="raise"))


def report_rc_rows(frame: pd.DataFrame, day: str | None = None, code: str | None = None) -> list[dict]:
    """Validated sell-side rows for the pure consensus calculator."""
    selected = validate_report_rc_day(frame, day)
    if selected.empty:
        return []
    if code is not None:
        selected = selected.loc[selected["ts_code"].eq(to_tushare_stock_code(code))]
    # TuShare np is 万元, not 元. The captured 603606 response has 2028Q4 np=217800
    # (21.78 亿元); np/eps implies ~8.25 亿 shares, matching current shares. Treat np
    # as attributable net profit on this evidence (inference); tp is total profit.
    return selected.astype(object).where(pd.notna(selected), None).to_dict(orient="records")


def _report_rc_limited(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(part in message for part in ("频次", "限频", "超限", "每分钟", "每小时", "每天", "每日", "rate limit", "over limit"))


class ScreenError(Exception):
    pass


def retrying_query(pro, api: str, **params) -> pd.DataFrame:
    """Cached TuShare call with two retries; the last error names the endpoint and parameters."""
    for attempt in range(3):
        try:
            return query(pro, api, **params)
        except Exception as exc:
            if attempt == 2:
                raise ScreenError(f"{api} {params.get('ts_code') or params.get('trade_date') or ''}: {exc}") from exc
            time.sleep(1 + attempt * 2)
    raise AssertionError("unreachable")


def full_table(pro, api: str, **params) -> pd.DataFrame:
    """Every row of a whole-market endpoint indexed by ts_code; one page can be short of the market."""
    rows = pd.DataFrame()
    for offset in itertools.count(0, 5000):
        page = retrying_query(pro, api, offset=offset, limit=5000, **params)
        rows = pd.concat([rows, page.set_index("ts_code")], verify_integrity=True)
        if len(page) < 5000:
            return rows
    raise AssertionError("unreachable")


def trade_days(pro, start: str, end: str) -> list[str]:
    return sorted(retrying_query(pro, "trade_cal", exchange="SSE", is_open="1", start_date=start, end_date=end)["cal_date"])
