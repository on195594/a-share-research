"""Slow-lane idle discovery of earnings inflections and near-threshold blind reruns."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable
from contextlib import closing
from datetime import date, datetime, timedelta
from functools import partial
import json
import logging
import math
import re
import time

import pandas as pd

from a_share_research import (
    companies, db, disclosure_checks, market, material, ready_set, research_queries, sources,
)
from a_share_research.core import stock_codes
from a_share_research.core.market_data import ProviderTransportError, QUARTER_ENDS
from a_share_research.account import ledger
from a_share_research.core import boards
from a_share_research.core.providers import cninfo_disclosures
from a_share_research.policy import state
from a_share_research.report import (
    BlindSecondCheckRun, DiscoveryScreenRun, DiscoveryTrigger, PublicDisclosureEvent, period_of,
)
from a_share_research.screening_factors import windfall

log = logging.getLogger(__name__)

REQUESTER = "event-discovery"
ACTIVITY_KEY = "event_discovery:v2:"
DAILY_CAP = 16
# Second checks queue first up to this many a day; beyond it they only take seats new companies leave empty.
READY_FIRST = 6
COOLDOWN_SECONDS = 1800
AFTER_QUEUE_COOLDOWN_SECONDS = 60
LOOKBACK_TRADE_DAYS = 3
MAX_CALENDAR_LOOKBACK_DAYS = 7
# An eligible company that found no seat waits this long for one, so a filing peak drains over the following weeks.
BACKLOG_DAYS = 30

MIN_YOY = 0.30
MIN_ACCELERATION = 0.15
MAX_DYNAMIC_PE = 60.0
MAX_YOY_CAP = 3.0
# Deducted (扣非) growth floor shared by reports and forecasts that quantify their one-off items.
MIN_DEDUCTED_YOY = MIN_YOY * 0.5

# Forecast notes quantify one-off items in free text. Comparatives use the same phrases, so a match is
# skipped when the last period named before it in its sentence is the prior one; the first current amount wins.
_NUM = r'(-?\d[\d,]*(?:\.\d+)?)\s*'
_TO = r'(?:至|-|–|—|－|~|～|到)\s*'
_UNIT = r'(万元|亿元)'
# An amount carries a unit itself or ends a range that does, so years and percentages in between are skipped.
_AMOUNT = (_NUM + r'(?=万元|亿元|' + _TO + r'-?\d[\d,]*(?:\.\d+)?\s*(?:万元|亿元))' + _UNIT + r'?\s*(?:'
           + _TO + _NUM + _UNIT + r')?')
_DEDUCTED = r'扣除非经常性损益(?:后)?的?净利润'
NONRECURRING_AMOUNT = re.compile(r'(?<!扣除)非经常性损益([^。；%]{0,30}?)' + _AMOUNT)
DEDUCTED_AMOUNT = re.compile(_DEDUCTED + r'([^。；%]{0,20}?)' + _AMOUNT)
# Words between the phrase and its number that make the number a change against last year, or a loss;
# 增加公司净利润约X names the amount's effect, not a change.
AMOUNT_CHANGE = re.compile(r'较|比|(?:增加|减少|增长|下降|改善|减亏|增亏)[约了为]?\s*$')
AMOUNT_RISE = re.compile(r'增加|增长|上升|改善|减亏')
AMOUNT_FALL = re.compile(r'减少|下降|增亏')
AMOUNT_LOSS = re.compile(r'亏损|损失')
# A comma may only lead straight into the comparison; another clause brings its own metric (…，营业收入同比下降20%).
DEDUCTED_YOY = re.compile(_DEDUCTED + r'(?:[^。；，,]|(?<=\d),(?=\d)|[，,](?=\s*(?:同比|[与较比]))){0,40}?'
                          r'(?:同比|[比较]上年同期)(增长|增加|上升|上涨|下降|减少|变动)[约为了]?\s*'
                          + _NUM + r'%(?:\s*' + _TO + _NUM + r'%)?')
# A loss immediately qualifying the same percentage (not a loss attributed to another metric or period).
YOY_THEN_LOSS = re.compile(r'\s*[，,]?\s*(?:但|预计|仍|本期|将|为)*亏损[约为：:\s]*' + _AMOUNT)
# 比上年同期 and 与上年同期相比 compare against last year without naming it as the period of a figure.
PRIOR_PERIOD = re.compile(r'(?<![比较与])(?:上年同期|去年同期|上年|去年|上期)|(?<![比较与年])同期')
CURRENT_PERIOD = re.compile(r'本期|本报告期|报告期内|当期|本年|预计')
FORECAST_TITLE = re.compile('业绩预告|业绩快报|业绩修正|业绩预亏|业绩预减|业绩预盈|业绩预增')
# Unquantified one-off gains named as a main or large driver of the profit change; a loss is no gain.
ONE_OFF_DRIVER = re.compile(r'(?:资产处置|处置[^。；]{0,6}(?:资产|股权|子公司|土地)|(?:股权|资产|土地)转让|转让[^。；]{0,8}股权'
                            r'|土地收储|拆迁补偿|搬迁补偿|政府补助|公允价值变动|执行款|债务重组|业绩补偿)(?![^。；，]{0,4}损失)')
# Sentences listing what the non-recurring items consist of describe composition, not a driver.
ONE_OFF_COMPOSITION = re.compile(r'非经常性损益主要(?:来源|来自|为|包括|构成|由)')
ONE_OFF_WEIGHT = re.compile(r'主要|较大|大幅|显著')
_WAN = {'万元': 1.0, '亿元': 1e4}

CNINFO_PERIODIC_CATEGORY = sources.PERIODIC_CATEGORY
CNINFO_SKIP_WORDS = (*sources.PERIODIC_SKIP_WORDS, "说明会")
CNINFO_MAX_PAGES = 100
MAX_PERIODIC_FETCHES = 60
TIME_BUDGET_SECONDS = 45.0
# The slow lane stays clear for the closing run's scan, submitted at 21:00.
DISCLOSURE_PRIORITY_HOURS = (20, 21)

QUARTER_INDEX = {q: i + 1 for i, q in enumerate(QUARTER_ENDS)}
SOURCE_PRIORITY = {"forecast": 0, "express": 1, "periodic": 2}

INDICATOR_FIELDS = "ts_code,ann_date,end_date,profit_dedt,dt_netprofit_yoy,netprofit_yoy,update_flag"
INCOME_FIELDS = "ts_code,ann_date,f_ann_date,end_date,report_type,n_income_attr_p,n_income,update_flag"

_next_tick = 0.0
_last_periodic = ""


def _finite(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _iso_period(raw: object) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        iso = disclosure_checks._day(text)
    except companies.SourceError:
        return None
    return iso if iso[5:] in QUARTER_INDEX else None


def _compact_day(value: object) -> str | None:
    text = str(value or "").strip()
    try:
        if "-" in text:
            return date.fromisoformat(text[:10]).strftime("%Y%m%d")
        if len(text) == 8 and text.isdigit():
            datetime.strptime(text, "%Y%m%d")
            return text
    except ValueError:
        return None
    return None


def load_eligible_pool(conn) -> tuple[str | None, dict[str, dict]]:
    """Load `U`: status == 'ok' rows from latest frozen batch, filtered by active policy `untradable_boards`."""
    row = conn.execute(
        "SELECT id, as_of, rule, universe FROM batches WHERE json_type(groups, '$.Q20') IS NOT NULL ORDER BY as_of DESC, id DESC LIMIT 1"
    ).fetchone()
    if row is None or not row["universe"]:
        return None, {}
    untradable = state.untradable_boards(conn)
    rule = json.loads(row["rule"])
    universe = json.loads(row["universe"])
    raw_rows = list(universe.get("rows") or [])
    if isinstance(universe.get("small"), dict):
        raw_rows.extend(universe["small"].get("rows") or [])
    pool: dict[str, dict] = {}
    for entry in raw_rows:
        if not isinstance(entry, dict) or entry.get("status") != "ok":
            continue
        try:
            code = stock_codes.normalize_key(entry.get("code"))
        except ValueError:
            continue
        if not boards.advisable(code, untradable):
            continue
        # Earlier batches only persisted the flag on seats. Evaluate their other U members at the frozen cutoff.
        flag = entry["windfall"] if "windfall" in entry else windfall(entry, rule)
        pool.setdefault(code, entry | {"company_key": code, "windfall": flag})
    return row["as_of"], pool


def excluded_companies(conn) -> tuple[dict[str, str], set[str]]:
    """Return (blind formal report max coverage per code, codes with queued/running research)."""
    covered = dict(conn.execute(f"""
        SELECT r.company_key, MAX(COALESCE(r.coverage, r.period)) AS coverage_day
        FROM reports r JOIN runs u ON u.id = r.run_id WHERE {research_queries.BLIND_FORMAL_REPORT}
        GROUP BY r.company_key HAVING length(coverage_day) > 0
    """))
    return covered, research_queries.active_research_codes(conn)


def submitted_state(conn, lookback_days: list[str], codes, *, today_iso: str) -> tuple[set[tuple[str, str]], int]:
    """Return `(submitted_events, daily_used)` for `event-discovery` across `lookback_days`."""
    key_to_event = {
        research_queries.request_key(REQUESTER, f"{day}:{code}"): (day, code)
        for day in lookback_days
        for code in codes
    }
    rows = conn.execute(
        "SELECT request_id, substr(created_at, 1, 10) AS created_day "
        "FROM runs WHERE kind='research' AND (request_id IN (SELECT value FROM json_each(?)) "
        "OR (request_id GLOB 'ready:*' AND created_at >= ?))",
        (json.dumps(list(key_to_event)), today_iso),
    ).fetchall()
    submitted_events = {key_to_event[row["request_id"]] for row in rows if row["request_id"] in key_to_event}
    daily_used = sum(1 for row in rows if (row["created_day"] or "") >= today_iso)
    return submitted_events, daily_used


def _fetch_market_values(pro, trade_day: str) -> dict[str, float]:
    """Whole-market total market cap in 亿元; market.query owns historical caching."""
    frame = market.retrying_query(pro, "daily_basic", trade_date=trade_day, fields="ts_code,total_mv")
    mvs: dict[str, float] = {}
    if frame is not None and not frame.empty:
        for _, row in frame.iterrows():
            raw_code = str(row.get("ts_code") or "")
            mv_wan = _finite(row.get("total_mv"))
            if len(raw_code) >= 6 and raw_code[:6].isdigit() and mv_wan is not None and mv_wan > 0:
                mvs[raw_code[:6]] = mv_wan / 1e4
    return mvs


def _baseline_growth(u_row: dict) -> float:
    return max(0.0, _finite(u_row.get("growth")) or 0.0)


def _strength(yoy: float, acceleration: float, dynamic_pe: float) -> float:
    return round(min(yoy, MAX_YOY_CAP) + 0.5 * min(acceleration, MAX_YOY_CAP) - 0.01 * dynamic_pe, 6)


def _earnings_growth(current, prior, *, loss_floor):
    if prior > 0:
        return (current - prior) / prior
    return min((current - prior) / max(abs(prior), loss_floor), MAX_YOY_CAP)


def _signal(code, u_row, source, period, announced, profit_yi, yoy, acceleration, mv_yi, annual_profit_yi):
    dynamic_pe = mv_yi / annual_profit_yi
    if not 0 < dynamic_pe <= MAX_DYNAMIC_PE:
        return None
    return {
        "code": code, "name": str(u_row.get("name") or code), "source": source,
        "period": period, "announced": announced, "profit_yi": round(profit_yi, 4),
        "yoy": round(yoy, 4), "acceleration": round(acceleration, 4),
        "dynamic_pe": round(dynamic_pe, 2), "annual_profit_yi": annual_profit_yi,
        "strength": _strength(yoy, acceleration, dynamic_pe), "rc_count": 0,
    }


def _eval_cumulative_inflection(code: str, u_row: dict, source: str, period: str, announced: str,
                                profit_yi: float, last_yi: float, mv_yi_override: float | None) -> dict | None:
    """Evaluate Signal A from cumulative forecast midpoint or express net profit."""
    if profit_yi <= 0 or last_yi == 0:
        return None
    mv_yi = mv_yi_override if (mv_yi_override is not None and mv_yi_override > 0) else _finite(u_row.get("total_mv_yi"))
    if mv_yi is None or mv_yi <= 0:
        return None
    yoy = _earnings_growth(profit_yi, last_yi, loss_floor=0.1)

    acceleration = yoy - _baseline_growth(u_row)
    if yoy < MIN_YOY or acceleration < MIN_ACCELERATION:
        return None
    dedt_series = u_row.get("profit_dedt") or []
    last_dedt = _finite(dedt_series[-1]) if dedt_series else None
    last_annual_yi = (last_dedt / 1e8) if last_dedt is not None else None
    q_num = QUARTER_INDEX[period[5:]]
    if q_num == 4:
        implied_annual_yi = profit_yi
    elif last_yi > 0 and last_annual_yi is not None and last_annual_yi > 0:
        # Scale prior full-year deduct-profit proportionally to YTD growth (dimensionless ratio).
        implied_annual_yi = last_annual_yi * min(profit_yi / last_yi, 1.0 + MAX_YOY_CAP)
    else:
        implied_annual_yi = profit_yi * (4 / q_num)
    if implied_annual_yi <= 0:
        return None

    return _signal(code, u_row, source, period, announced, profit_yi, yoy, acceleration, mv_yi, implied_annual_yi)


def _latest_market_rows(rows: list[dict], pool: dict[str, dict], covered: dict[str, str], excluded: set[str],
                        trade_day: str | Iterable[str], *, submitted_events: set[tuple[str, str]] | None = None,
                        recent_blind_days: dict[str, str] | None = None) -> dict[tuple[str, str], dict]:
    days = {trade_day} if isinstance(trade_day, str) else set(trade_day)
    latest: dict[tuple[str, str], dict] = {}
    for row in rows:
        ann_day = _compact_day(row.get("ann_date"))
        if ann_day is None or ann_day not in days:
            continue
        raw_code = str(row.get("ts_code") or "")
        code = raw_code[:6]
        if len(code) < 6 or not code.isdigit() or code not in pool or code in excluded:
            continue
        if submitted_events and (ann_day, code) in submitted_events:
            continue
        announced_iso = disclosure_checks._day(ann_day)
        if recent_blind_days and recent_blind_days.get(code, "") >= announced_iso:
            continue
        period = _iso_period(row.get("end_date"))
        if period is None or covered.get(code, "") >= period:
            continue
        key = (code, period)
        prev = latest.get(key)
        cur_rank = (ann_day, str(row.get("update_flag") or ""))
        if prev is None or cur_rank >= (_compact_day(prev.get("ann_date")) or "", str(prev.get("update_flag") or "")):
            latest[key] = row
    return latest


def _period_matches(pattern: re.Pattern, text: str, *, prior_year: bool = False):
    starts = [0, *(i + 1 for i, ch in enumerate(text) if ch in "。；")]
    for m in pattern.finditer(text):
        prefix = text[max(b for b in starts if b <= m.start()):m.start()]
        prior = list(PRIOR_PERIOD.finditer(prefix))
        current = list(CURRENT_PERIOD.finditer(prefix))
        is_prior = bool(prior and (not current or prior[-1].end() > current[-1].end()))
        if is_prior == prior_year and (not prior_year or prior[-1].group() in ('上年同期', '去年同期')):
            yield m


def _amount_wan(pattern: re.Pattern, text: str, *, prior_year: bool = False) -> tuple[float, bool] | None:
    """Signed midpoint (万元) and whether it is a change, from the requested period."""
    for m in _period_matches(pattern, text, prior_year=prior_year):
        gap, low, low_unit, high, high_unit = m.groups()
        clause = re.split(r'[，,]', gap)[-1]
        if PRIOR_PERIOD.search(clause):
            continue
        values = [float(low.replace(',', '')) * _WAN[low_unit or high_unit]]
        if high is not None:
            values.append(float(high.replace(',', '')) * _WAN[high_unit])
        amount = sum(values) / len(values)
        if not AMOUNT_CHANGE.search(clause):
            return (-abs(amount) if AMOUNT_LOSS.search(clause) else amount), False
        if AMOUNT_FALL.search(clause):
            return -amount, True
        if AMOUNT_RISE.search(clause):
            return amount, True
    return None


def _prior_deducted_wan(u_row: dict, period: str) -> float | None:
    """Prior full-year deducted profit from the frozen pool, when the forecast covers a full year."""
    if not period.endswith("12-31"):
        return None
    years = [str(y) for y in u_row.get("years") or []]
    prior = str(int(period[:4]) - 1)
    if prior not in years:
        return None
    idx = years.index(prior)
    series = u_row.get("profit_dedt") or []
    if idx >= len(series):
        return None
    value = _finite(series[idx])
    return None if value is None else value / 1e4


def _forecast_text(row: dict) -> str:
    return f"{row.get('change_reason') or ''}。{row.get('summary') or ''}"


def forecast_deducted_yoy(row: dict, period: str, mid_wan: float, last_wan: float, u_row: dict) -> float | None:
    """Deducted YoY a forecast states or implies, or None when its text or same-basis prior gives no answer.

    Current amounts decide the sign even when a YoY is stated. A qualifying stated YoY needs
    positive current profit or a positive same-period base. -inf rejects an ineligible disclosure;
    None means the note gives no usable deducted-growth comparison.
    """
    text = _forecast_text(row)
    stated = next(_period_matches(DEDUCTED_YOY, text), None)
    base = _prior_deducted_wan(u_row, period)
    if stated and (prior := _amount_wan(DEDUCTED_AMOUNT, text, prior_year=True)) and not prior[1]:
        base = prior[0]
    deducted = None
    if found := _amount_wan(DEDUCTED_AMOUNT, text):
        amount, change = found
        if not change:
            deducted = amount
        elif base is not None:
            deducted = base + amount
    if found := _amount_wan(NONRECURRING_AMOUNT, text):
        amount, change = found
        implied = mid_wan - amount
        if change:
            implied = base + implied - last_wan if base is not None else None
        if implied is not None and implied <= 0:
            return -math.inf
        if deducted is None:
            deducted = implied
    if deducted is not None and deducted <= 0:
        return -math.inf
    if stated:
        if YOY_THEN_LOSS.match(text, stated.end()):
            return -math.inf
        direction, low, high = stated.groups()
        values = [float(v.replace(',', '')) for v in (low, high) if v is not None]
        yoy = sum(values) / len(values) / 100 * (-1 if direction in ("下降", "减少") else 1)
        if yoy >= MIN_DEDUCTED_YOY and deducted is None and (base is None or base <= 0):
            return -math.inf
        return yoy
    if deducted is None or base is None:
        return None
    return (deducted - base) / base if base > 0 else math.inf


def forecast_one_off(row: dict) -> bool:
    """A one-off gain named as a main or large driver of the change, without an amount."""
    return any(ONE_OFF_DRIVER.search(s) and ONE_OFF_WEIGHT.search(s) and not ONE_OFF_COMPOSITION.search(s)
               for s in re.split(r'[。；]', _forecast_text(row)))


def _evaluate_market_rows(source: str, rows: list[dict], pool: dict[str, dict], covered: dict[str, str],
                          excluded: set[str], trade_day: str | Iterable[str], *,
                          submitted_events: set[tuple[str, str]] | None = None,
                          recent_blind_days: dict[str, str] | None = None,
                          mv_overrides: dict[str, float] | None = None) -> list[dict]:
    """Evaluate the latest eligible forecast or express rows at their disclosed market cap."""
    latest = _latest_market_rows(rows, pool, covered, excluded, trade_day,
                                 submitted_events=submitted_events, recent_blind_days=recent_blind_days)
    candidates = []
    for (code, period), row in latest.items():
        if source == "forecast":
            low, high = _finite(row.get("net_profit_min")), _finite(row.get("net_profit_max"))
            last_wan = _finite(row.get("last_parent_net"))
            if low is None or high is None or low / 1e4 <= 0 or low > high or last_wan is None:
                continue
            mid_wan = (low + high) / 2.0
            profit, prior = mid_wan / 1e4, last_wan / 1e4
        else:
            current, previous = _finite(row.get("n_income")), _finite(row.get("yoy_net_profit"))
            if current is None or previous is None:
                continue
            profit, prior = current / 1e8, previous / 1e8
        announced = disclosure_checks._day(_compact_day(row.get("ann_date")))
        cand = _eval_cumulative_inflection(code, pool[code], source, period, announced, profit, prior,
                                          (mv_overrides or {}).get(code))
        if cand is None:
            continue
        if source == "forecast":
            deducted_yoy = forecast_deducted_yoy(row, period, mid_wan, last_wan, pool[code])
            if deducted_yoy is not None and not (deducted_yoy >= MIN_DEDUCTED_YOY):
                continue
            if deducted_yoy is not None and deducted_yoy < cand["yoy"]:
                acceleration = deducted_yoy - _baseline_growth(pool[code])
                cand.update(deducted_yoy=round(deducted_yoy, 4),
                            strength=_strength(deducted_yoy, acceleration, cand["dynamic_pe"]))
            cand["one_off"] = deducted_yoy is None and forecast_one_off(row)
        candidates.append(cand)
    return candidates


evaluate_forecast_rows = partial(_evaluate_market_rows, "forecast")
evaluate_express_rows = partial(_evaluate_market_rows, "express")


def _series_by_period(frame: pd.DataFrame, *, consolidated: bool, as_of: str) -> dict[str, float]:
    column = "profit_dedt"
    if consolidated:
        column = "n_income_attr_p" if "n_income_attr_p" in frame else "n_income"
    if frame.empty or not {"ann_date", "end_date", column} <= set(frame):
        return {}
    compact = frame.get("f_ann_date", frame["ann_date"]).fillna(frame["ann_date"]).map(_compact_day)
    work = frame[compact.notna() & (compact <= as_of)].copy()
    work["end_date"] = work["end_date"].map(_iso_period)
    dedup = material._latest_rows(work.dropna(subset=["end_date"]), consolidated=consolidated and "report_type" in work)
    return {str(period): value for period, raw in dedup[column].items() if (value := _finite(raw)) is not None}


def _single_quarter(series: dict[str, float], period: str) -> float | None:
    cur = series.get(period)
    q_end = period[5:]
    if cur is None or q_end == "03-31":
        return cur
    prev = series.get(_previous_quarter(period)) if q_end in QUARTER_INDEX else None
    return cur - prev if prev is not None else None


def _previous_quarter(period: str) -> str:
    year = int(period[:4])
    idx = QUARTER_INDEX[period[5:]] - 1
    return f"{year - 1}-12-31" if idx == 0 else f"{year}-{QUARTER_ENDS[idx - 1]}"


def _ttm_value(series: dict[str, float], period: str) -> float | None:
    cur = series.get(period)
    q_end = period[5:]
    if cur is None or q_end == "12-31":
        return cur
    year = int(period[:4])
    prev_fy = series.get(f"{year - 1}-12-31")
    prev_same = series.get(f"{year - 1}-{q_end}")
    return cur + prev_fy - prev_same if prev_fy is not None and prev_same is not None else None


def _quarter_pair(series, period):
    current = _single_quarter(series, period)
    prior = _single_quarter(series, f"{int(period[:4]) - 1}{period[4:]}") if current is not None else None
    return current, prior


def _periodic_series(pro, window, period, as_of, *, income):
    """Re-fetch only the cached table missing a required quarter or TTM input."""
    series = partial(_series_by_period, consolidated=income, as_of=as_of)

    def complete(frame):
        values = series(frame)
        current, prior = _quarter_pair(values, period)
        return current is not None and (current <= 0 or prior is not None and (
            not income or _ttm_value(values, period) is not None))

    api, fields = ("income", INCOME_FIELDS) if income else ("fina_indicator", INDICATOR_FIELDS)
    return series(market.retrying_query(pro, api, fields=fields, accept_cached=complete, **window))


def _periodic_signal(pro, code, u_row, period, announced, trade_day, mv_yi, *, before_fetch=None):
    mv_yi = mv_yi or _finite(u_row.get("total_mv_yi"))
    if mv_yi is None or mv_yi <= 0:
        return None
    window = dict(before_fetch=before_fetch, ts_code=stock_codes.to_tushare_stock_code(code),
                  start_date=f"{int(trade_day[:4]) - 3}0101", end_date=trade_day)
    fetch = partial(_periodic_series, pro, window, period, _compact_day(announced))
    current, prior = _quarter_pair(fetch(income=False), period)
    if current is None or current <= 0 or prior is None or prior > 0 and (current - prior) / prior < MIN_DEDUCTED_YOY:
        return None
    np_map = fetch(income=True)
    sq_np, sq_np_prev = _quarter_pair(np_map, period)
    if sq_np is None or sq_np <= 0 or sq_np_prev is None:
        return None
    yoy = _earnings_growth(sq_np, sq_np_prev, loss_floor=1e7)

    prior_q = _previous_quarter(period)
    prior, base = _quarter_pair(np_map, prior_q)
    if prior is not None and base is not None and base > 0 and yoy < (prior - base) / base - 0.05:
        return None

    acceleration = yoy - _baseline_growth(u_row)
    if yoy < MIN_YOY or acceleration < MIN_ACCELERATION:
        return None
    ttm_np = _ttm_value(np_map, period)
    if ttm_np is None or ttm_np <= 0:
        return None
    return _signal(code, u_row, "periodic", period, announced, sq_np / 1e8, yoy, acceleration, mv_yi, ttm_np / 1e8)


def match_cninfo_periodic(raw_rows: list[dict], pool: dict[str, dict], covered: dict[str, str],
                          excluded: set[str], day_iso: str, *, submitted_events: set[tuple[str, str]] | None = None,
                          recent_blind_days: dict[str, str] | None = None) -> dict[str, dict]:
    """Intersect whole-market cninfo periodic announcements with eligible `U`."""
    matched: dict[str, dict] = {}
    for raw in raw_rows:
        raw_code = str(raw.get("secCode") or "")
        try:
            code = stock_codes.normalize_key(raw_code)
        except ValueError:
            continue
        if code not in pool or code in excluded:
            continue
        title = re.sub(r"<[^>]+>", "", str(raw.get("announcementTitle") or ""))
        if not title or any(word in title for word in CNINFO_SKIP_WORDS):
            continue
        period = _iso_period(period_of(title) or sources.title_period(title))
        if period is None or covered.get(code, "") >= period:
            continue
        ts = raw.get("announcementTime")
        try:
            announced = day_iso if ts is None else sources.announcement_day(ts)
        except sources.SourceError:
            log.warning("event_discovery cninfo %s invalid announcementTime", code)
            continue
        ann_compact = _compact_day(announced)
        if submitted_events and ann_compact and (ann_compact, code) in submitted_events:
            continue
        if recent_blind_days and recent_blind_days.get(code, "") >= announced:
            continue
        prev = matched.get(code)
        if prev is None or (period, announced) > (prev["period"], prev["announced"]):
            matched[code] = {"code": code, "period": period, "announced": announced, "title": title}
    return matched


def fetch_cninfo_periodic(
    day_iso: str, *, end_iso: str | None = None, session=None, max_pages: int = CNINFO_MAX_PAGES
) -> tuple[list[dict], bool]:
    """Query cninfo whole-market periodic announcements for a calendar window."""
    window_end = end_iso or day_iso
    try:
        rows, truncated = cninfo_disclosures.query_announcements(
            since=day_iso, until=window_end, stock="", query="", category=CNINFO_PERIODIC_CATEGORY,
            page_size=sources.ANNOUNCEMENT_PAGE_SIZE, max_pages=max_pages, session=session,
        )
    except ValueError as exc:
        raise companies.SourceError(str(exc)) from exc
    if truncated:
        log.warning("event_discovery cninfo periodic %s~%s truncated at max_pages=%s", day_iso, window_end, max_pages)
    return rows, truncated


class _Deferred(Exception):
    """No new upstream company may start in this window."""


def _periodic_batch(pro, matched, pool, mv_overrides, trade_day, now):
    """Yield each evaluated company with its signal or None; one put off or failed is not evaluated.

    Rotate only cache misses. Fully cached companies always compete for today's seats.
    """
    deadline = time.monotonic() + TIME_BUDGET_SECONDS
    admitted = set()
    closed = False

    def admit(code):
        global _last_periodic
        nonlocal closed
        if code in admitted:
            return
        closed = (closed or len(admitted) >= MAX_PERIODIC_FETCHES or time.monotonic() >= deadline
                  or (now or datetime.now(db.SHANGHAI)).hour in DISCLOSURE_PRIORITY_HOURS)
        if closed:
            raise _Deferred
        admitted.add(code)
        _last_periodic = code

    codes = sorted(matched)
    start = bisect_right(codes, _last_periodic)
    for code in codes[start:] + codes[:start]:
        info = matched[code]
        try:
            cand = _periodic_signal(pro, code, pool[code], info["period"], info["announced"],
                                    trade_day, mv_overrides.get(code), before_fetch=partial(admit, code))
            yield code, cand
        except _Deferred:
            continue
        except market.ScreenError as exc:
            log.warning("event_discovery periodic %s %s failed: %s", code, info["period"], market.redact_error(exc))


def _dedup_candidates(candidates: list[dict]) -> dict[str, dict]:
    merged: dict[str, dict] = {}
    for item in candidates:
        prev = merged.get(item["code"])
        if prev is None or (SOURCE_PRIORITY[item["source"]], item["strength"]) > (
            SOURCE_PRIORITY[prev["source"]], prev["strength"]
        ):
            merged[item["code"]] = item
    return merged


def report_rc_counts(rows: list[dict]) -> dict[str, int]:
    """Distinct `(org_name, report_date)` count per 6-digit code in 90-day `report_rc` rows."""
    seen: dict[str, set[tuple[str, str]]] = {}
    for row in rows:
        raw_code = str(row.get("ts_code") or "")
        if len(raw_code) < 6 or not raw_code[:6].isdigit():
            continue
        org = str(row.get("org_name") or "").strip()
        day = str(row.get("report_date") or "").strip()
        if not org or not day:
            continue
        seen.setdefault(raw_code[:6], set()).add((org, day))
    return {code: len(items) for code, items in seen.items()}


def rank_candidates(candidates: list[dict], rc_counts: dict[str, int] | None = None) -> list[dict]:
    """Deduplicate by company, rank clean forecasts first, then break strength ties by low 90-day report_rc."""
    rc_counts = rc_counts or {}
    merged = _dedup_candidates(candidates)
    ranked = [item | {"rc_count": rc_counts.get(item["code"], item.get("rc_count", 0))} for item in merged.values()]
    return sorted(ranked, key=lambda c: (c.get("one_off", False), -round(c["strength"], 2), c["rc_count"], c["code"]))


def discover(conn, trade_day: str, *, lookback_days: list[str] | None = None, today_iso: str | None = None,
             now: datetime | None = None, pro=None, activity: dict | None = None) -> tuple[list[dict], int]:
    """Run Signal A discovery across `lookback_days`; returns `(ranked_candidates, daily_used)`.

    `activity` receives what was looked at, so an empty result can be told from a source that failed.
    """
    _, pool = load_eligible_pool(conn)
    days = sorted(set(lookback_days or [trade_day]))
    today_str = today_iso or (now.date().isoformat() if now else date.today().isoformat())
    submitted_events, daily_used = submitted_state(conn, days, pool.keys(), today_iso=today_str)
    if not pool or daily_used >= DAILY_CAP:
        return [], daily_used

    covered, excluded = excluded_companies(conn)
    filters = dict(submitted_events=submitted_events, recent_blind_days=research_queries.recent_blind_run_days(conn))
    pro = pro or market.client()

    try:
        mv_overrides = _fetch_market_values(pro, trade_day)
    except market.ScreenError as exc:
        log.warning("event_discovery daily_basic %s failed (using pool MV): %s", trade_day, market.redact_error(exc))
        mv_overrides = {}

    candidates: list[dict] = []
    disclosed: set[str] = set()
    evaluated: set[str] = set()
    failures = 0
    for api, evaluator in (("forecast", evaluate_forecast_rows), ("express", evaluate_express_rows)):
        all_rows: list[dict] = []
        for query_day in days:
            try:
                frame = market.retrying_query(pro, api, ann_date=query_day)
                if not frame.empty:
                    all_rows.extend(market.frame_records(frame))
            except market.ScreenError as exc:
                failures += 1
                log.warning("event_discovery %s %s failed: %s", api, query_day, market.redact_error(exc))
        if all_rows:
            disclosed |= {str(row.get("ts_code") or "")[:6] for row in all_rows} & pool.keys()
            evaluated |= disclosed
            candidates.extend(evaluator(all_rows, pool, covered, excluded, days, mv_overrides=mv_overrides, **filters))

    start_iso = disclosure_checks._day(days[0])
    end_iso = disclosure_checks._day(days[-1])
    try:
        raw_periodic, truncated = fetch_cninfo_periodic(start_iso, end_iso=end_iso)
        if truncated:
            failures += 1
            log.warning("event_discovery cninfo window %s~%s partial results may miss late filings", start_iso, end_iso)
        matched = match_cninfo_periodic(raw_periodic, pool, covered, excluded, end_iso, **filters)
    except (companies.SourceError, ProviderTransportError) as exc:
        failures += 1
        log.warning("event_discovery cninfo %s~%s failed: %s", start_iso, end_iso, market.redact_error(exc))
        matched = {}

    for code, candidate in _periodic_batch(pro, matched, pool, mv_overrides, trade_day, now):
        evaluated.add(code)
        if candidate is not None:
            candidates.append(candidate)
    fresh = _dedup_candidates(candidates)
    recent = filters["recent_blind_days"]
    for code, waiting in _backlog(today_str).items():
        # The current window speaks for itself; research or a covering report since the disclosure settles the rest.
        if code in evaluated or code not in pool or code in excluded:
            continue
        if recent.get(code, "") >= waiting["announced"] or covered.get(code, "") >= waiting["period"]:
            continue
        if (repriced := _repriced(waiting, mv_overrides.get(code))) is not None:
            candidates.append(repriced)

    merged = _dedup_candidates(candidates)
    strengths = [round(c["strength"], 2) for c in merged.values()]
    rc_counts: dict[str, int] = {}
    if len(strengths) != len(set(strengths)):
        try:
            window = sources.report_rc_window(end_iso, days=90, max_calls=0, include_rows=True)
            rc_counts = report_rc_counts(window.get("rows") or [])
        except Exception as exc:
            log.warning("event_discovery report_rc tie-breaker %s unavailable: %s", end_iso, market.redact_error(exc))

    ranked = rank_candidates(list(merged.values()), rc_counts)
    for candidate in ranked:
        candidate["windfall"] = pool[candidate["code"]]["windfall"]
    if activity is not None:
        activity.update(disclosed=sorted(disclosed | matched.keys()), failures=failures,
                        rejected=sorted(evaluated - fresh.keys()), eligible=fresh)
    return ranked, daily_used


def _record_activity(at: datetime, activity: dict) -> None:
    """Add one check to the day's tally in the disposable market cache. Losing it loses the backlog, not the window."""
    key = ACTIVITY_KEY + at.date().isoformat()
    with closing(market.tushare_connect()) as cache:
        row = cache.execute("SELECT data FROM tushare_cache WHERE key=?", (key,)).fetchone()
        day = json.loads(row[0]) if row else dict(checks=0, failures=0, disclosed=[], rejected=[], eligible={})
        day = dict(checks=day["checks"] + 1, failures=day["failures"] + activity["failures"],
                   disclosed=sorted({*day["disclosed"], *activity["disclosed"]}),
                   rejected=sorted({*day["rejected"], *activity["rejected"]} - activity["eligible"].keys()),
                   eligible={code: c for code, c in day["eligible"].items() if code not in activity["rejected"]}
                   | activity["eligible"], checked_at=at.isoformat())
        cache.execute("INSERT OR REPLACE INTO tushare_cache VALUES (?,?,?)", (key, json.dumps(day), at.isoformat()))


