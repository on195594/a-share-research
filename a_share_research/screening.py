"""Mechanical monthly screening and forward simulation against total-return benchmarks."""

import json
import logging
import math
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import pandas as pd

from a_share_research import db, market, scans, service, stock_codes
from a_share_research.db import SHANGHAI
from a_share_research.market import ScreenError
from a_share_research.policy import registry
from a_share_research.core import boards
from a_share_research.batches import MECHANICAL_VERSIONS, NEW_RULE, POLL_COLUMNS, horizons_complete, load, group_return, returns, small_rule
# Keep the existing import surface for callers and frozen backtest experiments.
from a_share_research.screening_factors import (
    RULE, _months_after, announced_by, annual_rows,
    indicator_check, factors, market_filters, windfall, cycle_peak, percentiles, score, pick, rank_candidates,
)

__all__ = [
    "announced_by",
    "annual_rows",
    "group_return",
    "percentiles",
    "pick",
    "score",
]

log = logging.getLogger(__name__)

STANDARD_AUDIT = "标准无保留意见"
MARK_HOUR = 17  # daily bars are complete well before this (Shanghai time)


# ---------- storage ----------

def _save(conn, batch_id: int, **fields) -> None:
    fields = {k: json.dumps(v, ensure_ascii=False) if isinstance(v, dict | list) else v for k, v in fields.items()}
    db.update_batch(conn, batch_id, updated_at=db.now(), **fields)


# ---------- data ----------

def _compact(d: date) -> str:
    return d.strftime("%Y%m%d")


def latest_session(pro) -> str:
    """Latest trading day whose daily_basic cross-section is already published."""
    today = datetime.now(SHANGHAI).date()
    for day in reversed(market.trade_days(pro, _compact(today - timedelta(days=20)), _compact(today))):
        if not market.retrying_query(pro, "daily_basic", trade_date=day, fields="ts_code").empty:
            return day
    raise ScreenError("近 20 天没有可用的每日指标")


INDICATOR_FIELDS = "ts_code,ann_date,end_date,roe_dt,profit_dedt,update_flag"
INCOME_FIELDS = "ts_code,ann_date,f_ann_date,end_date,report_type,n_income,update_flag"
CASHFLOW_FIELDS = "ts_code,ann_date,f_ann_date,end_date,report_type,n_cashflow_act,update_flag"


def evaluate(base: dict, ind: pd.DataFrame, inc: pd.DataFrame, cf: pd.DataFrame, audit, as_of: str) -> dict:
    """One company's status and factors as of `as_of`; `audit` is called only when the opinion matters."""
    result = base | factors(ind, inc, cf, as_of)
    if result["status"] == "excluded":
        return result
    audit = audit()
    audit = audit[(audit["end_date"].astype(str) == f"{result['years'][-1]}1231") & (audit["ann_date"].astype(str) <= as_of)]
    opinion = str(audit.sort_values("ann_date")["audit_result"].iloc[-1]) if not audit.empty else None
    result["audit"] = opinion
    if opinion is None:
        return result | {"status": "gap", "reason": "; ".join(filter(None, [result.get("reason"), "最新年度审计意见缺失"]))}
    if opinion != STANDARD_AUDIT:
        return result | {"status": "excluded", "reason": f"审计意见：{opinion}"}
    if result["status"] == "ok" and (result["pe"] is None or result["pe"] <= 0):
        return result | {"status": "gap", "reason": "市盈率TTM非正或缺失，不参与估值排名"}
    return result


