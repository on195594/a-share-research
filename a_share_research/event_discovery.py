"""Slow-lane idle discovery of earnings inflections and near-threshold blind reruns."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, timedelta
import json
import logging
import math
import re
import time

import pandas as pd

from a_share_research import companies, db, disclosure_checks, market, material, ready_set, scans, service, sources, stock_codes
from a_share_research.account import ledger
from a_share_research.core import boards
from a_share_research.prompts import render_prompt
from a_share_research.screening_factors import windfall

log = logging.getLogger(__name__)

REQUESTER = "event-discovery"
DAILY_CAP = 3
COOLDOWN_SECONDS = 1800
AFTER_QUEUE_COOLDOWN_SECONDS = 60
LOOKBACK_TRADE_DAYS = 3
MAX_CALENDAR_LOOKBACK_DAYS = 7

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
DEDUCTED_YOY = re.compile(_DEDUCTED + r'[^。；]{0,40}?(?:同比|[比较]上年同期)(增长|增加|上升|上涨|下降|减少|变动)[约为了]?\s*'
                          + _NUM + r'%(?:\s*' + _TO + _NUM + r'%)?')
# 比上年同期 and 与上年同期相比 compare against last year without naming it as the period of a figure.
PRIOR_PERIOD = re.compile(r'(?<![比较与])(?:上年同期|去年同期|上年|去年|上期)|(?<![比较与年])同期')
CURRENT_PERIOD = re.compile(r'本期|本报告期|报告期内|当期|本年|预计')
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
EVAL_CACHE_MAX = 2000
DISCLOSURE_PRIORITY_HOUR = 20

QUARTERS = ("03-31", "06-30", "09-30", "12-31")
QUARTER_INDEX = {q: i + 1 for i, q in enumerate(QUARTERS)}
PREV_QUARTER = {"06-30": "03-31", "09-30": "06-30", "12-31": "09-30"}
SOURCE_PRIORITY = {"forecast": 0, "express": 1, "periodic": 2}

INDICATOR_FIELDS = "ts_code,ann_date,end_date,profit_dedt,dt_netprofit_yoy,netprofit_yoy,update_flag"
INCOME_FIELDS = "ts_code,ann_date,f_ann_date,end_date,report_type,n_income_attr_p,n_income,update_flag"

_next_tick = 0.0
_evaluated_cache: dict[tuple[str, str, str], dict | None] = {}
_mv_cache: dict[str, dict[str, float]] = {}


def reset_cooldown() -> None:
    """Reset the in-memory tick cooldown and bounded evaluation caches (for tests)."""
    global _next_tick
    _next_tick = 0.0
    _evaluated_cache.clear()
    _mv_cache.clear()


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
    if not text:
        return None
    if "-" in text:
        try:
            return date.fromisoformat(text[:10]).strftime("%Y%m%d")
        except ValueError:
            return None
    if len(text) == 8 and text.isdigit():
        try:
            datetime.strptime(text, "%Y%m%d")
            return text
        except ValueError:
            return None
    return None


def load_eligible_pool(conn) -> tuple[str | None, dict[str, dict]]:
    """Load `U`: status == 'ok' rows from latest frozen batch, filtered by active policy `untradable_boards`."""
    row = conn.execute(
        "SELECT id, as_of, rule, universe FROM batches WHERE q20 IS NOT NULL ORDER BY as_of DESC, id DESC LIMIT 1"
    ).fetchone()
    if row is None or not row["universe"]:
        return None, {}
    untradable = service.research_untradable_boards(conn)
    rule = json.loads(row["rule"])
    universe = json.loads(row["universe"])
    raw_rows = list(universe.get("rows") or [])
    if isinstance(universe.get("small"), dict):
        raw_rows.extend(universe["small"].get("rows") or [])
    pool: dict[str, dict] = {}
    for entry in raw_rows:
        if not isinstance(entry, dict) or entry.get("status") != "ok":
            continue
        raw_code = entry.get("code")
        if not raw_code:
            continue
        try:
            code = stock_codes.normalize_key(raw_code)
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
    covered = {
        row["company_key"]: row["max_coverage"]
        for row in conn.execute(
            "SELECT r.company_key, MAX(COALESCE(r.coverage, r.period)) AS max_coverage "
            f"FROM reports r JOIN runs u ON u.id = r.run_id WHERE {db.BLIND_FORMAL_REPORT} "
            "GROUP BY r.company_key"
        )
        if row["max_coverage"]
    }
    active = {
        row["company_key"]
        for row in conn.execute("SELECT DISTINCT company_key FROM runs WHERE kind='research' AND status IN ('queued','running')")
    }
    return covered, active


def recent_blind_run_days(conn) -> dict[str, str]:
    """Latest blind research run creation date (YYYY-MM-DD) per company_key."""
    return {
        row["company_key"]: row["latest_day"]
        for row in conn.execute(
            f"SELECT u.company_key, MAX(substr(u.created_at, 1, 10)) AS latest_day "
            f"FROM runs u WHERE {db.RESEARCH_BLIND} GROUP BY u.company_key"
        )
        if row["latest_day"]
    }


def submitted_state(conn, lookback_days: list[str], codes, *, today_iso: str) -> tuple[set[tuple[str, str]], int]:
    """Return `(submitted_events, daily_used)` for `event-discovery` across `lookback_days`."""
    key_to_event = {
        service._request_key(REQUESTER, f"{day}:{code}"): (day, code)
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
    """Cached whole-market total market cap in 亿元 from TuShare `daily_basic` on `trade_day`."""
    if trade_day in _mv_cache:
        return _mv_cache[trade_day]
    frame = market.retrying_query(pro, "daily_basic", trade_date=trade_day, fields="ts_code,total_mv")
    mvs: dict[str, float] = {}
    if frame is not None and not frame.empty:
        for _, row in frame.iterrows():
            raw_code = str(row.get("ts_code") or "")
            mv_wan = _finite(row.get("total_mv"))
            if len(raw_code) >= 6 and raw_code[:6].isdigit() and mv_wan is not None and mv_wan > 0:
                mvs[raw_code[:6]] = mv_wan / 1e4
    if mvs:
        if len(_mv_cache) >= 8:
            _mv_cache.clear()
        _mv_cache[trade_day] = mvs
    return mvs


def _baseline_growth(u_row: dict) -> float:
    return max(0.0, _finite(u_row.get("growth")) or 0.0)


def _strength(yoy: float, acceleration: float, dynamic_pe: float) -> float:
    return round(min(yoy, MAX_YOY_CAP) + 0.5 * min(acceleration, MAX_YOY_CAP) - 0.01 * dynamic_pe, 6)


def _eval_cumulative_inflection(
    *,
    code: str,
    u_row: dict,
    source: str,
    period: str,
    announced: str,
    profit_yi: float,
    last_yi: float | None,
    min_profit_yi: float | None = None,
    mv_yi_override: float | None = None,
) -> dict | None:
    """Evaluate Signal A from cumulative forecast midpoint or express net profit."""
    if profit_yi <= 0 or (min_profit_yi is not None and min_profit_yi <= 0):
        return None
    if last_yi is None:
        return None
    mv_yi = mv_yi_override if (mv_yi_override is not None and mv_yi_override > 0) else _finite(u_row.get("total_mv_yi"))
    if mv_yi is None or mv_yi <= 0:
        return None
    if last_yi > 0:
        yoy = (profit_yi - last_yi) / last_yi
    elif last_yi == 0:
        return None
    else:
        # Turnaround from prior-year loss to meaningful positive profit.
        yoy = min((profit_yi - last_yi) / max(abs(last_yi), 0.1), MAX_YOY_CAP)

    baseline = _baseline_growth(u_row)
    acceleration = yoy - baseline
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

    dynamic_pe = mv_yi / implied_annual_yi
    if not (0 < dynamic_pe <= MAX_DYNAMIC_PE):
        return None

    return {
        "code": code,
        "name": str(u_row.get("name") or code),
        "source": source,
        "period": period,
        "announced": announced,
        "profit_yi": round(profit_yi, 4),
        "yoy": round(yoy, 4),
        "acceleration": round(acceleration, 4),
        "dynamic_pe": round(dynamic_pe, 2),
        "strength": _strength(yoy, acceleration, dynamic_pe),
        "rc_count": 0,
    }


def _latest_market_rows(
    rows: list[dict],
    pool: dict[str, dict],
    covered: dict[str, str],
    excluded: set[str],
    trade_day: str | Iterable[str],
    *,
    submitted_events: set[tuple[str, str]] | None = None,
    recent_blind_days: dict[str, str] | None = None,
) -> dict[tuple[str, str], dict]:
    days = {trade_day} if isinstance(trade_day, str) else set(trade_day)
    latest: dict[tuple[str, str], dict] = {}
    for row in rows:
        ann_day = _compact_day(row.get("ann_date"))
        if ann_day is None or ann_day not in days:
            continue
        raw_code = str(row.get("ts_code") or "")
        if len(raw_code) < 6 or not raw_code[:6].isdigit():
            continue
        code = raw_code[:6]
        if code not in pool or code in excluded:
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


def _current_matches(pattern: re.Pattern, text: str):
    starts = [0, *(i + 1 for i, ch in enumerate(text) if ch in "。；")]
    for m in pattern.finditer(text):
        prefix = text[max(b for b in starts if b <= m.start()):m.start()]
        prior = [p.end() for p in PRIOR_PERIOD.finditer(prefix)]
        current = [c.end() for c in CURRENT_PERIOD.finditer(prefix)]
        if not prior or (current and current[-1] > prior[-1]):
            yield m


def _current_amount_wan(pattern: re.Pattern, text: str) -> tuple[float, bool] | None:
    """Midpoint in 万元 of the first current-period amount, and whether it is the change against last year.

    A loss or a decrease is negative; a change without a direction is skipped.
    """
    for m in _current_matches(pattern, text):
        gap, low, low_unit, high, high_unit = m.groups()
        clause = re.split(r'[，,]', gap)[-1]
        if PRIOR_PERIOD.search(clause):
            continue
        values = [float(low.replace(',', '')) * _WAN[low_unit or high_unit]]
        if high is not None:
            values.append(float(high.replace(',', '')) * _WAN[high_unit])
        amount = sum(values) / len(values)
        if not AMOUNT_CHANGE.search(clause):
            return (-amount if AMOUNT_LOSS.search(clause) else amount), False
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

    The stated YoY wins; otherwise a stated deducted profit, or 归母 minus a stated non-recurring
    amount, is set against the frozen prior deducted profit. A stated change of either is applied to last
    year's figures. Non-positive deducted profit is -inf even without a prior deducted figure, a turnaround
    from a deducted loss is +inf, and missing a same-basis prior returns None instead of falling back to 归母.
    """
    text = _forecast_text(row)
    if m := next(_current_matches(DEDUCTED_YOY, text), None):
        direction, low, high = m.groups()
        values = [float(v.replace(',', '')) for v in (low, high) if v is not None]
        return sum(values) / len(values) / 100 * (-1 if direction in ("下降", "减少") else 1)
    base = _prior_deducted_wan(u_row, period)
    if found := _current_amount_wan(DEDUCTED_AMOUNT, text):
        amount, change = found
        if not change and amount <= 0:
            return -math.inf
        if base is None:
            return None
        deducted = base + amount if change else amount
    elif found := _current_amount_wan(NONRECURRING_AMOUNT, text):
        amount, change = found
        if not change and mid_wan - amount <= 0:
            return -math.inf
        if base is None:
            return None
        deducted = base + (mid_wan - last_wan) - amount if change else mid_wan - amount
    else:
        return None
    if deducted <= 0:
        return -math.inf
    return (deducted - base) / base if base > 0 else math.inf