def _activity_days(today: date, count: int) -> list[dict]:
    """The recorded days among the last `count`, oldest first."""
    keys = [ACTIVITY_KEY + (today - timedelta(days=n)).isoformat() for n in range(count - 1, -1, -1)]
    with closing(market.tushare_connect()) as cache:
        rows = [cache.execute("SELECT data FROM tushare_cache WHERE key=?", (key,)).fetchone() for key in keys]
    return [json.loads(row[0]) for row in rows if row]


def _standing(days: list[dict]) -> dict[str, dict]:
    """Each company's newest signal, dropped once a later disclosure of its own no longer carries one."""
    standing: dict[str, dict] = {}
    for day in days:
        for code in day["rejected"]:
            standing.pop(code, None)
        standing |= day["eligible"]
    return standing


def _backlog(today_iso: str) -> dict[str, dict]:
    today = date.fromisoformat(today_iso)
    since = (today - timedelta(days=BACKLOG_DAYS)).isoformat()
    # A disclosure stays in the window for days after its announcement, so the first record can be no older than it.
    return {code: c for code, c in _standing(_activity_days(today, BACKLOG_DAYS + 1)).items() if c["announced"] >= since}


def _repriced(candidate: dict, mv_yi: float | None) -> dict | None:
    """The saved signal at today's market value; without a quote it keeps the multiple it was found at."""
    if mv_yi is None:
        return candidate
    dynamic_pe = round(mv_yi / candidate["annual_profit_yi"], 2)
    if dynamic_pe > MAX_DYNAMIC_PE:
        return None
    return candidate | dict(dynamic_pe=dynamic_pe,
                            strength=round(candidate["strength"] + 0.01 * (candidate["dynamic_pe"] - dynamic_pe), 6))


