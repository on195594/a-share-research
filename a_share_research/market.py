"""TuShare gateway: clients, raw-response cache and shared upstream pacing."""

import hashlib
import itertools
import json
import logging
import math
import os
import sqlite3
import time
import threading
from collections.abc import Callable, Iterable, Mapping
from typing import Any
from datetime import date, datetime, time as day_time, timedelta
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pandas as pd
from a_share_research.core.market_data import (
    EMPTY_RESPONSE,
    MarketDataError, MarketDataResult,
)
from a_share_research.core.providers.sina_quotes import (
    PriceQuote, SINA_BATCH_SIZE, fetch_current_price_quotes, fetch_sina_lines, positive_field,
    quote_from_fields, sina_fields, sina_suspended,
)
from a_share_research.core.providers.http_common import redact_credentials
from a_share_research.core.providers.tushare_common import (
    TUSHARE_ERRORS, checked_client, classify_tushare_exception, is_transient_network_error,
)
from a_share_research.core.stock_codes import to_tushare_stock_code

from a_share_research import db
from a_share_research.db import SHANGHAI
from a_share_research.companies import SourceError

log = logging.getLogger(__name__)


def client():
    if not (token := os.environ.get("TUSHARE_TOKEN")):
        raise SourceError("TUSHARE_TOKEN is not configured")
    return checked_client(token)


def redact_error(exc: Exception) -> str:
    """Preserve the upstream message while removing the configured credential."""
    return redact_credentials(str(exc), os.environ.get("TUSHARE_TOKEN"))


FINANCIAL_APIS = {"fina_indicator", "income", "cashflow", "fina_audit", "balancesheet"}
HISTORICAL_APIS = {"daily", "daily_basic", "adj_factor", "fund_daily", "fund_adj", "etf_limit", "index_daily",
                   "stk_limit", "suspend_d", "trade_cal", "report_rc"}
# One security's closes are published once after the session, so a response holding today's row is complete.
DAILY_CLOSE_APIS = {"daily", "fund_daily", "index_daily"}
CONDITION_APIS = {"index_member_all", "fut_basic", "fut_mapping", "fut_daily", "cn_pmi", "cn_m", "sf_month",
                  "shibor", "shibor_lpr", "cn_cpi", "cn_ppi", "us_tycr", "fx_daily"}
_condition_last_call = 0.0
_condition_lock = threading.Lock()
_pruned_snapshot_day: tuple[Path, str] | None = None
_pruned_snapshot_lock = threading.Lock()
REPORT_RC_DAILY_BUDGET = 8
REPORT_RC_ROW_CAP = 3000  # 上限未经官方文档核实，达到即视为可能截断
REPORT_RC_MIN_INTERVAL = 61  # Leave margin around TuShare's one-request-per-minute quota.
REPORT_RC_CONTROL_KEY = "report_rc:cooldown-v1"