def momentum(pro, as_of: str, codes: list[str], rule: dict = RULE) -> dict:
    """Adjusted return over the last `momentum_days` sessions; None when either end has no bar."""
    days = rule.get("momentum_days", 60)  # screen-v1 batches predate the recorded momentum hint
    start = _compact(datetime.strptime(as_of, "%Y%m%d").date() - timedelta(days=days * 3))
    first = market.trade_days(pro, start, as_of)[-(days + 1)]
    ends = {}
    for day in (first, as_of):
        close = market.retrying_query(pro, "daily", trade_date=day, fields="ts_code,close").set_index("ts_code")["close"]
        factor = market.retrying_query(pro, "adj_factor", trade_date=day).set_index("ts_code")["adj_factor"]
        ends[day] = {c: float(close[c]) * float(factor[c]) for c in codes
                     if c in close.index and c in factor.index and _positive(close[c]) and _positive(factor[c])}
    out = {}
    for code in codes:
        value = ends[as_of][code] / ends[first][code] - 1 if code in ends[first] and code in ends[as_of] else None
        out[code] = {"return_60d": value, "drawdown": value is not None and value < rule.get("drawdown_flag", -0.3),
                     "momentum_from": first}
    return out


def screen(as_of: str | None = None, workers: int = 4, rule: dict = NEW_RULE) -> dict:
    """Whole-market screen on the latest published session; returns universe, ranked rows and Q20/Q5."""
    dual_versions = {"screen-v1.2", "screen-v1.3"} | MECHANICAL_VERSIONS
    if rule.get("version") not in {"screen-v1", "screen-v1.1"} | dual_versions or rule.get("industry") != "SW2021 L1":
        raise ScreenError("不支持的初筛规则版本或行业分类")
    if rule["version"] != "screen-v1" and "windfall_flag" not in rule:
        raise ScreenError("screen-v1.1 缺少利润跳升提示规则")
    if rule["version"] in dual_versions and not isinstance(rule.get("small"), dict):
        raise ScreenError(f"{rule['version']} 缺少小市值组规则")
    if rule["version"] == "screen-v1.5" and not isinstance(rule.get("cyclical_industries"), list):
        raise ScreenError("screen-v1.5 缺少周期行业列表")
    pro = market.client()
    as_of = as_of or latest_session(pro)
    start = _compact(datetime.strptime(as_of, "%Y%m%d").date() - timedelta(days=60))
    days = [d for d in market.trade_days(pro, start, as_of)][-rule["amount_days"]:]
    basic = market.retrying_query(pro, "stock_basic", list_status="L", fields="ts_code,name,industry,market,list_date")
    valuation = market.retrying_query(pro, "daily_basic", trade_date=as_of, fields="ts_code,close,pe_ttm,total_mv")
    suspended = set(market.retrying_query(pro, "suspend_d", trade_date=as_of, suspend_type="S")["ts_code"])
    members = market.retrying_query(pro, "index_member_all", is_new="Y")
    sw = members.drop_duplicates("ts_code").set_index("ts_code")["l1_name"]
    amount = pd.concat([market.retrying_query(pro, "daily", trade_date=d, fields="ts_code,amount") for d in days])
    avg_amount = amount.groupby("ts_code")["amount"].sum() / len(days)  # 千元; a suspended day counts as 0

    frame = basic.merge(valuation, on="ts_code", how="left")
    frame["industry_sw"] = frame["ts_code"].map(sw)
    frame["avg_amount"] = frame["ts_code"].map(avg_amount).fillna(0)
    # Both pools use the same market snapshot but have independent eligibility and ranks.
    pools = [(rule, *market_filters(frame, suspended, as_of, rule))]
    if "small" in rule:
        small = small_rule(rule)
        pools.append((small, *market_filters(frame, suspended, as_of, small)))
    eligible = pd.concat([pool[1] for pool in pools]).drop_duplicates("ts_code")
    since = f"{int(as_of[:4]) - 5}0101"

    def company(row) -> dict:
        code = row.ts_code
        base = {"code": code, "name": row.name, "industry": row.industry_sw,
                "pe": float(row.pe_ttm) if pd.notna(row.pe_ttm) else None,
                "total_mv_yi": round(float(row.total_mv) / 1e4, 2), "avg_amount_yi": round(float(row.avg_amount) / 1e5, 2)}
        try:
            ind = market.retrying_query(pro, "fina_indicator", ts_code=code, start_date=since, end_date=as_of, fields=INDICATOR_FIELDS)
            if ind.empty:
                return base | {"status": "gap", "reason": "没有财务指标"}
            pre = indicator_check(ind, as_of)
            if pre["status"] != "ok":  # skip the other calls for ineligible companies
                return base | pre
            inc = market.retrying_query(pro, "income", ts_code=code, start_date=since, end_date=as_of, fields=INCOME_FIELDS)
            cf = market.retrying_query(pro, "cashflow", ts_code=code, start_date=since, end_date=as_of, fields=CASHFLOW_FIELDS)
            return evaluate(base, ind, inc, cf, lambda: market.retrying_query(pro, "fina_audit", ts_code=code,
                                                               start_date=since, end_date=as_of), as_of)
        except ScreenError as exc:
            return base | {"status": "gap", "reason": f"取数失败：{exc}"}

    started = time.monotonic()
    with ThreadPoolExecutor(workers) as pool:
        companies = list(pool.map(company, eligible.itertuples(index=False)))
    results = []
    for pool_rule, pool_frame, funnel, no_industry in pools:
        codes = set(pool_frame["ts_code"])
        members = [c for c in companies if c["code"] in codes]
        ranked, candidates, mechanical = rank_candidates(members, pool_rule)
        counts = {s: sum(c["status"] == s for c in members) for s in ("ok", "excluded", "gap")}
        results.append({
            "universe": {"funnel": funnel | {f"factor_{k}": v for k, v in counts.items()},
                         "no_industry": no_industry, "benchmark_days": days,
                         "markets": pool_frame["market"].value_counts().to_dict(),
                         "rows": ranked + [c for c in members if c["status"] != "ok"]},
            "q20": candidates, "q5": mechanical,
        })
        log.info("screen %s %s–%s亿: %s companies in %.0fs, %s", as_of,
                 pool_rule["min_total_mv_yi"], pool_rule.get("max_total_mv_yi", "∞"),
                 len(members), time.monotonic() - started, counts)
    candidates = [r for result in results for r in result["q20"]]
    try:
        moves = momentum(pro, as_of, [r["code"] for r in candidates], rule)
    except ScreenError:  # a missing hint must not fail the screen
        log.exception("momentum for %s failed", as_of)
        moves = {r["code"]: {"return_60d": None, "drawdown": False} for r in candidates}
    for row in candidates:
        row |= moves[row["code"]] | {"windfall": windfall(row, rule)}
        if rule["version"] == "screen-v1.5":
            row["cycle_peak"] = cycle_peak(row, rule)
    result = {"as_of": as_of} | results[0]
    if len(results) > 1:
        result["universe"]["small"] = results[1]["universe"]
        result |= {"s10": results[1]["q20"], "sq3": results[1]["q5"]}
    return result


