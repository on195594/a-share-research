"""Slow-lane idle event discovery: Signal A positive earnings inflection in frozen pool U."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
import logging
import math
import re
import time

import pandas as pd

from a_share_research import companies, db, disclosure_checks, market, scans, service, sources, stock_codes
from a_share_research.core import boards
from a_share_research.core.providers.tushare_common import _GLOBAL_RATE_LIMITER
from a_share_research.core.providers.tushare_quotes import to_tushare_stock_code
from a_share_research.policy import registry

log = logging.getLogger(__name__)

REQUESTER = "event-discovery"
DAILY_CAP = 3
COOLDOWN_SECONDS = 1800
AFTER_QUEUE_COOLDOWN_SECONDS = 60

MIN_YOY = 0.30
MIN_ACCELERATION = 0.15
MAX_DYNAMIC_PE = 60.0
MAX_YOY_CAP = 3.0

CNINFO_PERIODIC_CATEGORY = "category_ndbg_szsh;category_bndbg_szsh;category_sjdbg_szsh;category_yjdbg_szsh;"
CNINFO_SKIP_WORDS = ("摘要", "英文", "English", "取消", "说明会", "更正公告")
CNINFO_MAX_PAGES = 100
MAX_PERIODIC_FETCHES = 300

QUARTERS = ("03-31", "06-30", "09-30", "12-31")
QUARTER_INDEX = {q: i + 1 for i, q in enumerate(QUARTERS)}
PREV_QUARTER = {"06-30": "03-31", "09-30": "06-30", "12-31": "09-30"}
SOURCE_PRIORITY = {"forecast": 0, "express": 1, "periodic": 2}

INDICATOR_FIELDS = "ts_code,ann_date,end_date,profit_dedt,dt_netprofit_yoy,netprofit_yoy,update_flag"
INCOME_FIELDS = "ts_code,ann_date,f_ann_date,end_date,report_type,n_income_attr_p,n_income,update_flag"

_next_tick = 0.0


def reset_cooldown() -> None:
    """Reset the in-memory tick cooldown (for tests)."""
    global _next_tick
    _next_tick = 0.0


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
        "SELECT id, as_of, universe FROM batches WHERE q20 IS NOT NULL ORDER BY as_of DESC, id DESC LIMIT 1"
    ).fetchone()
    if row is None or not row["universe"]:
        return None, {}
    _, manifest = registry._active_policy(conn)
    untradable = manifest["parameters"].get("untradable_boards")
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
        pool.setdefault(code, entry | {"company_key": code})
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


def submitted_on_day(conn, trade_day: str, codes) -> set[str]:
    """Codes already submitted by event-discovery on `trade_day`, computed directly from `runs`."""
    key_to_code = {service._request_key(REQUESTER, f"{trade_day}:{code}"): code for code in codes}
    if not key_to_code:
        return set()
    rows = conn.execute(
        "SELECT request_id FROM runs WHERE request_id IN (SELECT value FROM json_each(?))",
        (json.dumps(list(key_to_code)),),
    ).fetchall()
    return {key_to_code[row["request_id"]] for row in rows if row["request_id"] in key_to_code}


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
) -> dict | None:
    """Evaluate Signal A from cumulative forecast midpoint or express net profit."""
    if profit_yi <= 0 or (min_profit_yi is not None and min_profit_yi <= 0):
        return None
    if last_yi is None:
        return None
    mv_yi = _finite(u_row.get("total_mv_yi"))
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
    last_annual_yi = (_finite(dedt_series[-1]) / 1e8) if dedt_series else None
    q_num = QUARTER_INDEX[period[5:]]
    if q_num == 4:
        implied_annual_yi = profit_yi
    elif last_annual_yi is not None and last_annual_yi > 0:
        # Incremental YTD gain over prior full year avoids extrapolating Q1 seasonality.
        implied_annual_yi = last_annual_yi + (profit_yi - last_yi)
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
    trade_day: str,
) -> dict[tuple[str, str], dict]:
    latest: dict[tuple[str, str], dict] = {}
    for row in rows:
        if _compact_day(row.get("ann_date")) != trade_day:
            continue
        raw_code = str(row.get("ts_code") or "")
        if len(raw_code) < 6 or not raw_code[:6].isdigit():
            continue
        code = raw_code[:6]
        if code not in pool or code in excluded:
            continue
        period = _iso_period(row.get("end_date"))
        if period is None or covered.get(code, "") >= period:
            continue
        key = (code, period)
        prev = latest.get(key)
        if prev is None or str(row.get("update_flag") or "") >= str(prev.get("update_flag") or ""):
            latest[key] = row
    return latest


def evaluate_forecast_rows(rows: list[dict], pool: dict[str, dict], covered: dict[str, str], excluded: set[str], trade_day: str) -> list[dict]:
    """Pure evaluation of whole-market TuShare `forecast` rows on `trade_day`."""
    latest = _latest_market_rows(rows, pool, covered, excluded, trade_day)
    announced = disclosure_checks._day(trade_day)
    candidates = []
    for (code, period), row in latest.items():
        pmin = _finite(row.get("net_profit_min"))
        pmax = _finite(row.get("net_profit_max"))
        last_wan = _finite(row.get("last_parent_net"))
        if pmin is None or pmax is None or pmin > pmax or last_wan is None:
            continue
        if cand := _eval_cumulative_inflection(
            code=code, u_row=pool[code], source="forecast", period=period, announced=announced,
            profit_yi=((pmin + pmax) / 2.0) / 1e4, last_yi=last_wan / 1e4, min_profit_yi=pmin / 1e4,
        ):
            candidates.append(cand)
    return candidates


def evaluate_express_rows(rows: list[dict], pool: dict[str, dict], covered: dict[str, str], excluded: set[str], trade_day: str) -> list[dict]:
    """Pure evaluation of whole-market TuShare `express` rows on `trade_day`."""
    latest = _latest_market_rows(rows, pool, covered, excluded, trade_day)
    announced = disclosure_checks._day(trade_day)
    candidates = []
    for (code, period), row in latest.items():
        n_income = _finite(row.get("n_income"))
        prior_income = _finite(row.get("yoy_net_profit"))
        if n_income is None or prior_income is None:
            continue
        if cand := _eval_cumulative_inflection(
            code=code, u_row=pool[code], source="express", period=period, announced=announced,
            profit_yi=n_income / 1e8, last_yi=prior_income / 1e8,
        ):
            candidates.append(cand)
    return candidates


def _series_by_period(frame: pd.DataFrame, column: str, *, consolidated: bool, as_of: str | None = None) -> dict[str, float]:
    if frame is None or frame.empty or column not in frame.columns:
        return {}
    work = frame.copy()
    if consolidated and "report_type" in work.columns:
        work = work[work["report_type"].astype(str) == "1"]
    if work.empty:
        return {}
    if as_of is not None and "ann_date" in work.columns:
        day = work["f_ann_date"].where(work["f_ann_date"].notna(), work["ann_date"]) if "f_ann_date" in work.columns else work["ann_date"]
        compact = day.map(_compact_day)
        work = work[compact.notna() & (compact <= as_of)]
    if work.empty:
        return {}
    work["_period"] = work["end_date"].map(_iso_period)
    work = work[work["_period"].notna()]
    if work.empty:
        return {}
    order = [c for c in ("ann_date", "f_ann_date", "update_flag") if c in work.columns]
    if order:
        work = work.sort_values(order, kind="stable", na_position="first")
    dedup = work.groupby("_period").tail(1)
    out: dict[str, float] = {}
    for _, row in dedup.iterrows():
        val = _finite(row[column])
        if val is not None:
            out[row["_period"]] = val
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
) -> dict | None:
    """Evaluate Signal A from single-company periodic `fina_indicator` and `income` statements."""
    as_of = _compact_day(announced)
    mv_yi = _finite(u_row.get("total_mv_yi"))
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
        if dedt_yoy < MIN_YOY * 0.5:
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
        prev = matched.get(code)
        if prev is None or period > prev["period"]:
            matched[code] = {"code": code, "period": period, "announced": announced, "title": title}
    return matched


def fetch_cninfo_periodic(day_iso: str, *, session=None, max_pages: int = CNINFO_MAX_PAGES) -> list[dict]:
    """Query cninfo whole-market periodic announcements for one calendar date."""
    http = session or companies.SESSION
    rows: list[dict] = []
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
                "seDate": f"{day_iso}~{day_iso}",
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
    return rows


def _tushare_query(pro, api: str, **params) -> pd.DataFrame:
    if market.cached_response(api, params) is None:
        _GLOBAL_RATE_LIMITER.wait()
    return market.retrying_query(pro, api, **params)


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
    """Merge duplicates per company and rank by strength; low 90-day `report_rc` breaks ties ONLY."""
    rc_counts = rc_counts or {}
    merged: dict[str, dict] = {}
    for item in candidates:
        cand = item | {"rc_count": rc_counts.get(item["code"], item.get("rc_count", 0))}
        prev = merged.get(cand["code"])
        if prev is None or (SOURCE_PRIORITY[cand["source"]], cand["strength"]) > (
            SOURCE_PRIORITY[prev["source"]], prev["strength"]
        ):
            merged[cand["code"]] = cand
    return sorted(merged.values(), key=lambda c: (-round(c["strength"], 2), c["rc_count"], c["code"]))


def discover(
    conn,
    trade_day: str,
    *,
    pro=None,
    cninfo_session=None,
    rc_fetcher=None,
) -> tuple[list[dict], set[str]]:
    """Run Signal A discovery for `trade_day` (YYYYMMDD); returns (ranked_candidates, already_submitted)."""
    _, pool = load_eligible_pool(conn)
    if not pool:
        return [], set()

    already_submitted = submitted_on_day(conn, trade_day, pool.keys())
    if len(already_submitted) >= DAILY_CAP:
        return [], already_submitted

    covered, active = excluded_companies(conn)
    excluded = active | already_submitted
    pro = pro or market.client()
    day_iso = disclosure_checks._day(trade_day)

    candidates: list[dict] = []
    for api, evaluator in (("forecast", evaluate_forecast_rows), ("express", evaluate_express_rows)):
        try:
            frame = _tushare_query(pro, api, ann_date=trade_day)
            rows = frame.astype(object).where(frame.notna(), None).to_dict(orient="records") if not frame.empty else []
            candidates.extend(evaluator(rows, pool, covered, excluded, trade_day))
        except Exception as exc:
            log.warning("event_discovery %s %s failed: %s", api, trade_day, market.redact_error(exc))

    try:
        raw_periodic = fetch_cninfo_periodic(day_iso, session=cninfo_session)
        matched = match_cninfo_periodic(raw_periodic, pool, covered, excluded, day_iso)
    except Exception as exc:
        log.warning("event_discovery cninfo %s failed: %s", day_iso, market.redact_error(exc))
        matched = {}

    since = f"{int(trade_day[:4]) - 3}0101"
    for code, info in sorted(matched.items())[:MAX_PERIODIC_FETCHES]:
        ts_code = to_tushare_stock_code(code)
        try:
            ind = _tushare_query(
                pro, "fina_indicator", ts_code=ts_code, start_date=since, end_date=trade_day, fields=INDICATOR_FIELDS
            )
            if not periodic_indicator_precheck(ind, info["period"], as_of=trade_day):
                continue
            inc = _tushare_query(
                pro, "income", ts_code=ts_code, start_date=since, end_date=trade_day, fields=INCOME_FIELDS
            )
            if cand := evaluate_periodic_signal(code, pool[code], info["period"], info["announced"], ind, inc):
                candidates.append(cand)
        except Exception as exc:
            log.warning("event_discovery periodic %s %s failed: %s", code, info["period"], market.redact_error(exc))

    rc_counts: dict[str, int] = {}
    if len(candidates) >= 2:
        try:
            window = (
                rc_fetcher(day_iso)
                if rc_fetcher is not None
                else sources.report_rc_window(day_iso, days=90, max_calls=0, include_rows=True)
            )
            rc_counts = report_rc_counts(window.get("rows") or [])
        except Exception as exc:
            log.warning("event_discovery report_rc tie-breaker %s unavailable: %s", day_iso, market.redact_error(exc))

    return rank_candidates(candidates, rc_counts), already_submitted


def latest_trade_day(pro, at: datetime) -> str | None:
    today = at.date()
    days = market.trade_days(
        pro,
        (today - timedelta(days=20)).strftime("%Y%m%d"),
        today.strftime("%Y%m%d"),
    )
    return days[-1] if days else None


def tick(conn, *, now: datetime | None = None, pro=None) -> bool:
    """Queue at most 1 Signal A research run per tick while worker is idle."""
    global _next_tick
    if time.monotonic() < _next_tick:
        return False
    _next_tick = time.monotonic() + COOLDOWN_SECONDS

    at = now or datetime.now(db.SHANGHAI)
    try:
        _, pool = load_eligible_pool(conn)
        if not pool:
            return False
        pro = pro or market.client()
        trade_day = latest_trade_day(pro, at)
        if trade_day is None:
            return False
        ranked, already_submitted = discover(conn, trade_day, pro=pro)
        if len(already_submitted) >= DAILY_CAP or not ranked:
            return False
        best = ranked[0]
        run_id = service.submit(
            conn,
            best["code"],
            f"{trade_day}:{best['code']}",
            requester=REQUESTER,
            name=best["name"],
        )
        _next_tick = time.monotonic() + AFTER_QUEUE_COOLDOWN_SECONDS
        log.info(
            "event_discovery queued run %s for %s (%s) on %s: source=%s period=%s yoy=%.1f%% acc=%.1fpp pe=%.1f rc=%s (used=%s/%s)",
            run_id,
            best["code"],
            best["name"],
            trade_day,
            best["source"],
            best["period"],
            best["yoy"] * 100,
            best["acceleration"] * 100,
            best["dynamic_pe"],
            best["rc_count"],
            len(already_submitted) + 1,
            DAILY_CAP,
        )
        return True
    except Exception:
        log.exception("事件驱动发现失败；不影响研究队列，下轮冷却后重试")
        return False