def forecast_one_off(row: dict) -> bool:
    """A one-off gain named as a main or large driver of the change, without an amount."""
    return any(ONE_OFF_DRIVER.search(s) and ONE_OFF_WEIGHT.search(s) and not ONE_OFF_COMPOSITION.search(s)
               for s in re.split(r'[。；]', _forecast_text(row)))


def evaluate_forecast_rows(
    rows: list[dict],
    pool: dict[str, dict],
    covered: dict[str, str],
    excluded: set[str],
    trade_day: str | Iterable[str],
    *,
    submitted_events: set[tuple[str, str]] | None = None,
    recent_blind_days: dict[str, str] | None = None,
    mv_overrides: dict[str, float] | None = None,
) -> list[dict]:
    """Pure evaluation of whole-market TuShare `forecast` rows on `trade_day`."""
    latest = _latest_market_rows(
        rows, pool, covered, excluded, trade_day,
        submitted_events=submitted_events, recent_blind_days=recent_blind_days,
    )
    candidates = []
    for (code, period), row in latest.items():
        pmin = _finite(row.get("net_profit_min"))
        pmax = _finite(row.get("net_profit_max"))
        last_wan = _finite(row.get("last_parent_net"))
        if pmin is None or pmax is None or pmin > pmax or last_wan is None:
            continue
        ann_day = _compact_day(row.get("ann_date"))
        if ann_day is None:
            continue
        if cand := _eval_cumulative_inflection(
            code=code, u_row=pool[code], source="forecast", period=period, announced=disclosure_checks._day(ann_day),
            profit_yi=((pmin + pmax) / 2.0) / 1e4, last_yi=last_wan / 1e4, min_profit_yi=pmin / 1e4,
            mv_yi_override=(mv_overrides or {}).get(code),
        ):
            # A quantified deducted YoY is held to the report-path floor and caps the ranking strength.
            deducted_yoy = forecast_deducted_yoy(row, period, (pmin + pmax) / 2.0, last_wan, pool[code])
            if deducted_yoy is None:
                candidates.append(cand | {"one_off": forecast_one_off(row)})
            elif deducted_yoy >= MIN_DEDUCTED_YOY:
                if deducted_yoy < cand["yoy"]:
                    acceleration = deducted_yoy - _baseline_growth(pool[code])
                    cand |= {"deducted_yoy": round(deducted_yoy, 4),
                             "strength": _strength(deducted_yoy, acceleration, cand["dynamic_pe"])}
                candidates.append(cand | {"one_off": False})
    return candidates