# ---------- simulation ----------

def _positive(value) -> bool:
    return value is not None and pd.notna(value) and math.isfinite(float(value)) and float(value) > 0


def entry_codes(batch: dict) -> list[str]:
    if batch["rule"]["version"] in MECHANICAL_VERSIONS:
        return [r["code"] for r in batch["q20"] + batch["s10"]]
    codes = [r["code"] for r in batch["q20"]] + batch["l5"]["codes"]
    if batch["rule"]["version"] in {"screen-v1.2", "screen-v1.3"}:
        codes += (batch.get("sq3") or []) + (batch.get("sl3") or {}).get("codes", [])
    return list(dict.fromkeys(codes))


def opening_halts(suspensions, codes, day: str) -> tuple[set[str], set[str]]:
    """Separate an untradeable open from a full-day halt with no closing bar."""
    suspended = set()
    full_day = set()
    opening = datetime.strptime("09:30", "%H:%M").time()
    for row in suspensions[suspensions["ts_code"].isin(codes)].itertuples(index=False):
        timing = getattr(row, "suspend_timing", None)
        if timing is None or pd.isna(timing) or timing == "":  # no interval means a full-day suspension
            suspended.add(row.ts_code)
            full_day.add(row.ts_code)
            continue
        try:
            start, end = [datetime.strptime(t, "%H:%M").time() for t in timing.split("-")]
            if start >= end:
                raise ValueError("invalid interval")
        except (AttributeError, TypeError, ValueError) as exc:
            raise ScreenError(f"{day} {row.ts_code} 停牌时段无效：{timing}") from exc
        if start <= opening < end:
            suspended.add(row.ts_code)
    return suspended, full_day