def weekly_activity(conn, *, at: str | None = None) -> dict:
    """What a week of checks found, who still waits for a seat, and whose wait ran out this week."""
    today = datetime.fromisoformat(at or db.now()).date()
    if not (days := _activity_days(today, 7)):
        return dict(checks=0)
    researched = research_queries.recent_blind_run_days(conn)

    def open_(candidates):
        return {code for code, c in candidates.items() if researched.get(code, "") < c["announced"]}

    eligible = {code: c for day in days for code, c in day["eligible"].items()}
    standing = _standing(_activity_days(today, BACKLOG_DAYS + 8))
    waiting = open_(standing) & _backlog(today.isoformat()).keys()
    return dict(checks=sum(day["checks"] for day in days), failures=sum(day["failures"] for day in days),
                checked_at=days[-1]["checked_at"], disclosed=len({code for day in days for code in day["disclosed"]}),
                eligible=len(eligible), researched=len(eligible) - len(open_(eligible)), waiting=len(waiting),
                missed=sorted(open_(standing) - waiting))


def recent_trade_days(pro, at: datetime) -> list[str]:
    today = at.date()
    days = market.trade_days(pro, (today - timedelta(days=20)).strftime("%Y%m%d"), today.strftime("%Y%m%d"))
    return days[-LOOKBACK_TRADE_DAYS:]