def evaluate_express_rows(
    rows: list[dict],
    pool: dict[str, dict],
    covered: dict[str, str],
    excluded: set[str],
    trade_day: str | Iterable[str],
    *,
    submitted_events: set[tuple[str, str]] | None = None,
    recent_blind_days: dict[str, str] | None = None,
    mv_overrides: dict[str, float] | None = None,
) -> list[dict]:
    """Pure evaluation of whole-market TuShare `express` rows on `trade_day`."""
    latest = _latest_market_rows(
        rows, pool, covered, excluded, trade_day,
        submitted_events=submitted_events, recent_blind_days=recent_blind_days,
    )
    candidates = []
    for (code, period), row in latest.items():
        n_income = _finite(row.get("n_income"))
        prior_income = _finite(row.get("yoy_net_profit"))
        if n_income is None or prior_income is None:
            continue
        ann_day = _compact_day(row.get("ann_date"))
        if ann_day is None:
            continue
        if cand := _eval_cumulative_inflection(
            code=code, u_row=pool[code], source="express", period=period, announced=disclosure_checks._day(ann_day),
            profit_yi=n_income / 1e8, last_yi=prior_income / 1e8,
            mv_yi_override=(mv_overrides or {}).get(code),
        ):
            candidates.append(cand)
    return candidates