def entry_prices(pro, day: str, codes: list[str]) -> dict:
    """Entry-day opens and adjustment factors; a seat stays cash when suspended or limit-up at the open.

    Missing data that is not a confirmed suspension means the day is not fully published: raise.
    """
    daily = market.retrying_query(pro, "daily", trade_date=day, fields="ts_code,open,close").set_index("ts_code")
    factor = market.retrying_query(pro, "adj_factor", trade_date=day).set_index("ts_code")["adj_factor"]
    limit = market.retrying_query(pro, "stk_limit", trade_date=day).set_index("ts_code")["up_limit"]
    suspensions = market.retrying_query(pro, "suspend_d", trade_date=day, suspend_type="S")
    suspended, _ = opening_halts(suspensions, codes, day)
    prices = {}
    for code in codes:
        if code in suspended:
            prices[code] = {"filled": False, "reason": "入场日停牌"}
            continue
        if code not in daily.index or not _positive(daily.at[code, "open"]):
            raise ScreenError(f"{day} {code} 开盘价未发布")
        if code not in limit.index or not _positive(limit[code]) or code not in factor.index or not _positive(factor[code]):
            raise ScreenError(f"{day} {code} 涨停价或复权因子未发布")
        if daily.at[code, "open"] >= limit[code]:
            prices[code] = {"filled": False, "reason": "入场日开盘涨停，买不进"}
        else:
            prices[code] = {"filled": True, "open": float(daily.at[code, "open"]), "adj": float(factor[code])}
    return prices


PRICE_INDEX = {"H00906.CSI": "000906.SH", "H00300.CSI": "000300.SH", "H00852.CSI": "000852.SH"}


def benchmark_entry_point(previous_close: float, price_open: float, price_previous_close: float) -> float:
    """Total-return entry point from the corresponding price index's opening ratio."""
    if not all(_positive(v) for v in (previous_close, price_open, price_previous_close)):
        raise ScreenError("指数开盘计算点位无效")
    value = float(previous_close) * float(price_open) / float(price_previous_close)
    if not _positive(value):
        raise ScreenError("指数计算点位无效")
    return value


def benchmark_prices(pro, start: str, end: str, field: str, benchmarks: dict) -> dict:
    """Total-return index level: latest close in [start, end], or the entry-day open.

    Total-return indexes publish no open; the open is the previous close scaled by the price
    index's open / previous close on that day (dividends do not move the index intraday).
    """
    out = {}
    for code in benchmarks:
        frame = market.retrying_query(pro, "index_daily", ts_code=code, start_date=start, end_date=end).sort_values("trade_date")
        if field == "open" and (frame.empty or str(frame["trade_date"].iloc[-1]) != end):
            # Total-return rows publish after the price index; the entry-day pre_close equals the
            # previous session's close (no exception in either benchmark since 2015), so use that.
            prev = [d for d in market.trade_days(pro, _compact(datetime.strptime(end, "%Y%m%d") - timedelta(days=20)), end)
                    if d < end][-1:]
            frame = market.retrying_query(pro, "index_daily", ts_code=code, start_date=prev[0], end_date=prev[0]) if prev else frame.iloc[0:0]
            if frame.empty or str(frame["trade_date"].iloc[-1]) != prev[0]:
                raise ScreenError(f"{code} {end} 及前一交易日的行情未发布")
            frame = frame.assign(trade_date=end, pre_close=frame["close"])
        if frame.empty or str(frame["trade_date"].iloc[-1]) != end:
            raise ScreenError(f"{code} {end} 的行情未发布")
        last = frame.iloc[-1]
        if last["ts_code"] != code or not _positive(last["close"]):
            raise ScreenError(f"{code} {end} 的指数代码或收盘点位无效")
        value = float(last["close"])
        if field == "open":
            price = market.retrying_query(pro, "index_daily", ts_code=PRICE_INDEX[code], start_date=end, end_date=end)
            if len(price) != 1 or str(price.iloc[0]["trade_date"]) != end or price.iloc[0]["ts_code"] != PRICE_INDEX[code]:
                raise ScreenError(f"{PRICE_INDEX[code]} {end} 的行情未发布或日期/代码不符")
            price = price.iloc[0]
            if not all(_positive(v) for v in (last["pre_close"], price["open"], price["pre_close"])):
                raise ScreenError(f"{code} {end} 的开盘计算点位无效")
            value = benchmark_entry_point(last["pre_close"], price["open"], price["pre_close"])
        if not _positive(value):
            raise ScreenError(f"{code} {end} 的计算点位无效")
        out[code] = {"date": str(last["trade_date"]), "value": value}
    return out