def _queue_ready(conn, codes: list[str], day: date, pro, *, now_iso: str | None = None) -> bool:
    compact = day.strftime("%Y%m%d")
    bars = market.full_table(pro, "daily", trade_date=compact, fields="ts_code,trade_date,close")
    closes = bars.loc[bars["trade_date"].eq(compact), "close"].to_dict()
    if not closes:
        return False
    def exclusions():
        untradable = state.untradable_boards(conn)
        account = ledger.verified_bound_account(conn)
        held = set(ledger.holding_codes(conn, account))
        return held | research_queries.active_research_codes(conn), untradable

    with db.transaction(conn, immediate=False):
        blocked, untradable = exclusions()
        history = research_queries.ScanHistory(conn)
        now = now_iso or db.now()
        due = []
        for code in codes:
            close = closes.get(stock_codes.to_tushare_stock_code(code))
            if close is None or code in blocked or not boards.advisable(code, untradable):
                continue
            card = research_queries.card_or_none(conn, code, history=history)
            if card is None or card["status"] != "有效":
                continue
            evidence = ready_set.period_evidence(conn, card, day)
            if not evidence.needs_check(close) or not (request_id := evidence.auto_check_key(conn, code, now)):
                continue
            due.append((float(close) / evidence.cards[0]['threshold'], code, request_id, card["name"], card["report_id"]))
        if not due:
            return False
        _, code, request_id, name, first_report = min(due)
    with db.transaction(conn):
        # Holdings, board permissions and exclusions may change while the scan ran outside the write lock.
        blocked, untradable = exclusions()
        if (code in blocked or not boards.advisable(code, untradable)
                or conn.execute("SELECT 1 FROM runs WHERE request_id=?", (request_id,)).fetchone()):
            return False
        # A second publication or unresolved disclosure can also land between the two transactions.
        latest = research_queries.card_or_none(conn, code)
        if latest is None or latest['report_id'] != first_report or latest['status'] != '有效':
            return False
        run_id = research_queries.enqueue_blind_run(conn, request_id, code=code, name=name, run_request=BlindSecondCheckRun())
        log.info("event_discovery queued blind rerun %s for %s on %s", run_id, request_id, day)
        return True