def _series_by_period(frame: pd.DataFrame, column: str, *, consolidated: bool, as_of: str | None = None) -> dict[str, float]:
    if frame is None or frame.empty or column not in frame.columns:
        return {}
    work = frame.copy()
    if as_of is not None and "ann_date" in work.columns:
        day = work["f_ann_date"].where(work["f_ann_date"].notna(), work["ann_date"]) if "f_ann_date" in work.columns else work["ann_date"]
        compact = day.map(_compact_day)
        work = work[compact.notna() & (compact <= as_of)]
    if work.empty:
        return {}
    work["end_date"] = work["end_date"].map(_iso_period)
    work = work[work["end_date"].notna()]
    if work.empty:
        return {}
    dedup = material._latest_rows(work, consolidated=consolidated and "report_type" in work.columns)
    out: dict[str, float] = {}
    for period, row in dedup.iterrows():
        val = _finite(row[column])
        if val is not None:
            out[str(period)] = val
    return out


def _single_quarter(series: dict[str, float], period: str) -> float | None:
    cur = series.get(period)
    if cur is None:
        return None
    q_end = period[5:]
    if q_end == "03-31":
        return cur
    prev_end = PREV_QUARTER.get(q_end)
    if prev_end is None:
        return None
    prev = series.get(f"{period[:4]}-{prev_end}")
    return cur - prev if prev is not None else None


def _previous_quarter(period: str) -> str:
    year = int(period[:4])
    idx = QUARTER_INDEX[period[5:]] - 1
    return f"{year - 1}-12-31" if idx == 0 else f"{year}-{QUARTERS[idx - 1]}"