def _tushare_cache_key(api: str, params: dict, *, checked_window=False) -> str | None:
    if os.environ.get("TUSHARE_CACHE") == "0":
        return None
    today = datetime.now(SHANGHAI).date()
    key = {"api": api, "params": params}
    # Only callers checking completeness may reuse today's financial window.
    if api in CONDITION_APIS or (checked_window and api in FINANCIAL_APIS
                                 and params.get("end_date") == today.strftime("%Y%m%d")):
        # A dated snapshot also covers catalogs and monthly publication/revision lag.
        return _snapshot_key(key, today)
    bound = params.get("trade_date") or params.get("end_date")
    try:
        last = date.fromisoformat(str(bound)) if bound else None
    except ValueError:
        return None
    # A whole-market request may return a partly published day, so only single securities qualify.
    if last == today and api in DAILY_CLOSE_APIS and params.get("ts_code"):
        return _snapshot_key(key, today)
    # Sessions up to today are already fixed in the exchange calendar.
    historical = last is not None and (last < today or (last == today and api == "trade_cal"))
    if not historical or api not in FINANCIAL_APIS | HISTORICAL_APIS:
        return None
    return hashlib.sha256(json.dumps(key, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _snapshot_key(key: dict, today: date) -> str:
    day = today.isoformat()
    digest = hashlib.sha256(json.dumps(key | {"snapshot_day": day}, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return f"snapshot:{day}:{digest}"


def _awaits_close(api: str, key: str, frame: Any) -> bool:
    """Today's bar is not published yet (or the stock is halted), so the next read must ask again."""
    if api not in DAILY_CLOSE_APIS or not key.startswith("snapshot:") or not isinstance(frame, pd.DataFrame):
        return False
    today = datetime.now(SHANGHAI).strftime("%Y%m%d")
    return "trade_date" not in frame or not frame["trade_date"].astype(str).eq(today).any()


def cached_response(api: str, params: dict) -> pd.DataFrame | None:
    return _read_cached(api, params, _tushare_cache_key(api, params))


def _read_cached(api: str, params: dict, key: str | None) -> pd.DataFrame | None:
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
            if api == "report_rc" and frame.empty and _report_rc_expired(params["end_date"], row[1]):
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

    def factors(self, code: str, start: date, end: date) -> Closes:
        """Adjustment factors by day; a total return over two closes multiplies each by its factor."""
        return self._closes(self.provider.fetch_adjustment_factors(code, start.isoformat(), end.isoformat()),
                            f'{code} 复权因子')

    def closes_through(self, code: str, end: date) -> Closes:
        """Fetch unadjusted daily closes through `end`, falling back to full history when recent bars are empty."""
        for start in (end - timedelta(days=400), date(1990, 12, 1)):
            if closes := self.closes(code, start, end):
                return closes
        return {}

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


def query(pro, api: str, *, accept_cached: Callable[[pd.DataFrame], bool] | None = None,
          before_fetch: Callable[[], None] | None = None,
          normalize: Callable[[Any], MarketDataResult[pd.DataFrame]] | None = None,
          fetcher: Callable[[], Any] | None = None, **params) -> pd.DataFrame | MarketDataResult[pd.DataFrame]:
    """Cache raw rows; normalize both hits and fresh responses before accepting them."""
    key = _tushare_cache_key(api, params, checked_window=accept_cached is not None)
    cached = _read_cached(api, params, key)
    if cached is not None and (accept_cached is None or accept_cached(cached)):
        cached.attrs["cache_hit"] = True
        if normalize is None:
            return cached
        result = normalize(cached)
        if result.status == "ok":
            return result
        log.warning("TuShare %s cached frame rejected (%s); refetching", api, result.error_code)
    if before_fetch is not None:
        before_fetch()
    frame = fetcher() if fetcher is not None else _upstream_query(pro, api, params)
    result = normalize(frame) if normalize is not None else frame
    if key is None or (normalize is not None and result.status != "ok") or _awaits_close(api, key, frame):
        return result
    # Only report_rc caches empty historical days, with a bounded retry TTL.
    if isinstance(frame, pd.DataFrame) and (not frame.empty or api == "report_rc"):
        try:
            # Python's JSON float encoding preserves precision and leaves date/code strings intact.
            data = json.dumps(frame.to_dict(orient="split"), ensure_ascii=False)
            conn = _cache_connection()
            if key.startswith("snapshot:"):
                _prune_stale_snapshots(conn)
            conn.execute("INSERT OR REPLACE INTO tushare_cache VALUES (?, ?, ?)", (key, data, db.now()))
        except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
            log.warning("TuShare %s cache write failed", api, exc_info=True)
    return result


def _prune_stale_snapshots(conn: sqlite3.Connection) -> None:
    """Drop prior-day snapshot:* entries once per Shanghai day per cache path."""
    global _pruned_snapshot_day
    today = datetime.now(SHANGHAI).date().isoformat()
    cache_path = (db.DATA / "tushare_cache.db").resolve()
    marker = (cache_path, today)
    with _pruned_snapshot_lock:
        if _pruned_snapshot_day == marker:
            return
        conn.execute("DELETE FROM tushare_cache WHERE key LIKE 'snapshot:%' AND key NOT LIKE ?",
                     (f"snapshot:{today}:%",))
        _pruned_snapshot_day = marker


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
                raise SourceError(f"LPR 每小时一次，冷却至 {retry.isoformat()}")
            conn.execute("INSERT OR REPLACE INTO tushare_cache VALUES ('shibor_lpr:last-call', '{}', ?)", (at.isoformat(),))
    if api in CONDITION_APIS:
        global _condition_last_call
        with _condition_lock:
            wait = max(0.0, 0.35 - (time.monotonic() - _condition_last_call))
            if wait > 0:
                time.sleep(wait)
            _condition_last_call = time.monotonic()
    try:
        frame = pro.query(api, **params)
        if api == "report_rc":
            day = params.get("end_date") if params.get("start_date") == params.get("end_date") else None
            validate_report_rc_day(frame, day)
    except (SourceError, *TUSHARE_ERRORS) as exc:
        if api == "report_rc":
            _defer_report_rc(exc)
        if isinstance(exc, SourceError):
            raise
        code, message = classify_tushare_exception(exc, os.environ.get("TUSHARE_TOKEN"))
        error = _TransientQueryError if is_transient_network_error(exc) else SourceError
        raise error(f"{code} {message}") from (exc if message == str(exc) else None)
    return frame


def validate_report_rc_day(frame: pd.DataFrame, day: str | None = None) -> pd.DataFrame:
    """Validate required report_rc columns, normalize dates and profit, and verify coverage of the requested day."""
    if not isinstance(frame, pd.DataFrame):
        raise SourceError("TuShare report_rc 返回的不是数据表")
    if frame.empty:
        return frame
    required = {"ts_code", "report_date", "org_name", "quarter", "np"}
    if not required <= set(frame.columns):
        raise SourceError("TuShare report_rc 缺少 ts_code、report_date、org_name、quarter 或 np")
    try:
        dates = pd.to_datetime(frame["report_date"], errors="raise", format="ISO8601")
        profit = pd.to_numeric(frame["np"], errors="raise")
    except (ValueError, OverflowError, TypeError):
        raise SourceError("TuShare report_rc 日期或净利润格式异常") from None
    if day is not None and not dates.dt.date.eq(date.fromisoformat(str(day))).all():
        raise SourceError(f"report_rc {day} 返回了其他日期的预测")
    return frame[sorted(required)].assign(report_date=dates.dt.strftime("%Y-%m-%d"),
                                          np=profit)


def frame_records(frame: pd.DataFrame) -> list[dict]:
    """Export provider rows with JSON nulls for missing measurements."""
    return frame.astype(object).where(frame.notna(), None).to_dict(orient="records")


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
    return frame_records(selected)


def _report_rc_limited(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(part in message for part in ("频次", "限频", "超限", "每分钟", "每小时", "每天", "每日", "rate limit", "over limit"))


class ScreenError(Exception):
    pass


class _TransientQueryError(SourceError):
    """Retryable even after the upstream message has been redacted."""


def retrying_query(pro, api: str, **params) -> pd.DataFrame:
    """Cached TuShare call with two retries for transient errors; fails fast on non-retryable errors."""
    for attempt in range(3):
        try:
            return query(pro, api, **params)
        except SourceError as exc:
            if attempt == 2 or not isinstance(exc, _TransientQueryError):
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
    cal = retrying_query(pro, "trade_cal", exchange="SSE", is_open="1", start_date=start, end_date=end)
    if cal.empty:
        return []
    dates = cal["cal_date"].astype(str)
    if dates.duplicated().any():
        raise ScreenError("trade_cal 存在重复交易日")
    return sorted(dates)


def quote_session(current: datetime) -> str:
    """Use today from the 09:30 open or the previous session otherwise. A missing calendar leaves off-session quotes stale."""
    today = current.date()
    if os.environ.get('TUSHARE_TOKEN'):
        result = market_data_provider().fetch_trading_calendar((today - timedelta(days=40)).isoformat(),
                                                                       today.isoformat())
        if result.status == 'ok' and result.value is not None and not result.value.empty:
            open_days = set(result.value.loc[result.value['is_open'].eq('1'), 'cal_date'])
            if today in open_days and current.time() >= day_time(9, 30):
                return today.isoformat()
            prior = [day for day in open_days if day < today]
            if prior:
                return max(prior).isoformat()
    return today.isoformat()


def _as_date(value: date | str) -> date:
    return value if isinstance(value, date) and not isinstance(value, datetime) else date.fromisoformat(str(value)[:10])


def can_carry_close(close_day: date | str, target_day: date | str,
                    corporate_actions: Iterable[date | str] = ()) -> bool:
    """Only an earlier session with no intervening dividend/split/adjustment may be carried forward."""
    on = _as_date(close_day)
    target = _as_date(target_day)
    return on < target and not any(on < _as_date(action) <= target for action in corporate_actions)


def quote_time_gap(stamp: datetime, captured: datetime) -> str | None:
    """Validate a live Sina quote timestamp against the capture clock."""
    if stamp > captured:
        return f"报价比采价时间超前 {(stamp - captured).total_seconds():g} 秒，请核对服务器时钟"
    if stamp.time() >= day_time(15):
        return None  # A same-day closing quote does not age during the evening.
    morning = captured.time() < day_time(13)
    if stamp.time() < (day_time(9, 30) if morning else day_time(13)):
        return "报价不在当前交易时段"
    if day_time(11, 30) <= captured.time() < day_time(13):
        captured = captured.replace(hour=11, minute=30, second=0, microsecond=0)
        if (stamp - captured).total_seconds() > 5:
            return "报价晚于上午收盘容差"
    if (captured - stamp).total_seconds() > 120:
        return "报价已过期（超过 120 秒）"
    return None


def last_close(code: str, current: datetime, quote_day: str | None = None) -> PriceQuote | None:
    """Use cached unadjusted daily bars through the latest completed session, including long suspensions."""
    provider = market_data_provider()
    end = current.date() if current.time() >= day_time(15) else current.date() - timedelta(days=1)
    if quote_day is not None:
        # Before today's close the quote session can be today, whose daily bar does not exist yet.
        end = min(end, date.fromisoformat(quote_day))
    for start in (end - timedelta(days=400), date(1990, 12, 1)):
        bars = provider.fetch_daily_bars(code, start.isoformat(), end.isoformat())
        if bars.value is not None and not bars.value.empty:
            return PriceQuote(float(bars.value.iloc[-1]['close']), bars.source_as_of, '15:00:00',
                              source=bars.source)
        if bars.error_code != EMPTY_RESPONSE:
            return None
    return None


def _valid_holding_quote(quote: PriceQuote | None, *, target_day: str, intraday: bool, fallback: bool,
                         halted_today: bool, corporate_actions: Iterable[date | str]) -> PriceQuote | None:
    if quote is None:
        return None
    if halted_today and quote.suspended is not True:
        quote = replace(quote, suspended=True, trading_status="suspended")
    # Only a confirmed halt can explain a previous session's daily bar, and never across corporate actions.
    prior_halt = (fallback and quote.suspended is True and quote.quote_date is not None
                  and quote.quote_time == "15:00:00"
                  and can_carry_close(quote.quote_date, target_day, corporate_actions))
    try:
        stamp = datetime.fromisoformat(quote.quote_as_of) if quote.quote_as_of else None
    except ValueError:
        return None
    if (stamp and (quote.quote_date == target_day or prior_halt) and math.isfinite(quote.price) and quote.price > 0
            and isinstance(quote.source, str) and quote.source.strip() and not quote.conflicted
            and (intraday or quote.quote_time >= '15:00:00')):
        return quote
    return None


def holding_quote(code: str, quote: PriceQuote | None, current: datetime,
                  quote_day: str | None = None, *, halted_today: bool = False,
                  corporate_actions: Iterable[date | str] = (),
                  allow_fallback: bool = True) -> PriceQuote | None:
    """A positive price or a missing line alone says nothing about tradability."""
    today = current.date().isoformat()
    target_day = quote_day or today
    intraday = target_day == today and current.hour < 15
    if valid := _valid_holding_quote(quote, target_day=target_day, intraday=intraday, fallback=False,
                                     halted_today=halted_today, corporate_actions=corporate_actions):
        return valid
    if not allow_fallback or (intraday and not halted_today):
        return None
    return _valid_holding_quote(last_close(code, current, quote_day), target_day=target_day, intraday=intraday,
                                fallback=True, halted_today=halted_today, corporate_actions=corporate_actions)


def read_industry_map(industry_cache: Path, *, refresh: bool) -> MarketDataResult[dict[str, str]]:
    """The cached whole-market industry labels; `refresh` renews an expired cache when a token is configured."""
    from a_share_research.core.providers.tushare_fundamentals import TushareFundamentalsProvider

    provider = TushareFundamentalsProvider(cache_path=industry_cache)
    if refresh and os.environ.get('TUSHARE_TOKEN'):
        provider.fetch_industry_map()
    return provider.read_cached_industry_map()


# Holdings plus same-industry members; at most three Sina requests.
_MONITOR_SYMBOL_LIMIT = 3 * SINA_BATCH_SIZE


def fetch_monitor_price_quotes(codes: list[str], industry_cache: Path, *, quote_day: str | None = None,
                               refresh_industry: bool = False
                               ) -> tuple[dict[str, PriceQuote | None], MarketDataResult[dict[str, str]] | None]:
    """Fetch holdings and industry quotes in bounded batches for quote_day (default today). Capture resolves the prior session."""
    if not codes:
        return {}, None
    codes = sorted(set(codes))
    if len(codes) > _MONITOR_SYMBOL_LIMIT:
        return dict.fromkeys(codes), None

    industry_result = read_industry_map(industry_cache, refresh=refresh_industry)
    industry_map = industry_result.value if industry_result.status == "ok" and industry_result.value is not None else {}
    requested_industries = {industry_map[code] for code in codes if code in industry_map}
    members = {code: industry for code, industry in industry_map.items() if industry in requested_industries}
    expanded_codes = sorted(set(codes) | set(members))
    # Beyond the cap, use provider-side sector quotes instead of more requests.
    if len(expanded_codes) > _MONITOR_SYMBOL_LIMIT:
        members = {}
        expanded_codes = codes
    raw = fetch_current_price_quotes(expanded_codes)

    target_day = quote_day or datetime.now(SHANGHAI).date().isoformat()
    # A prior session's industry mean, like its holding quotes, counts only completed closes.
    earliest_time = "15:00:00" if target_day != datetime.now(SHANGHAI).date().isoformat() else ""
    observations = {industry: [] for industry in requested_industries}
    for code, industry in sorted(members.items()):
        value = raw.get(code)
        if value is None or value.suspended is not False:
            continue
        price, previous_close = value.price, value.previous_close
        quote_date, quote_time = value.quote_date, value.quote_time
        if (quote_date != target_day or not quote_time or quote_time < earliest_time or not math.isfinite(price)
                or previous_close is None or not math.isfinite(previous_close) or price <= 0 or previous_close <= 0):
            continue
        try:
            datetime.strptime(quote_time, "%H:%M:%S")
        except ValueError:
            continue
        change = (price - previous_close) / previous_close * 100
        if math.isfinite(change):
            observations[industry].append((change, quote_time))

    industry_quotes = {}
    for industry, points in observations.items():
        expected = sum(value == industry for value in members.values())
        if expected and len(points) / expected >= 0.8:
            changes, times = zip(*points)
            industry_quotes[industry] = (sum(changes) / len(changes), f"{target_day}T{max(times)}+08:00")

    result: dict[str, PriceQuote | None] = dict.fromkeys(codes)
    for code in codes:
        value = raw.get(code)
        if value is None:
            continue
        industry_quote = industry_quotes.get(industry_map.get(code, ""))
        if industry_quote:
            value = replace(value, industry_change_pct=industry_quote[0],
                            industry_source="sina.industry_mean", industry_as_of=industry_quote[1])
        result[code] = value
    return result, industry_result


# Eight concurrent requests fetched the whole A-share market in 1.4 seconds (2026-12-05).
_MARKET_WORKERS = 8
_LIVE_SOURCES = ("tushare.stk_limit", "sina.hq")
_FINAL_SOURCES = ("tushare.stk_limit", "tushare.daily")


def _at_or_below(price: float, floor: float) -> bool:
    return round(price, 3) <= round(floor, 3)


def limit_down_snapshot(floors: Mapping[str, float], prices: Mapping[str, float], halted: set[str], *,
                        as_of: datetime, final: bool) -> dict:
    """Count prices at or below their published A-share floors. Halted stocks cannot trade, missing prices stay unresolved."""
    eligible = {code: price for code, price in prices.items() if code in floors and code not in halted}
    unresolved = len(floors.keys() - eligible.keys() - halted)
    return dict(limit_down_count=sum(_at_or_below(price, floors[code]) for code, price in eligible.items()),
                universe=len(floors), eligible_count=len(eligible), unresolved_count=unresolved,
                coverage="full" if unresolved == 0 else "partial", status="final" if final else "live",
                sources=list(_FINAL_SOURCES if final else _LIVE_SOURCES), as_of=as_of.isoformat(), is_final=final)


def _sina_time(fields: list[str]) -> datetime | None:
    try:
        return datetime.fromisoformat(f"{fields[30]}T{fields[31]}").replace(tzinfo=SHANGHAI)
    except (IndexError, ValueError):
        return None


def live_prices(lines: Mapping[str, str], as_of: datetime) -> tuple[dict[str, float], set[str]]:
    """Trading prices stamped within 120 seconds of ``as_of``, and halted codes."""
    prices, halted = {}, set()
    for code, line in lines.items():
        parsed = sina_fields(line, {code})
        fields = parsed[1] if parsed else []
        suspended = sina_suspended(fields)
        stamped = _sina_time(fields)
        if suspended is True and stamped is not None and stamped.date() == as_of.date():
            halted.add(code)
        elif (
            suspended is False
            and (price := positive_field(fields, 3)) is not None
            and stamped is not None
            and abs((as_of - stamped).total_seconds()) <= 120
        ):
            prices[code] = price
    return prices, halted


def review_quote(
    code: str, line: str | None, floor: float | None, halted_today: bool, today: str
) -> PriceQuote | None:
    """A same-day quote with its tradability, or None when the line cannot establish it."""
    parsed = sina_fields(line, {code}) if line else None
    if parsed is None:
        return None
    fields = parsed[1]
    if len(fields) < 32 or fields[30] != today:
        return None
    quote = quote_from_fields(fields, halted_today=halted_today)
    if quote is None or quote.suspended is None:
        return None
    if quote.suspended:
        return replace(quote, limit_down_locked=False)
    try:
        bid1_volume = float(fields[10])
    except ValueError:
        return None
    if floor is None or not math.isfinite(bid1_volume):
        return None
    # Locked: trading at the limit-down price with no bid left in the book.
    locked = _at_or_below(quote.price, floor) and bid1_volume == 0
    return replace(quote, limit_down_locked=locked)


def _a_share_floors(frame) -> dict[str, float]:
    floors = {}
    for ts_code, floor in frame["down_limit"].items():
        code = str(ts_code)[:6]
        try:
            a_share = to_tushare_stock_code(code) == ts_code
        except ValueError:  # B shares
            continue
        if a_share and isinstance(floor, (int, float)) and math.isfinite(floor) and floor > 0:
            floors[code] = float(floor)
    return floors


def full_day_halts(frame) -> set[str]:
    if frame.empty:
        return set()
    timing = frame["suspend_timing"]
    selected = frame.loc[frame["suspend_type"].eq("S") & (timing.isna() | timing.eq(""))]
    return {str(ts_code)[:6] for ts_code in selected["ts_code"]}


def session_halts(day: str) -> set[str] | None:
    """Whole-day halts only. An unavailable list is not a published empty list."""
    try:
        rows = retrying_query(client(), "suspend_d", trade_date=day, suspend_type="S")
        if not rows.empty and not rows["trade_date"].eq(day).all():
            return None
        return full_day_halts(rows)
    except (SourceError, ScreenError, KeyError, ValueError):
        return None


def fetch_stop_review(
    codes: list[str], quotes: Mapping[str, PriceQuote | None], now: datetime
) -> tuple[dict[str, PriceQuote | None], dict | None]:
    """Assess second-stop tradability and P3 using published limits. Use the final TuShare close after 15:00
    when available, otherwise Sina prices. Missing limits leave P3 incomplete."""

    day, today = now.strftime("%Y%m%d"), now.date().isoformat()
    try:
        pro = client()
        floors = _a_share_floors(full_table(pro, "stk_limit", trade_date=day, fields="ts_code,down_limit"))
        if not floors:
            return dict(quotes), None
        halts = session_halts(day)
        if halts is None:
            return dict(quotes), None
        halted = halts & floors.keys()
        closes = None
        if now.time() >= day_time(15):
            closes = full_table(pro, "daily", trade_date=day, fields="ts_code,close")["close"]
        if closes is not None and not closes.empty:
            prices = {
                str(ts_code)[:6]: float(close)
                for ts_code, close in closes.items()
                if math.isfinite(close) and close > 0
            }
            snapshot = limit_down_snapshot(
                floors, prices, halted, as_of=datetime.combine(now.date(), day_time(15), SHANGHAI), final=True
            )
            lines = fetch_sina_lines(codes)
        else:
            as_of = datetime.now(SHANGHAI)
            lines = fetch_sina_lines(sorted(floors), workers=_MARKET_WORKERS)
            prices, live_halted = live_prices(lines, as_of)
            snapshot = limit_down_snapshot(floors, prices, halted | live_halted, as_of=as_of, final=False)
    except Exception as exc:  # provider failures leave P3 incomplete; the check still reports
        log.warning("P3 stop review inputs unavailable for %s (%s)", day, type(exc).__name__)
        return dict(quotes), None
    reviewed = dict(quotes)
    for code in codes:
        quote = review_quote(code, lines.get(code), floors.get(code), code in halted, today)
        if quote is not None:
            reviewed[code] = quote
    return reviewed, snapshot