def mark_on(pro, batch: dict, day: str, previous: dict | None = None) -> dict:
    """Close × factor on `day` for every filled seat; a suspended code keeps its last valid close."""
    codes = [c for c, p in batch["entry"]["prices"].items() if p.get("filled")]
    daily = market.retrying_query(pro, "daily", trade_date=day, fields="ts_code,close").set_index("ts_code")["close"]
    factor = market.retrying_query(pro, "adj_factor", trade_date=day).set_index("ts_code")["adj_factor"]
    if daily.empty or factor.empty:
        raise ScreenError(f"{day} 日线或复权因子尚未发布")
    missing = [c for c in codes if c not in daily.index]
    suspended = set(market.retrying_query(pro, "suspend_d", trade_date=day, suspend_type="S")["ts_code"]) if missing else set()
    if unconfirmed := [c for c in missing if c not in suspended]:
        raise ScreenError(f"{day} {'、'.join(unconfirmed)} 行情未发布且无停牌记录")
    prices = {}
    for code in codes:
        if code in daily.index:
            if code not in factor.index or not _positive(daily[code]) or not _positive(factor[code]):
                raise ScreenError(f"{day} {code} 收盘价或复权因子无效")
            prices[code] = {"close": float(daily[code]), "adj": float(factor[code]), "date": day}
        elif previous and code in previous["prices"]:
            prices[code] = previous["prices"][code]
        else:  # suspended on `day`: last valid close since entry
            bars = market.retrying_query(pro, "daily", ts_code=code, start_date=batch["entry"]["date"], end_date=day,
                          fields="ts_code,trade_date,close").sort_values("trade_date")
            bars = bars[bars["close"].map(_positive)]
            if bars.empty:
                raise ScreenError(f"{code} 入场后没有有效收盘价")
            last = bars.iloc[-1]
            adj = market.retrying_query(pro, "adj_factor", ts_code=code, trade_date=last["trade_date"])["adj_factor"]
            if adj.empty or not _positive(adj.iloc[0]):
                raise ScreenError(f"{code} {last['trade_date']} 复权因子缺失")
            prices[code] = {"close": float(last["close"]), "adj": float(adj.iloc[0]), "date": str(last["trade_date"])}
    return {"date": day, "prices": prices,
            "benchmarks": benchmark_prices(pro, batch["entry"]["date"], day, "close", batch["rule"]["benchmarks"])}


def benchmark_day(pro, start: str, end: str, benchmarks: dict) -> str | None:
    """Latest session in [start, end] on which every benchmark close is published (they lag the stocks)."""
    days = None
    for code in benchmarks:
        frame = market.retrying_query(pro, "index_daily", ts_code=code, start_date=start, end_date=end)
        published = set(frame["trade_date"].astype(str)) if not frame.empty else set()
        days = published if days is None else days & published
    return max(days) if days else None