def _ttm_value(series: dict[str, float], period: str) -> float | None:
    cur = series.get(period)
    if cur is None:
        return None
    q_end = period[5:]
    if q_end == "12-31":
        return cur
    year = int(period[:4])
    prev_fy = series.get(f"{year - 1}-12-31")
    prev_same = series.get(f"{year - 1}-{q_end}")
    if prev_fy is None or prev_same is None:
        return None
    return cur + prev_fy - prev_same


def periodic_indicator_precheck(indicator_df: pd.DataFrame, period: str, *, as_of: str | None = None) -> bool:
    """Fast pre-check on `fina_indicator` before fetching `income`."""
    dedt = _series_by_period(indicator_df, "profit_dedt", consolidated=False, as_of=as_of)
    sq = _single_quarter(dedt, period)
    if sq is None or sq <= 0:
        return False
    prev_period = f"{int(period[:4]) - 1}{period[4:]}"
    sq_prev = _single_quarter(dedt, prev_period)
    if sq_prev is None:
        return False
    if sq_prev <= 0:
        return True
    return (sq - sq_prev) / sq_prev >= MIN_YOY * 0.5


def evaluate_periodic_signal(
    code: str,
    u_row: dict,
    period: str,
    announced: str,
    indicator_df: pd.DataFrame,
    income_df: pd.DataFrame,
    *,
    mv_yi_override: float | None = None,
) -> dict | None:
    """Evaluate Signal A from single-company periodic `fina_indicator` and `income` statements."""
    as_of = _compact_day(announced)
    mv_yi = mv_yi_override if (mv_yi_override is not None and mv_yi_override > 0) else _finite(u_row.get("total_mv_yi"))
    if mv_yi is None or mv_yi <= 0:
        return None

    dedt = _series_by_period(indicator_df, "profit_dedt", consolidated=False, as_of=as_of)
    np_col = "n_income_attr_p" if "n_income_attr_p" in income_df.columns else "n_income"
    np_map = _series_by_period(income_df, np_col, consolidated=True, as_of=as_of)

    sq_np = _single_quarter(np_map, period)
    sq_dedt = _single_quarter(dedt, period)
    if sq_np is None or sq_np <= 0 or sq_dedt is None or sq_dedt <= 0:
        return None

    prev_yr_period = f"{int(period[:4]) - 1}{period[4:]}"
    sq_np_prev = _single_quarter(np_map, prev_yr_period)
    sq_dedt_prev = _single_quarter(dedt, prev_yr_period)
    if sq_np_prev is None or sq_dedt_prev is None:
        return None

    if sq_np_prev > 0:
        yoy = (sq_np - sq_np_prev) / sq_np_prev
    else:
        yoy = min((sq_np - sq_np_prev) / max(abs(sq_np_prev), 1e7), MAX_YOY_CAP)

    if sq_dedt_prev > 0:
        dedt_yoy = (sq_dedt - sq_dedt_prev) / sq_dedt_prev
        if dedt_yoy < MIN_DEDUCTED_YOY:
            return None

    prior_q = _previous_quarter(period)
    sq_np_prior_q = _single_quarter(np_map, prior_q)
    sq_np_prior_q_base = _single_quarter(np_map, f"{int(prior_q[:4]) - 1}{prior_q[4:]}")
    prior_q_yoy = (
        (sq_np_prior_q - sq_np_prior_q_base) / sq_np_prior_q_base
        if sq_np_prior_q is not None and sq_np_prior_q_base is not None and sq_np_prior_q_base > 0
        else None
    )
    if prior_q_yoy is not None and yoy < prior_q_yoy - 0.05:
        return None

    baseline = _baseline_growth(u_row)
    acceleration = yoy - baseline
    if yoy < MIN_YOY or acceleration < MIN_ACCELERATION:
        return None

    ttm_np = _ttm_value(np_map, period)
    if ttm_np is None or ttm_np <= 0:
        return None
    dynamic_pe = mv_yi / (ttm_np / 1e8)
    if not (0 < dynamic_pe <= MAX_DYNAMIC_PE):
        return None

    return {
        "code": code,
        "name": str(u_row.get("name") or code),
        "source": "periodic",
        "period": period,
        "announced": announced,
        "profit_yi": round(sq_np / 1e8, 4),
        "yoy": round(yoy, 4),
        "acceleration": round(acceleration, 4),
        "dynamic_pe": round(dynamic_pe, 2),
        "strength": _strength(yoy, acceleration, dynamic_pe),
        "rc_count": 0,
    }