def _trigger_events(best: dict, *, announcements=None, as_of: date | None = None) -> list[dict]:
    """Best-effort lookup of the cninfo announcement matching a Signal A forecast or express trigger."""
    if best.get("source") not in ("forecast", "express"):
        return []
    days = max(14, min(550, (as_of - date.fromisoformat(best["announced"])).days + 5)) if as_of is not None else 14
    try:
        docs, _ = (announcements or sources.announcements)(best["code"], days=days)
    except Exception as exc:
        log.warning("event_discovery cninfo lookup %s %s failed: %s", best["code"], best["announced"], market.redact_error(exc))
        return []
    matches = [doc for doc in docs if doc.url and doc.announced == best["announced"]
               and FORECAST_TITLE.search(doc.title)
               and material.estimate_source(doc.title) == best["source"] and period_of(doc.title) == best["period"]]
    if not matches:
        return []
    chosen = max(matches, key=lambda d: (any(w in d.title for w in ("修正", "修订", "更新", "更正")), d.url))
    return [{"id": 0, "code": best["code"], "title": chosen.title, "announced": chosen.announced, "url": chosen.url, "kind": "forecast"}]


def _queue_new(conn, latest_day: str, lookback_days: list[str], today_iso: str, at: datetime,
               now: datetime | None, pro) -> bool:
    """Queue the strongest newly disclosed earnings inflection."""
    activity: dict = {}
    ranked, daily_used = discover(
        conn, latest_day, lookback_days=lookback_days, today_iso=today_iso, now=now, pro=pro, activity=activity,
    )
    if activity:
        _record_activity(at, activity)
    if not ranked or daily_used >= DAILY_CAP:
        return False
    best = ranked[0]
    ann_compact = best["announced"].replace("-", "")
    trigger = DiscoveryTrigger.model_validate({k: best[k] for k in DiscoveryTrigger.model_fields if k in best})
    frozen_events = [PublicDisclosureEvent.model_validate(e) for e in _trigger_events(best, as_of=at.date())]
    run_id = research_queries.enqueue_blind_run(
        conn, f"{ann_compact}:{best['code']}", code=best["code"], name=best["name"], requester=REQUESTER,
        run_request=DiscoveryScreenRun(trigger=trigger, events=frozen_events),
    )
    log.info(
        "event_discovery queued run %s for %s (%s) on %s (ann=%s): source=%s period=%s yoy=%.1f%% acc=%.1fpp pe=%.1f rc=%s (used=%s/%s)",
        run_id, best["code"], best["name"], latest_day, best["announced"], best["source"], best["period"],
        best["yoy"] * 100, best["acceleration"] * 100, best["dynamic_pe"], best["rc_count"], daily_used + 1, DAILY_CAP,
    )
    return True