def update_marks(pro, batch: dict, day: str) -> dict:
    """Latest mark plus each horizon valued on its own first trading day on or after the target date."""
    marks = batch.get("marks") or {}
    latest = mark_on(pro, batch, day, marks.get("latest"))
    marks = marks | {"latest": latest}
    for months in batch["rule"]["horizons_months"]:
        key, target = f"{months}m", _months_after(batch["entry"]["date"], months)
        if key in marks.get("horizons", {}) or day < target:
            continue
        hday = next(d for d in market.trade_days(pro, target, day))  # day itself is a trading day >= target
        mark = latest if hday == day else mark_on(pro, batch, hday)
        marks = marks | {"horizons": (marks.get("horizons") or {}) | {key: returns(batch | {"marks": {"latest": mark}})}}
    return marks


# ---------- worker ----------

RETRY_MINUTES = 30


def _waiting(batch: dict, now: datetime) -> bool:
    """A failed fetch is retried only after RETRY_MINUTES."""
    attempted = (batch.get("marks") or {}).get("attempted")
    return bool(attempted) and now - datetime.fromisoformat(attempted) < timedelta(minutes=RETRY_MINUTES)


def recover(conn) -> None:
    """Interrupted screens must be started again explicitly; an interrupted entry is retried."""
    conn.execute("UPDATE batches SET status = 'failed', step = NULL, error = '初筛中断（服务重启），请重新开始',"
                 " updated_at = ? WHERE status = 'screening'", (db.now(),))
    conn.execute("UPDATE batches SET step = NULL, updated_at = ? WHERE status = 'frozen' AND step = 'entry'", (db.now(),))


def _marks_through(pro, batch: dict, day: str, stamp: str) -> dict:
    """Marks up to the latest session with published benchmarks; until that reaches `day`, retry later."""
    marked = benchmark_day(pro, batch["entry"]["date"], day, batch["rule"]["benchmarks"])
    marks = batch.get("marks") or {}
    # A saved mark for that session already carries every horizon due by then; do not revalue it.
    if marked and marked != (marks.get("latest") or {}).get("date"):
        marks = update_marks(pro, batch, marked)
    if marked == day:
        return marks | {"checked": stamp, "attempted": None}
    return marks | {"attempted": db.now()}


def _submit_candidate_research(conn, batch: dict) -> list[str]:
    try:
        _, manifest = registry._active_policy(conn)
        blocked = manifest["parameters"].get("untradable_boards")
        history = scans.ScanHistory(conn)
    except Exception as exc:
        log.exception("batch %s: cannot prepare candidate research", batch["id"])
        return [str(exc) or type(exc).__name__]

    gaps = []
    for row in batch["q20"] + batch["s10"]:
        try:
            code = stock_codes.normalize_key(row["code"])
            if not boards.advisable(code, blocked):
                continue
            card = scans.card_or_none(conn, code, history=history)
            if card is None or card["status"] != "有效":
                service.submit(conn, code, f"batch{batch['id']}:{code}", name=row.get("name"),
                               requester="screening-batch")
        except Exception as exc:
            log.exception("batch %s: cannot submit research for %s", batch["id"], row["code"])
            gaps.append(f"{row['code']}：{str(exc) or type(exc).__name__}")
    return gaps