def match_cninfo_periodic(
    raw_rows: list[dict],
    pool: dict[str, dict],
    covered: dict[str, str],
    excluded: set[str],
    day_iso: str,
    *,
    submitted_events: set[tuple[str, str]] | None = None,
    recent_blind_days: dict[str, str] | None = None,
) -> dict[str, dict]:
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
        period = _iso_period(scans.period_of(title) or sources.title_period(title))
        if period is None or covered.get(code, "") >= period:
            continue
        ts = raw.get("announcementTime")
        announced = (
            datetime.fromtimestamp(ts / 1000, db.SHANGHAI).date().isoformat()
            if isinstance(ts, (int, float))
            else day_iso
        )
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
    http = session or companies.SESSION
    rows: list[dict] = []
    truncated = False
    window_end = end_iso or day_iso
    for page in range(1, max_pages + 1):
        response = http.post(
            f"{companies.CNINFO}/hisAnnouncement/query",
            timeout=30,
            data={
                "stock": "",
                "tabName": "fulltext",
                "pageSize": str(sources.ANNOUNCEMENT_PAGE_SIZE),
                "pageNum": str(page),
                "column": "",
                "plate": "",
                "searchkey": "",
                "secid": "",
                "category": CNINFO_PERIODIC_CATEGORY,
                "seDate": f"{day_iso}~{window_end}",
                "sortName": "",
                "sortType": "",
                "isHLtitle": "false",
            },
        )
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or "announcements" not in data:
            raise companies.SourceError("巨潮公告目录返回格式异常")
        rows.extend(data.get("announcements") or [])
        if not data.get("hasMore"):
            break
        if page == max_pages:
            truncated = True
            log.warning("event_discovery cninfo periodic %s~%s truncated at max_pages=%s", day_iso, window_end, max_pages)
    return rows, truncated


def _cache_eval(key: tuple[str, str, str], value: dict | None) -> None:
    if len(_evaluated_cache) >= EVAL_CACHE_MAX:
        _evaluated_cache.clear()
    _evaluated_cache[key] = value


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
    """Merge duplicates per company and rank by strength; low 90-day `report_rc` breaks ties ONLY.

    Forecasts that name an unquantified main one-off driver rank after every clean candidate.
    """
    rc_counts = rc_counts or {}
    merged = _dedup_candidates(candidates)
    ranked = [item | {"rc_count": rc_counts.get(item["code"], item.get("rc_count", 0))} for item in merged.values()]
    return sorted(ranked, key=lambda c: (c.get("one_off", False), -round(c["strength"], 2), c["rc_count"], c["code"]))