def tick(conn, *, now: datetime | None = None, pro=None) -> bool:
    """Queue at most one research run per idle tick within the shared daily allowance."""
    global _next_tick
    if time.monotonic() < _next_tick:
        return False
    _next_tick = time.monotonic() + COOLDOWN_SECONDS

    at = now or datetime.now(db.SHANGHAI)
    _, pool = load_eligible_pool(conn)
    card_codes = research_queries.blind_card_codes(conn)
    if not pool and not card_codes:
        return False
    pro = pro or market.client()
    trade_days = recent_trade_days(pro, at)
    if not trade_days:
        return False
    latest_day = trade_days[-1]
    start_cal = max(
        date.fromisoformat(disclosure_checks._day(trade_days[0])),
        at.date() - timedelta(days=MAX_CALENDAR_LOOKBACK_DAYS - 1),
    )
    lookback_days = [
        (start_cal + timedelta(days=offset)).strftime("%Y%m%d")
        for offset in range((at.date() - start_cal).days + 1)
    ]
    today_iso = at.date().isoformat()
    _, daily_used = submitted_state(conn, lookback_days, pool.keys(), today_iso=today_iso)
    if daily_used >= DAILY_CAP:
        return False
    close_day = (trade_days[-2] if len(trade_days) >= 2 else None) if (
        latest_day == at.strftime("%Y%m%d") and at.hour < 15
    ) else latest_day
    ready_used, = conn.execute(
        "SELECT count(*) FROM runs WHERE kind='research' AND request_id GLOB 'ready:*' AND created_at >= ?", (today_iso,)
    ).fetchone()

    def queue_ready() -> bool:
        return bool(card_codes) and close_day is not None and _queue_ready(
            conn, card_codes, date.fromisoformat(disclosure_checks._day(close_day)), pro, now_iso=at.isoformat(),
        )

    def queue_new() -> bool:
        return bool(pool) and _queue_new(conn, latest_day, lookback_days, today_iso, at, now, pro)

    order = (queue_ready, queue_new) if ready_used < READY_FIRST else (queue_new, queue_ready)
    if not any(queue() for queue in order):
        return False
    _next_tick = time.monotonic() + AFTER_QUEUE_COOLDOWN_SECONDS
    return True