def tick(conn) -> bool:
    """Advance at most one batch by one step; returns True when it did work."""
    rows = conn.execute(f"SELECT {', '.join(POLL_COLUMNS)} FROM batches WHERE status IN ('queued', 'frozen', 'tracking')"
                        " ORDER BY id").fetchall()
    now = datetime.now(SHANGHAI)
    for r in rows:
        batch = load(r)
        try:
            if batch["status"] == "queued":
                request_id = batch["request_id"]
                if request_id.startswith("monthly:") and request_id != f"monthly:{now:%Y-%m}":
                    raise ScreenError("自动月批已错过发起月份，不使用后来数据补跑")
                started = conn.execute("UPDATE batches SET status = 'screening', step = 'screen', updated_at = ?"
                                       " WHERE id = ? AND status = 'queued' RETURNING id",
                                       (db.now(), batch["id"])).fetchone()
                if started is None:
                    return False
                result = screen(rule=batch["rule"])
                if not result["q20"] and not result.get("s10"):
                    raise ScreenError("没有合格候选")
                step = "research" if batch["rule"]["version"] == "screen-v1.5" else None
                _save(conn, batch["id"], status="frozen", step=step, frozen_at=db.now(), **result)
                if step is None:
                    return True
                batch.update(result, status="frozen", step="research")
            if batch["step"] == "research":
                # The freeze has committed. A restart can finish this step without screening again.
                with db.transaction(conn):
                    claimed = conn.execute("UPDATE batches SET step=NULL, updated_at=? WHERE id=? "
                                           "AND status='frozen' AND step='research' RETURNING id",
                                           (db.now(), batch["id"])).fetchone()
                    if claimed and (gaps := _submit_candidate_research(conn, batch)):
                        conn.execute("UPDATE batches SET universe=json_set(universe, '$.research_gaps', json(?)) "
                                     "WHERE id=?", (json.dumps(gaps, ensure_ascii=False), batch["id"]))
                return True
            stamp = now.strftime("%Y%m%d")
            if now.hour < MARK_HOUR or (batch.get("marks") or {}).get("checked") == stamp or _waiting(batch, now):
                continue
            pro = market.client()
            if batch["status"] == "frozen":
                frozen = datetime.fromisoformat(batch["frozen_at"]).strftime("%Y%m%d")
                days = [d for d in market.trade_days(pro, frozen, stamp) if d > frozen]
                if not days:
                    _save(conn, batch["id"], marks=(batch.get("marks") or {}) | {"checked": stamp, "attempted": None})
                    continue
                # Claim the entry so a release check sees it in progress; recover() releases a stale claim.
                if conn.execute("UPDATE batches SET step = 'entry', updated_at = ? WHERE id = ? AND status = 'frozen'"
                                " AND step IS NULL RETURNING id", (db.now(), batch["id"])).fetchone() is None:
                    continue
                codes = entry_codes(batch)
                entry = {"date": days[0], "prices": entry_prices(pro, days[0], codes),
                         "benchmarks": benchmark_prices(pro, days[0], days[0], "open", batch["rule"]["benchmarks"])}
                batch = batch | {"entry": entry}
                marks = _marks_through(pro, batch, days[-1], stamp)
                _save(conn, batch["id"], status="closed" if horizons_complete(batch["rule"], marks) else "tracking",
                      step=None, entry=entry, error=None, marks=marks)
                return True
            day = market.trade_days(pro, batch["entry"]["date"], stamp)[-1]
            marks = _marks_through(pro, batch, day, stamp)
            _save(conn, batch["id"], status="closed" if horizons_complete(batch["rule"], marks) else "tracking",
                  error=None, marks=marks)
            return True
        except Exception as exc:
            if not isinstance(exc, ScreenError):
                log.exception("batch %s failed", batch["id"])
            if batch["status"] == "queued":
                updated = conn.execute("UPDATE batches SET status = 'failed', step = NULL, error = ?, updated_at = ?"
                                       " WHERE id = ? AND status IN ('queued', 'screening') RETURNING id",
                                       (str(exc) or type(exc).__name__, db.now(), batch["id"])).fetchone()
            else:  # frozen/tracking keep going; retried after RETRY_MINUTES
                marks = (batch.get("marks") or {}) | {"attempted": db.now()}
                updated = conn.execute("UPDATE batches SET step = NULL, error = ?, marks = ?, updated_at = ?"
                                       " WHERE id = ? AND status = ? AND marks IS ? RETURNING id",
                                       (str(exc) or type(exc).__name__, json.dumps(marks, ensure_ascii=False), db.now(),
                                        batch["id"], batch["status"], r["marks"])).fetchone()
            return updated is not None
    return False


def main() -> None:
    """Command-line screen without saving a batch: prints the funnel and Q20."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    result = screen()
    print(json.dumps({"as_of": result["as_of"], "funnel": result["universe"]["funnel"],
                      "q20": [{k: r.get(k) for k in ("code", "name", "industry", "score", "roe", "cash", "growth", "pe")}
                              for r in result["q20"]], "q5": result["q5"]}, ensure_ascii=False, indent=1,
                     default=lambda v: None if isinstance(v, float) and math.isnan(v) else v))


if __name__ == "__main__":
    main()