def discover(
    conn,
    trade_day: str,
    *,
    lookback_days: list[str] | None = None,
    today_iso: str | None = None,
    time_budget: float = TIME_BUDGET_SECONDS,
    now: datetime | None = None,
    pro=None,
    cninfo_session=None,
    rc_fetcher=None,
) -> tuple[list[dict], int]:
    """Run Signal A discovery across `lookback_days`; returns `(ranked_candidates, daily_used)`."""
    _, pool = load_eligible_pool(conn)
    days = sorted(set(lookback_days or [trade_day]))
    today_str = today_iso or (now.date().isoformat() if now else date.today().isoformat())
    submitted_events, daily_used = submitted_state(conn, days, pool.keys(), today_iso=today_str)
    if not pool or daily_used >= DAILY_CAP:
        return [], daily_used

    covered, active = excluded_companies(conn)
    recent_blind_days = recent_blind_run_days(conn)
    excluded = active
    pro = pro or market.client()

    try:
        mv_overrides = _fetch_market_values(pro, trade_day)
    except Exception as exc:
        log.warning("event_discovery daily_basic %s failed (using pool MV): %s", trade_day, market.redact_error(exc))
        mv_overrides = {}

    candidates: list[dict] = []
    for api, evaluator in (("forecast", evaluate_forecast_rows), ("express", evaluate_express_rows)):
        all_rows: list[dict] = []
        for query_day in days:
            try:
                frame = market.retrying_query(pro, api, ann_date=query_day)
                if not frame.empty:
                    all_rows.extend(frame.astype(object).where(frame.notna(), None).to_dict(orient="records"))
            except Exception as exc:
                log.warning("event_discovery %s %s failed: %s", api, query_day, market.redact_error(exc))
        if all_rows:
            candidates.extend(
                evaluator(
                    all_rows, pool, covered, excluded, days,
                    submitted_events=submitted_events,
                    recent_blind_days=recent_blind_days,
                    mv_overrides=mv_overrides,
                )
            )

    start_iso = disclosure_checks._day(days[0])
    end_iso = disclosure_checks._day(days[-1])
    try:
        raw_periodic, truncated = fetch_cninfo_periodic(start_iso, end_iso=end_iso, session=cninfo_session)
        if truncated:
            log.warning("event_discovery cninfo window %s~%s partial results may miss late filings", start_iso, end_iso)
        matched = match_cninfo_periodic(
            raw_periodic, pool, covered, excluded, end_iso,
            submitted_events=submitted_events,
            recent_blind_days=recent_blind_days,
        )
    except Exception as exc:
        log.warning("event_discovery cninfo %s~%s failed: %s", start_iso, end_iso, market.redact_error(exc))
        matched = {}

    deadline = time.monotonic() + time_budget
    since = f"{int(trade_day[:4]) - 3}0101"
    fetches = 0
    for code, info in sorted(matched.items()):
        cache_key = (code, info["period"], info["announced"])
        if cache_key in _evaluated_cache:
            cached_cand = _evaluated_cache[cache_key]
            if cached_cand is not None:
                candidates.append(dict(cached_cand))
            continue
        if fetches >= MAX_PERIODIC_FETCHES or time.monotonic() >= deadline:
            break
        if (now or datetime.now(db.SHANGHAI)).hour == DISCLOSURE_PRIORITY_HOUR:
            break
        fetches += 1
        ts_code = stock_codes.to_tushare_stock_code(code)
        try:
            ind = market.retrying_query(
                pro, "fina_indicator", ts_code=ts_code, start_date=since, end_date=trade_day, fields=INDICATOR_FIELDS
            )
            if not periodic_indicator_precheck(ind, info["period"], as_of=trade_day):
                _cache_eval(cache_key, None)
                continue
            inc = market.retrying_query(
                pro, "income", ts_code=ts_code, start_date=since, end_date=trade_day, fields=INCOME_FIELDS
            )
            cand = evaluate_periodic_signal(
                code, pool[code], info["period"], info["announced"], ind, inc,
                mv_yi_override=mv_overrides.get(code),
            )
            _cache_eval(cache_key, cand)
            if cand is not None:
                candidates.append(cand)
        except Exception as exc:
            log.warning("event_discovery periodic %s %s failed: %s", code, info["period"], market.redact_error(exc))

    merged = _dedup_candidates(candidates)
    strengths = [round(c["strength"], 2) for c in merged.values()]
    rc_counts: dict[str, int] = {}
    if len(strengths) != len(set(strengths)):
        try:
            window = (
                rc_fetcher(end_iso)
                if rc_fetcher is not None
                else sources.report_rc_window(end_iso, days=90, max_calls=0, include_rows=True)
            )
            rc_counts = report_rc_counts(window.get("rows") or [])
        except Exception as exc:
            log.warning("event_discovery report_rc tie-breaker %s unavailable: %s", end_iso, market.redact_error(exc))

    ranked = rank_candidates(list(merged.values()), rc_counts)
    for candidate in ranked:
        candidate["windfall"] = pool[candidate["code"]]["windfall"]
    return ranked, daily_used


def recent_trade_days(pro, at: datetime, count: int = LOOKBACK_TRADE_DAYS) -> list[str]:
    today = at.date()
    days = market.trade_days(
        pro,
        (today - timedelta(days=20)).strftime("%Y%m%d"),
        today.strftime("%Y%m%d"),
    )
    return days[-count:] if days else []


def _queue_ready(conn, codes: list[str], day: date, pro) -> bool:
    compact = day.strftime("%Y%m%d")
    bars = market.retrying_query(pro, "daily", trade_date=compact, fields="ts_code,trade_date,close")
    closes = {row.ts_code: row.close for row in bars.itertuples() if row.trade_date == compact}
    if not closes:
        return False
    candidate = None
    with db.transaction(conn, immediate=False):
        untradable = service.research_untradable_boards(conn)
        account = service.verified_research_account(conn)
        held = set(ledger.holding_codes(conn, account))
        _, active = excluded_companies(conn)
        history = scans.ScanHistory(conn)
        for code in codes:
            close = closes.get(stock_codes.to_tushare_stock_code(code))
            if close is None or code in held or code in active or not boards.advisable(code, untradable):
                continue
            card = scans.card_or_none(conn, code, history=history)
            if card is None or card["status"] != "有效":
                continue
            evidence = ready_set.period_evidence(conn, card, day)
            if not evidence.auto_check_due(close):
                continue
            request_id = f"ready:{code}:{evidence.cards[0]['period']}"
            if conn.execute("SELECT 1 FROM runs WHERE request_id=?", (request_id,)).fetchone():
                continue
            candidate = (code, request_id, card["name"], card["report_id"])
            break
    if candidate is None:
        return False
    code, request_id, name, first_report = candidate
    with db.transaction(conn):
        # Holdings, board permissions and exclusions may change while the scan ran outside the write lock.
        # The evidence files were verified above; this recheck only reads the locked snapshot.
        untradable = service.research_untradable_boards(conn)
        account = service.verified_research_account(conn, verify_evidence=False)
        held = set(ledger.holding_codes(conn, account))
        _, active = excluded_companies(conn)
        if (code in held or code in active or not boards.advisable(code, untradable)
                or conn.execute("SELECT 1 FROM runs WHERE request_id=?", (request_id,)).fetchone()):
            return False
        # A second publication or unresolved disclosure can also land between the two transactions.
        latest = scans.card_or_none(conn, code)
        if latest is None or latest['report_id'] != first_report or latest['status'] != '有效':
            return False
        run_id = service.submit(conn, code, request_id, name=name, independent=True)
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
    matches = [
        doc for doc in docs
        if doc.url
        and doc.announced == best["announced"]
        and (classified := scans.classify(doc.title)) is not None
        and classified[0] == "forecast"
        and material.estimate_source(doc.title) == best["source"]
        and scans.period_of(doc.title) == best["period"]
    ]
    if not matches:
        return []
    chosen = max(matches, key=lambda d: (any(w in d.title for w in ("修正", "修订", "更新", "更正")), d.url))
    return [{"id": 0, "code": best["code"], "title": chosen.title, "announced": chosen.announced, "url": chosen.url, "kind": "forecast"}]


def tick(conn, *, now: datetime | None = None, pro=None) -> bool:
    """Queue at most one research run per idle tick within the shared daily allowance."""
    global _next_tick
    if time.monotonic() < _next_tick:
        return False
    _next_tick = time.monotonic() + COOLDOWN_SECONDS

    at = now or datetime.now(db.SHANGHAI)
    _, pool = load_eligible_pool(conn)
    card_codes = scans.blind_card_codes(conn) if at.hour >= 15 else []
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
    ranked, daily_used = discover(
        conn, latest_day, lookback_days=lookback_days, today_iso=at.date().isoformat(), now=at, pro=pro,
    )
    if daily_used >= DAILY_CAP:
        return False
    if not ranked:
        if not card_codes or latest_day != at.strftime("%Y%m%d"):
            return False
        queued = _queue_ready(conn, card_codes, at.date(), pro)
        if queued:
            _next_tick = time.monotonic() + AFTER_QUEUE_COOLDOWN_SECONDS
        return queued
    best = ranked[0]
    ann_compact = best["announced"].replace("-", "")
    question = render_prompt(
        "discovery_question.j2", event=best, trap=best["windfall"], one_off=best.get("one_off", False),
    ).strip()
    frozen_events = _trigger_events(best, as_of=at.date())
    run_id = service.submit(
        conn,
        best["code"],
        f"{ann_compact}:{best['code']}",
        name=best["name"],
        question=question,
        requester=REQUESTER,
        events=frozen_events or None,
    )
    _next_tick = time.monotonic() + AFTER_QUEUE_COOLDOWN_SECONDS
    log.info(
        "event_discovery queued run %s for %s (%s) on %s (ann=%s): source=%s period=%s yoy=%.1f%% acc=%.1fpp pe=%.1f rc=%s (used=%s/%s)",
        run_id,
        best["code"],
        best["name"],
        latest_day,
        best["announced"],
        best["source"],
        best["period"],
        best["yoy"] * 100,
        best["acceleration"] * 100,
        best["dynamic_pe"],
        best["rc_count"],
        daily_used + 1,
        DAILY_CAP,
    )
    return True
