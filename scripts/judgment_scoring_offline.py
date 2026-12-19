#!/usr/bin/env python3
"""Offline research judgment scoring: V0, V1, V3 (H1/H3), V4, V5, A3, and unselected opportunities.

Opens the target SQLite database strictly read-only (?mode=ro); never writes to app.db, never
registers scheduled tasks, and never invokes research models. See docs/judgment-validation.md.

  uv run python scripts/judgment_scoring_offline.py --database /path/to/app.db
  uv run python scripts/judgment_scoring_offline.py --database /path/to/app.db --forecasts --frozen --html review.html --json review.json
  uv run python scripts/judgment_scoring_offline.py --database /path/to/app.db --hypotheses --json hypotheses.json
  uv run python scripts/judgment_scoring_offline.py --database /path/to/app.db --stances
  uv run python scripts/judgment_scoring_offline.py --database /path/to/app.db --agenda
  uv run python scripts/judgment_scoring_offline.py --database /path/to/app.db --zones --json zones.json
  uv run python scripts/judgment_scoring_offline.py --database /path/to/app.db --opportunities --json opportunities.json
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import closing
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import cache
from heapq import heappop, heappush
import json
import logging
import math
from pathlib import Path
import sqlite3
import statistics
import sys

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from a_share_research import (
    agenda,
    batches,
    capital_recommendations as capital,
    capital_scoring,
    forecasts,
    fs_atomic,
    market,
    report as report_body,
    research_queries,
    stance as stances,
    valuation,
)
from a_share_research.core import stock_codes
from a_share_research.core.market_data import compact_date, months_after, positive_finite
from a_share_research.db import SHANGHAI
from a_share_research.report import RunIntent
from a_share_research.research_queries import HOLDINGS_AWARE, report_fields_sql
from scripts.research_cohorts import profile_audit, role_key

log = logging.getLogger(__name__)

# ---------- shared constants ----------

BENCHMARK = "H00906.CSI"  # CSI 800 total-return index
HORIZONS = (20, 60, 120)  # trading days after entry
LEFT_TAIL = -0.30
SESSION_OPEN = time(9, 30)
HAS_QUESTION = "coalesce(json_extract(u.request, '$.question'), '') != ''"

# Rows whose values are point-in-time balances; every other 亿元 row is a cumulative flow within the year.
FORECAST_BALANCES = {
    "T.cash", "T.interest_debt", "T.receivables", "T.inventory", "T.contract_liab", "T.goodwill",
    "T.equity_parent", "T.minority_equity", "T.invested_capital", "T.rd_capitalized",
}

H3_FLAT = 0.01
H3_MAX_DAYS = 10
H3_NOTE = (
    "H3 方向是固定价格下模型中性情景价值的变化，不是价格预测；目标年度滚动、"
    "期限不同时仍在同一价格和日期比较年化回报。latest 为中途参考；不计算 p 值。"
)

AGENDA_UNDECIDED = agenda.NO_EVIDENCE
AGENDA_ADVERSE = frozenset({"已发生", "已触发"})
AGENDA_GROUPS = ("存在已发生或已触发", "全部判定且无此类事项", "未判明")

PE_RULE = "pe-percentile-5y"
PE_WINDOW = 1250
PE_MINIMUM = 250
ZONE_HORIZONS = tuple(f"{h}d" for h in HORIZONS) + ("latest",)
ZONE_METHOD = {
    "entry": "报告按完成时间排序，从 entry_day 生效；同日生效取最后一份，不按月去重。",
    "observation": "每规则连续区间首日；换报告但区间不变不新增。无收盘或无法判定的日子跳过，不开启也不中断连续段。",
    "return": "观测后的下一交易日收盘起算；起点缺价不顺延。到期缺收盘仅已确认全天停牌沿用入场后最近有效收盘，未证实缺口或短停不顶替。收益复用 V0 复权价和中证800全收益。",
    "pe": "此前 1250 个交易日（不含当日）的正 PE，至少 250 个；分位=严格小于当日 PE 的样本数/有效样本数。<30%低位，>70%高位，其余中位。",
    "v2": "valuation-v2（三情景概率加权期望回报）与 v1 用同一套观测与收益口径并行记分；只有带 v2 的报告才有 v2 观测，分歧与重叠统计仍只比较 v1 与 PE。",
    "disagreement": "两规则段首日的并集，按公司×观测日去重；当日支持区对高位，或透支区对低位才计分歧，中性和缺失不计。",
    "overlap": "同时为两规则段首日的比例；另按规则×期限统计同公司收益窗口与此前窗口相交（不含仅共用端点）的观测数及配对数。",
    "sample": "n 和公司数只计该期限可记分的观测；同时列出总观测及待记分数。财报期取报告财务表最新期。",
    "interpretation": "仅描述样本，不作有效性结论；未到期或不足约60条估值规则120日观测时证据不足。观测与重叠收益不是独立判断。",
}


# ---------- shared identity, cohort and excess-return primitives ----------

def scoring_identity(body: dict) -> dict:
    judgment = body.get("judgment") or {}
    identity = {"contract": judgment.get("contract"), "profile_sha256": judgment.get("profile_sha256") or "未记录"}
    if "author" in judgment or "reviewer" in judgment:
        identity["models"] = model_roles(body)
    return identity


def row_mode(row: dict) -> str:
    """Forecast items carry input_mode; report rows name holdings-aware research as their source."""
    return row.get("input_mode") or ("holdings_context" if row.get("source") == "holdings_context" else "blind")


def split_modes(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """(blind, holdings-aware): totals, cut points and maturity gates never pool the two."""
    return ([r for r in rows if row_mode(r) == "blind"], [r for r in rows if row_mode(r) != "blind"])


def _mode_key(mode: str) -> dict:
    """Blind groups keep their earlier shape; only holdings-aware ones are labelled."""
    return {} if mode == "blind" else {"input_mode": mode}


def _mode_suffix(group: dict) -> str:
    return "" if group.get("input_mode", "blind") == "blind" else "·知仓"


def scoring_cohorts(rows: list[dict]) -> dict:
    groups = {}
    for row in rows:
        groups.setdefault((row.get("contract"), row_mode(row)), []).append(row)
    return groups


def _profile_key(row: dict) -> tuple:
    return row.get("contract"), role_key(row.get("models", {}), row.get("profile_sha256")), row_mode(row)


def _profile_label(group: dict) -> str:
    return group["profile_sha256"] or "、".join(group["profile_sha256s"])


def profile_groups(rows: list[dict]):
    """Partition already selected samples, preserving all first-report and maturity rules."""
    groups = {}
    for row in rows:
        groups.setdefault(_profile_key(row), []).append(row)
    for (contract, _, mode), group in groups.items():
        yield {"contract": contract, **profile_audit(group)} | _mode_key(mode), group


def filter_contract(rows: list[dict], contract: int | None) -> list[dict]:
    """Apply before any first-report dedup, so another contract's earlier report never takes this contract's slot."""
    return rows if contract is None else [r for r in rows if r.get("contract") == (contract or None)]


def contract_counts(rows: list[dict]) -> list[dict]:
    """Count distinct input reports (not checkpoint/observation rows), or batches."""
    groups = {}
    for row in rows:
        key = (row_mode(row), row.get("contract"))
        identity = ("batch", row["batch"]) if "batch" in row else ("report", row.get("report", row.get("id")))
        groups.setdefault(key, set()).add(identity)
    return [
        {"contract": contract, "label": ("未记录" if contract is None else str(contract)) + _mode_suffix(_mode_key(mode)),
         "count": len(groups[mode, contract])} | _mode_key(mode)
        for mode, contract in sorted(groups, key=lambda k: (k[0] != "blind", -1 if k[1] is None else k[1]))
    ]


def contract_line(rows: list[dict]) -> str:
    return "按判断契约的入样数：" + ("，".join(f"{g['label']} {g['count']}" for g in contract_counts(rows)) or "无")


def source(intent: RunIntent, holdings_aware: bool, *, batch_question: bool = False) -> str | None:
    if intent in ("feedback", "price", "diagnostic"):
        return None
    if holdings_aware:
        return "holdings_context"
    return "batch" if intent == "batch_screen" and batch_question else "active"


def entry_day(completed: datetime, trade_days: list[str]) -> str | None:
    """First session whose open is at or after the report's completion (a full session of trading on it)."""
    for day in trade_days:
        if datetime.combine(date.fromisoformat(f"{day[:4]}-{day[4:6]}-{day[6:]}"), SESSION_OPEN, SHANGHAI) >= completed:
            return day
    return None


def first_per_month(reports: list[dict]) -> list[dict]:
    """Keep each (source, code, natural month)'s earliest report so repeated research is not counted twice."""
    first = {}
    for report in sorted(reports, key=lambda r: r["completed"]):
        first.setdefault((report["source"], report["code"], report["completed"].strftime("%Y-%m")), report)
    return list(first.values())


HaltLookup = Callable[[str], set[str]]


def value_on(series: Mapping[str, float], day: str, *,
             suspended: bool = False, earliest: str | None = None) -> float | None:
    """Valid value on `day`, carrying the last valid close only on a confirmed full-day suspension."""
    if day in series:
        value = series[day]
        return float(value) if positive_finite(value) else None
    if not suspended:
        return None
    days = [d for d in series if d < day and (earliest is None or d >= earliest) and positive_finite(series[d])]
    return float(series[max(days)]) if days else None


def excess(stock: Mapping[str, float], bench: Mapping[str, float], start: str, end: str, *,
           stock_start: float | None = None, benchmark_start: float | None = None,
           code: str = "", halted_on: HaltLookup | None = None) -> dict | None:
    """Simple stock and benchmark returns from the `start` close to the `end` close, and their difference."""
    s0 = stock.get(start) if stock_start is None else stock_start
    b0 = bench.get(start) if benchmark_start is None else benchmark_start
    b1 = bench.get(end)
    if not all(positive_finite(v) for v in (s0, b0, b1)):
        return None
    suspended = end not in stock and halted_on is not None and code[:6] in halted_on(end)
    s1 = value_on(stock, end, suspended=suspended, earliest=start)
    if s1 is None:
        return None
    stock_ret, bench_ret = float(s1) / float(s0) - 1, float(b1) / float(b0) - 1
    return {"stock": stock_ret, "benchmark": bench_ret, "excess": stock_ret - bench_ret}


def horizon_dates(trade_days: list[str], entry: str, last: str) -> dict[str, str]:
    """End date of each matured horizon plus 'latest'; a horizon not yet reached by `last` is omitted."""
    after = [d for d in trade_days if entry <= d <= last]
    out = {f"{h}d": after[h] for h in HORIZONS if len(after) > h}
    if len(after) > 1:
        out["latest"] = after[-1]
    return out


def excess_stats(values: list[float]) -> dict:
    """Statistics for an excess-return sample; an empty sample has no measurable return."""
    n = len(values)
    return {
        "n": n,
        "mean": statistics.fmean(values) if n else None,
        "median": statistics.median(values) if n else None,
        "beat": sum(v > 0 for v in values) / n if n else None,
        "left_tail": sum(v <= LEFT_TAIL for v in values) / n if n else None,
    }


def summarize(rows: list[dict], key: str) -> list[dict]:
    """Pool contracts and profiles within the same input mode, source, group and horizon."""
    groups: dict[tuple, list[float]] = {}
    for row in rows:
        for horizon, result in row["returns"].items():
            groups.setdefault((row_mode(row), row["source"], row[key], horizon), []).append(result["excess"])
    return [
        {**_mode_key(mode), "source": src, key: group, "horizon": horizon, **excess_stats(values)}
        for (mode, src, group, horizon), values in sorted(groups.items(), key=lambda kv: str(kv[0]))
    ]


def size_bucket(mv: float | None, cuts: tuple[float, float]) -> str:
    if mv is None:
        return "未知"
    return "小" if mv <= cuts[0] else "中" if mv <= cuts[1] else "大"


def assign_size_buckets(rows: list[dict]) -> None:
    """Cut the observed market values within each research input mode, pooled across contracts."""
    for cohort in split_modes(rows):
        sizes = sorted(r["mv"] for r in cohort if r["mv"] is not None)
        cuts = (sizes[len(sizes) // 3], sizes[2 * len(sizes) // 3]) if len(sizes) >= 3 else (float("inf"), float("inf"))
        for row in cohort:
            row["size"] = size_bucket(row["mv"], cuts)


def original_report_rows(database, fields, where=""):
    """Read only the columns a scoring pass needs from the common original-report population."""
    uri = Path(database).expanduser().resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        yield from conn.execute(f"""
            SELECT r.id, r.code, r.name, r.created_at, u.intent, {HOLDINGS_AWARE}, {HAS_QUESTION}, {fields}
            FROM reports r JOIN runs u ON u.id = r.run_id
            WHERE r.passed = 1 AND u.kind = 'research' AND u.replay_of IS NULL {where}
        """)


def halt_lookup(pro) -> HaltLookup:
    """One day-wide request per missing date, scoped to this scoring run."""
    @cache
    def halted_on(day: str) -> set[str]:
        rows = market.retrying_query(pro, "suspend_d", trade_date=day, suspend_type="S")
        if rows.empty or "trade_date" not in rows:
            return set()
        return market.full_day_halts(rows.loc[rows["trade_date"].astype(str).eq(day)])

    return halted_on


def full_day_suspensions(pro, gaps: Iterable[tuple[str, str]]) -> dict[str, set[str]]:
    """Confirm gaps across the price-wait windows without counting partial suspensions."""
    halted_on = halt_lookup(pro)
    confirmed: dict[str, set[str]] = {}
    for code, day in gaps:
        if code[:6] in halted_on(day):
            confirmed.setdefault(code[:6], set()).add(day)
    return confirmed


def _date_series(frame: pd.DataFrame, field: str, label: str) -> pd.Series:
    """Index a TuShare daily table by trade_date string and reject duplicate dates."""
    if frame.empty:
        return pd.Series(dtype=object, name=field)
    indexed = frame.assign(trade_date=frame["trade_date"].astype(str)).set_index("trade_date")[field]
    if not indexed.index.is_unique:
        raise market.ScreenError(f"{label} 存在重复交易日")
    return indexed


def _closing_prices(pro, code: str, start: str, end: str) -> Iterator[tuple[str, float, float]]:
    """Yield each trading day's raw and factor-adjusted close."""
    bars = market.retrying_query(pro, "daily", ts_code=code, start_date=start, end_date=end, fields="trade_date,close")
    if bars.empty:
        return
    close = _date_series(bars, "close", f"{code} daily")
    factors = market.retrying_query(pro, "adj_factor", ts_code=code, start_date=start, end_date=end)
    factor = _date_series(factors, "adj_factor", f"{code} adj_factor").reindex(close.index)
    for day, raw_val, factor_val in zip(close.index, close, factor):
        if not positive_finite(raw_val) or not positive_finite(factor_val):
            raise market.ScreenError(f"{code} {day} 收盘价或复权因子无效")
        raw = float(raw_val)
        adjusted = raw * float(factor_val)
        if not positive_finite(adjusted):
            raise market.ScreenError(f"{code} {day} 收盘价或复权因子无效")
        yield day, raw, adjusted


def _benchmark_closes(pro, start: str, end: str) -> dict[str, float]:
    frame = market.retrying_query(pro, "index_daily", ts_code=BENCHMARK, start_date=start, end_date=end)
    if frame.empty:
        return {}
    closes = _date_series(frame, "close", BENCHMARK)
    out = {}
    for day, close in closes.items():
        if not positive_finite(close):
            raise market.ScreenError(f"{BENCHMARK} {day} 收盘点位无效")
        out[day] = float(close)
    return out


def _pct(v: float | None) -> str:
    return f"{v * 100:+.1f}%" if v is not None else "—"


# ---------- V0: post-report excess returns ----------

def _load_eligible_reports(database: str, contract: int | None = None) -> list[dict]:
    """Passed, non-replay, non-feedback research reports from a read-only connection, before monthly dedup."""
    reports = []
    keys = ("judgment", "stance_calc", "stance", "valuation_calc")
    rows = original_report_rows(database, f"r.verdict, {report_fields_sql(keys)}")
    for report_id, code, name, created, intent, aware, has_question, verdict, fields in rows:
        src = source(intent, bool(aware), batch_question=bool(has_question))
        if src is None:
            continue
        body = report_body.load_report_body(fields, fields=keys)
        calc = body["stance_calc"]
        trigger = body["stance"].get("trigger") if body["stance"] else None
        reports.append({
            "id": report_id, "code": code, "name": name, "verdict": verdict, "source": src,
            "completed": datetime.fromisoformat(created), **scoring_identity(body),
            "stance": calc["action"] if calc else "未记录", "stance_calc": calc,
            "trigger": calc.get("trigger", trigger) if calc else None,
            "add_trigger": calc.get("add_trigger") if calc else None,
            "boundary": stances.on_boundary(body["valuation_calc"]),
        })
    return filter_contract(reports, contract)


def load_reports(database: str, contract: int | None = None) -> list[dict]:
    """Passed, non-replay, non-feedback research reports from a read-only connection."""
    return first_per_month(_load_eligible_reports(database, contract))


def _first_stance_per_month(reports: list[dict]) -> list[dict]:
    return first_per_month([r for r in reports if r["stance"] != "未记录"])


def score(pro, reports: list[dict], today: date) -> list[dict]:
    end = compact_date(today)
    start = min(r["completed"] for r in reports).date() if reports else today
    trade_days = market.trade_days(pro, compact_date(start), end)
    bench = _benchmark_closes(pro, trade_days[0], end) if trade_days else {}
    last = max(bench, default=None)  # total-return index publishes after stocks; never score beyond it
    rows = []
    halted_on = halt_lookup(pro)
    for report in reports:
        entry = entry_day(report["completed"], trade_days)
        row = report | {"entry": entry, "returns": {}, "mv": None}
        if entry and last and entry <= last:
            stock = {day: adjusted for day, _, adjusted in _closing_prices(pro, report["code"], entry, last)}
            basic = market.retrying_query(pro, "daily_basic", ts_code=report["code"], trade_date=entry, fields="total_mv")
            if len(basic) > 1:
                raise market.ScreenError(f"{report['code']} {entry} daily_basic 存在重复行")
            mv = basic["total_mv"].iloc[0] if not basic.empty else None
            row["mv"] = float(mv) / 1e4 if positive_finite(mv) else None  # 亿元
            for horizon, day in horizon_dates(trade_days, entry, last).items():
                if result := excess(stock, bench, entry, day, code=report["code"], halted_on=halted_on):
                    row["returns"][horizon] = result | {"date": day}
        rows.append(row)
    assign_size_buckets(rows)
    return rows


def excess_returns(pro, database: str, today: date, contract: int | None = None) -> dict:
    """V0: first report per company-month, plus the month's first stance report when it differs."""
    eligible = _load_eligible_reports(database, contract)
    stance_reports = _first_stance_per_month(eligible)
    rows = score(pro, first_per_month(eligible), today)
    by_id = {row["id"]: row for row in rows}
    extra = [r for r in stance_reports if r["id"] not in by_id]
    if extra:
        by_id.update((row["id"], row) for row in score(pro, extra, today))
    stance_rows = [by_id[r["id"]] for r in stance_reports]
    summary = {"verdict": summarize(rows, "verdict"), "size": summarize(rows, "size"), "stance": summarize(stance_rows, "stance")}
    return {
        "rows": rows, "summary": summary, "contracts": contract_counts(rows),
        "stance_rows": stance_rows, "stance_contracts": contract_counts(stance_rows),
    }


def capital_review(database: str) -> dict:
    """Read frozen inputs only. A complete answer or a valid citation is not a quality verdict."""
    rows, legacy = [], []
    with closing(sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        book = conn.execute("SELECT account_scope FROM account_books WHERE is_bound=1").fetchone()
        if not book:
            raise ValueError("没有绑定账本，无法确定资金建议范围")
        tasks = [dict(t) for t in conn.execute(
            "SELECT id, close_day, status FROM capital_decision_tasks WHERE scope=? AND status!='done' ORDER BY id DESC",
            (book[0],))]
        for row in conn.execute(f"""
            SELECT r.id, r.close_day, r.snapshot, r.proposal, r.ruling FROM capital_recommendations r
            WHERE r.account_scope=? AND {capital.LATEST_PER_CLOSE_DAY} ORDER BY r.close_day DESC
        """, (book[0],)):
            snapshot, proposal, ruling = (json.loads(row[key]) for key in ("snapshot", "proposal", "ruling"))
            ref = dict(id=row["id"], close_day=row["close_day"], path=f"/capital/{row['id']}")
            if "review_items" not in snapshot or "citable_evidence" not in snapshot:
                legacy.append(ref)
                continue
            responses = proposal.get("review_responses", {})
            reviews = [item | {"response": responses.get(item["id"])} for item in snapshot["review_items"]]
            issues = []
            if set(responses) != {item["id"] for item in reviews} or not all(v.strip() for v in responses.values()):
                issues.append("复查项与回应不完整或不对应")
            evidence = {item["id"]: item for item in snapshot["citable_evidence"]}
            ids = dict.fromkeys(key for change in proposal["changes"] for key in change.get("evidence_ids", []))
            if ids.keys() - evidence.keys():
                issues.append("引用的冻结依据缺失")
            net = capital.stock_trades(capital.net_trades(ruling["legs"]))
            previous = snapshot.get("previous_decision")
            switch = None
            if previous and previous["same_ledger"] and proposal["decision"] == "change":
                changed, relevant = capital.switch_basis(
                    capital.stock_trades(previous["net_shares"]), net,
                    [capital.DecisionEvidence(**evidence[key]) for key in ids if key in evidence])
                if changed:
                    switch = dict(codes=changed, new_evidence_ids=relevant)
                    if not relevant:
                        issues.append("同账本换案缺少相关新依据")
            rows.append(ref | dict(decision=proposal["decision"], keep_reason=proposal.get("keep_reason"),
                                   reviews=reviews, net_shares=net, previous=previous, switch=switch,
                                   changes=proposal["changes"], evidence=list(evidence.values()), issues=issues,
                                   alternatives=[a["verdict"] for a in proposal.get("alternatives", [])],
                                   rulings=[{k: leg[k] for k in ("code", "side", "requested_shares", "executed_shares",
                                                                "status", "reason_code", "detail") if k in leg}
                                            for leg in ruling["legs"]]))
    return dict(rows=rows, missing_decisions=legacy, unfinished_tasks=tasks)


def score_opportunities(pro, database: str, today: date) -> dict:
    samples, missing = capital_scoring.opportunity_samples(database)
    rows = score(pro, samples, today) if samples else []
    return dict(rows=rows, summary=summarize(rows, "reason"), missing_decisions=missing)


# ---------- V1: checkpoint forecasts ----------

def describe_forecast(forecast: dict, table: list[dict]) -> str:
    row = next((r for r in table if r["id"] == forecast.get("metric")), {})
    return (
        f"{row.get('label', forecast.get('metric'))} {forecast.get('period')}："
        f"{forecast.get('low')}–{forecast.get('high')}{row.get('unit', '')}，把握 {forecast.get('confidence')}%"
    )


def forecast_baseline(metric: str, unit: str, period: str, base: str, values: dict[str, Decimal]) -> Decimal | None:
    """Naive forecast: ratios and balances stay at the base value; cumulative flows grow at the base period's YTD rate."""
    if base not in values:
        return None
    if unit != "亿元" or metric in FORECAST_BALANCES:
        return values[base]
    prior_base, prior_period = f"{int(base[:4]) - 1}{base[4:]}", f"{int(period[:4]) - 1}{period[4:]}"
    if prior_base not in values or prior_period not in values or values[prior_base] == 0:
        return None
    # Same-period prior-year value scaled by the base period's growth (a Q1 forecast uses the full prior year).
    return values[prior_period] * values[base] / values[prior_base]


def _row_values(row: dict) -> dict[str, Decimal]:
    return {p: Decimal(str(v)) for p, v in (row.get("exact_values") or row.get("values") or {}).items()}


def score_forecast(forecast: dict, base: str, row: dict, written: dict) -> dict:
    """Score against a later table row; 'pending' until the forecast period is disclosed.

    `written` is the same row as frozen in the report's own table: the naive forecast is built from it, so a
    later restatement of the base data cannot move the yardstick. `restated` flags that the base value changed.
    """
    values, frozen = _row_values(row), _row_values(written)
    period = forecast["period"]
    if reason := row.get("unavailable", {}).get(period):
        return {"status": "unavailable", "reason": reason}
    if period not in values:
        if values and max(values) > period:
            return {"status": "unavailable", "reason": "当前表缺少已过目标期间数值，不能当作尚未披露"}
        return {"status": "pending"}
    actual, low, high = values[period], Decimal(str(forecast["low"])), Decimal(str(forecast["high"]))
    naive = forecast_baseline(forecast["metric"], written.get("unit", ""), period, base, frozen)
    mid = (low + high) / 2
    return {
        "status": "scored", "actual": float(actual), "hit": low <= actual <= high,
        "baseline": float(naive) if naive is not None else None,
        "beat_baseline": abs(mid - actual) < abs(naive - actual) if naive is not None else None,
        "restated": base in frozen and base in values and frozen[base] != values[base],
    }


def period_ended(period: str, today: date) -> bool:
    """A period cannot be disclosed before the day after it ends; skips the financials fetch (~2.5 s/company)."""
    return date.fromisoformat(period) < today


def summarize_forecasts(scored: list[dict]) -> dict:
    """Score first forecasts only. Report updates, companies and target periods separately from calibration."""
    first = [s for s in scored if s["first"]]
    done = [s for s in first if s["result"]["status"] == "scored"]
    by_confidence = {}
    for level in forecasts.CONFIDENCE:
        group = [s for s in done if s["forecast"]["confidence"] == level]
        if group:
            by_confidence[level] = {"n": len(group), "hit": sum(s["result"]["hit"] for s in group) / len(group)}
    compared = [s for s in done if s["result"]["beat_baseline"] is not None]
    clean_compared = [s for s in compared if _item_baseline_note(s) is None]
    return {
        "total": len(first), "updates": len(scored) - len(first), "scored": len(done),
        "pending": sum(s["result"]["status"] == "pending" for s in first),
        "unavailable": sum(s["result"]["status"] == "unavailable" for s in first),
        "unchecked": sum(s["result"]["status"] == "unchecked" for s in first),
        "companies": len({s["code"] for s in first}), "periods": len({s["forecast"]["period"] for s in first}),
        "restated": sum(bool(s["result"].get("restated")) for s in done),
        "by_confidence": by_confidence,
        "beat_baseline": sum(s["result"]["beat_baseline"] for s in compared) / len(compared) if compared else None,
        "compared": len(compared),
        "distorted_compared": len(compared) - len(clean_compared),
        "clean_beat_baseline": (
            sum(s["result"]["beat_baseline"] for s in clean_compared) / len(clean_compared)
            if clean_compared else None
        ),
        "clean_compared": len(clean_compared),
    }


def model_roles(body: dict) -> dict:
    """Frozen configuration only, never infer historical roles from today's environment."""
    judgment = body.get("judgment") or {}
    return {
        role: {key: (judgment.get(role) or {}).get(key) for key in ("provider", "model", "reasoning", "max_tokens")
               if key != "max_tokens" or key in (judgment.get(role) or {})}
        for role in ("author", "reviewer")
    }


def model_label(role: dict) -> str:
    return " / ".join(str(role.get(k) or "未记录") for k in ("provider", "model", "reasoning"))


def _item_baseline_note(item: dict) -> str | None:
    if "diagnostics" in item:
        return item["diagnostics"].get("baseline_note")
    written = item.get("written")
    base = item.get("base")
    if not written or not base:
        return None
    frozen = {p: Decimal(str(v)) for p, v in (written.get("exact_values") or written.get("values") or {}).items()}
    return baseline_distortion(item["forecast"], base, written, frozen)


def baseline_distortion(forecast: dict, base: str, written: dict, frozen: dict[str, Decimal]) -> str | None:
    """Flag cumulative-flow naive baselines distorted by sign flips, negative bases, or tiny denominators."""
    metric, unit = forecast.get("metric"), written.get("unit", "")
    if unit != "亿元" or metric in FORECAST_BALANCES:
        return None
    period = forecast.get("period", "")
    prior_base, prior_period = f"{int(base[:4]) - 1}{base[4:]}", f"{int(period[:4]) - 1}{period[4:]}"
    if base not in frozen or prior_base not in frozen or prior_period not in frozen or frozen[prior_base] == 0:
        return None
    vb, vpb = frozen[base], frozen[prior_base]
    if vb * vpb < 0:
        return "基期与上年同期异号，比例外推失真"
    if vpb < 0:
        return "上年同期基期为负，比例外推失真"
    if abs(vb / vpb) >= 5:
        return "基期同比变动≥5倍，比例外推可能失真"
    return None


def forecast_diagnostics(item: dict) -> dict:
    """Descriptive measures, not a new score. Percentage differences are percentage points; original value units are retained."""
    forecast, written, result = item["forecast"], item["written"], item["result"]
    low, high = Decimal(str(forecast["low"])), Decimal(str(forecast["high"]))
    width, midpoint = high - low, (high + low) / 2
    frozen = {p: Decimal(str(v)) for p, v in (written.get("exact_values") or written.get("values") or {}).items()}
    naive = forecast_baseline(forecast["metric"], written.get("unit", ""), forecast["period"], item["base"], frozen)
    # A zero denominator has no relative interpretation, not zero error or width.
    ratio = lambda n, d: float(n / abs(d)) if d is not None and d != 0 else None
    out = {
        "width": float(width), "unit": written.get("unit", ""),
        "difference_unit": "百分点" if written.get("unit") == "%" else written.get("unit", ""),
        "baseline": float(naive) if naive is not None else None,
        "baseline_note": baseline_distortion(forecast, item["base"], written, frozen),
        "width_to_baseline": ratio(width, naive), "width_to_actual": None,
        "midpoint_absolute_error": None, "baseline_absolute_error": None,
    }
    if result["status"] == "scored":
        actual = Decimal(str(result["actual"]))
        out.update(
            width_to_actual=ratio(width, actual), midpoint_absolute_error=float(abs(midpoint - actual)),
            baseline_absolute_error=float(abs(naive - actual)) if naive is not None else None,
        )
    return out


def _role_labels(rows: list[dict]) -> dict:
    # Historical reports without a profile may list more than one model in the same cohort.
    models = [row.get("models") or model_roles({}) for row in rows]
    return {role: "、".join(sorted({model_label(model[role]) for model in models})) for role in ("author", "reviewer")}


def confidence_coverage(items: list[dict]) -> list[dict]:
    """First forecasts per stated confidence level and their result status."""
    out = []
    for level in forecasts.CONFIDENCE:
        group = [i["result"]["status"] for i in items if i["first"] and i["forecast"]["confidence"] == level]
        out.append(
            {"confidence": level, "total": len(group)}
            | {status: group.count(status) for status in ("scored", "pending", "unchecked", "unavailable")}
        )
    return out


def mark_first(items: list[dict]) -> list[dict]:
    """A forecast's identity is input mode × company × metric × target period; the earliest report holds the first one."""
    seen = set()
    for item in sorted(items, key=lambda i: (i["created"], i["report"], i["index"])):
        key = (item.get("input_mode", "blind"), item["code"], item["forecast"]["metric"], item["forecast"]["period"])
        item["first"] = key not in seen
        seen.add(key)
    return items


def forecast_review(scored: list[dict]) -> dict:
    """Use the existing first-sample flags before grouping; never give a rerun a new scoring slot."""
    items = [dict(item, diagnostics=forecast_diagnostics(item)) for item in scored]
    groups = {}
    shadowed = {}
    for item in items:
        key = _profile_key(item)
        (groups if item["first"] else shadowed).setdefault(key, []).append(item)
    cohorts = []
    # Stable identity order, not a model performance ranking.
    for (contract, _, mode), group in sorted(groups.items(), key=lambda pair: str(pair[0])):
        strata = {}
        for item in group:
            key = (item["forecast"]["confidence"], item["forecast"]["metric"], item["diagnostics"]["unit"])
            strata.setdefault(key, []).append(item)
        width_groups = []
        for (confidence, metric, unit), rows in sorted(strata.items(), key=lambda pair: str(pair[0])):
            diagnostics = [i["diagnostics"] for i in rows]
            clean = [d for d in diagnostics if d["baseline_note"] is None]
            width_group = {
                "confidence": confidence, "metric": metric, "unit": unit,
                **summarize_forecasts(rows), "distorted_baselines": len(rows) - len(clean),
            }
            for prefix, sample in (("", diagnostics), ("clean_", clean)):
                widths = [d["width_to_baseline"] for d in sample if d["width_to_baseline"] is not None]
                width_group[prefix + "width_compared"] = len(widths)
                width_group[prefix + "median_width_to_baseline"] = statistics.median(widths) if widths else None
            width_groups.append(width_group)
        summary = summarize_forecasts(group)
        cohorts.append({
            "contract": contract, **profile_audit(group), **_mode_key(mode), **_role_labels(group),
            "reports": len({i["report"] for i in group}), **summary, "width_groups": width_groups,
        })
    shadowed_cohorts = []
    for (contract, profile, mode), rows in sorted(shadowed.items(), key=lambda pair: str(pair[0])):
        if (contract, profile, mode) in groups:
            continue
        shadowed_cohorts.append({
            "contract": contract, **profile_audit(rows), **_mode_key(mode), **_role_labels(rows),
            "reports": len({i["report"] for i in rows}),
            "companies": len({i["code"] for i in rows}),
            "updates": len(rows),
        })
    contract_independent_first = []
    for mode, c in sorted({(row_mode(i), i["contract"]) for i in items if i.get("contract") is not None}):
        rows = [i for i in items if i.get("contract") == c and row_mode(i) == mode]
        indep_summary = summarize_forecasts(mark_first([dict(i) for i in rows]))
        if indep_summary["total"] > sum(i["first"] for i in rows):
            contract_independent_first.append({"contract": c} | _mode_key(mode) | indep_summary)

    def coverage_summary(group):
        return {"summary": summarize_forecasts(group), "confidence_coverage": confidence_coverage(group)}

    partitions = scoring_cohorts(items)
    contract_summaries = [
        {"contract": c, **_mode_key(mode), **coverage_summary(group)}
        for (c, mode), group in partitions.items()
    ] if len({c for c, _ in partitions}) > 1 else []
    blind, aware = split_modes(items)
    return {
        "items": items, **coverage_summary(blind), "model_groups": cohorts,
        "shadowed_model_groups": shadowed_cohorts,
        "contract_independent_first": contract_independent_first,
        **({"holdings_context": coverage_summary(aware)} if aware else {}),
        **({"contract_summaries": contract_summaries} if contract_summaries else {}),
        "generated_at": datetime.now(SHANGHAI).isoformat(),
        "scope": "研究预测；非模拟组合收益，非真实账户表现。模型分组仅描述冻结配置，不排名、不作因果归因。",
    }


def frozen_forecasts(items: list[dict], today: date | None = None) -> list[dict]:
    """No market/model calls: ended periods are unchecked, not scored or presumed unavailable."""
    today = today or datetime.now(SHANGHAI).date()
    return [
        dict(item, result={
            "status": "unchecked" if period_ended(item["forecast"]["period"], today) else "pending",
            "reason": "只读冻结记录，未查询兑现数据",
        })
        for item in items
    ]


def write_forecast_html(review: dict, path: str) -> None:
    from jinja2 import Environment, FileSystemLoader, select_autoescape
    env = Environment(loader=FileSystemLoader(Path(__file__).resolve().parent), autoescape=select_autoescape())
    env.filters["review_pct"] = lambda v: f"{v:.1%}" if v is not None else "—"
    Path(path).write_text(env.get_template("forecast_review.html").render(review=review), encoding="utf-8")


def load_forecasts(database: str, contract: int | None = None) -> list[dict]:
    """Passed original research only, before any forecast can claim a first slot."""
    rows = list(original_report_rows(database, "r.body", """AND r.body LIKE '%"forecast"%'"""))
    out = []
    for report_id, code, name, created, intent, aware, has_question, body in rows:
        if source(intent, bool(aware), batch_question=bool(has_question)) is None:
            continue
        mode = "holdings_context" if aware else "blind"
        body = report_body.load_report_body(body)
        table = body["table"]
        base = forecasts.base_period(table)
        written = {r["id"]: r for r in table}
        for i, item in enumerate(body["checkpoints"]):
            forecast = item.get("forecast")
            if base and forecast and not forecasts.problems(forecast, table):
                out.append({
                    "report": report_id, "code": code, "name": name, "created": created, "index": i,
                    **_mode_key(mode), **scoring_identity(body), "models": model_roles(body),
                    "base": base, "forecast": forecast, "written": written[forecast["metric"]],
                })
    return mark_first(filter_contract(out, contract))


def _financial_table(tables, code):
    from a_share_research import material, sources  # provider imports only when scoring
    if code not in tables:
        tables[code] = {r["id"]: r for r in material.financial_table(sources.financials(code), {})}
    return tables[code]


def score_forecasts(items: list[dict], today: date | None = None) -> list[dict]:
    today = today or datetime.now(SHANGHAI).date()
    tables = {}
    for item in items:
        if not period_ended(item["forecast"]["period"], today):
            item["result"] = {"status": "pending"}
            continue
        row = _financial_table(tables, item["code"]).get(item["forecast"]["metric"], {})
        item["result"] = score_forecast(item["forecast"], item["base"], row, item["written"])
    return items


# ---------- V3: H1/H3 frozen hypotheses ----------

def h3_direction_of(delta) -> str:
    return "不变" if abs(delta) < H3_FLAT else "上调" if delta > 0 else "下调"


def h3_direction(prior, followup, close, day: str) -> dict:
    results = []
    for label, calc in (("先前", prior), ("跟进", followup)):
        result = valuation.at(calc, close, day)
        if result.get("reason"):
            return {"reason": f"{label}：{result['reason']}"}
        results.append(result)
    before, after = [r["annual_returns"]["中性"] for r in results]
    # Decimal subtraction preserves the inclusive 1 percentage-point boundary.
    delta = float(Decimal(str(after)) - Decimal(str(before)))
    return {
        "direction": h3_direction_of(delta), "delta": delta, "prior_return": before,
        "followup_return": after, "prior_horizon": results[0]["horizon"],
        "followup_horizon": results[1]["horizon"],
    }


def ranking_halves(batch: dict) -> tuple[list[str], list[str]] | None:
    """H1 compares the two groups materialized when the ranking was frozen."""
    groups = batch["groups"]
    top = groups.get("TOP", {}).get("codes")
    bottom = groups.get("BOTTOM", {}).get("codes")
    return (top, bottom) if top and bottom else None


def h1_dates(entry: str, months: list[int], trade_days: list[str], last: str) -> dict:
    entry = entry.replace("-", "")
    out = {}
    for m in months:
        target = months_after(entry, m)
        day = next((d for d in trade_days if d >= target), None)
        if day and day <= last:
            out[f"{m}m"] = day
    if last >= entry:
        out["latest"] = last
    return out


def h1_group_stats(values: list[float]) -> dict:
    stats = excess_stats(values)
    del stats["beat"]
    return stats


def score_h1_batch(batch: dict, trade_days: list[str], bench: dict, stocks: dict,
                   halted_on: HaltLookup | None = None) -> dict:
    entry = batch["entry"]
    groups = {name: batch["groups"][name]["codes"] for name in ("TOP", "BOTTOM")}
    identity = scoring_identity(batch["h1_meta"] or {})
    out = {
        "batch": batch["id"], **identity, "entry": entry["date"], "rows": [], "horizons": {},
        "configured_horizons": [f"{m}m" for m in batch["rule"]["horizons_months"]],
        "unfilled": {g: sum(not entry["prices"].get(c, {}).get("filled") for c in codes)
                     for g, codes in groups.items()},
    }
    baseline = entry.get("benchmarks", {}).get(BENCHMARK, {}).get("value")
    if not positive_finite(baseline):
        return out | {"reason": f"入场缺少有效 {BENCHMARK}，批次不能记分"}
    dates = h1_dates(entry["date"], batch["rule"]["horizons_months"], trade_days, max(bench)) if bench else {}
    entry_date = entry["date"].replace("-", "")
    for group, codes in groups.items():
        for code in codes:
            price = entry["prices"].get(code, {})
            if not price.get("filled"):
                continue
            returns, missing = {}, []
            stock_series = stocks.get(code, {})
            valid_open = positive_finite(price.get("open")) and positive_finite(price.get("adj"))
            for horizon, day in dates.items():
                if not valid_open:
                    result = None
                else:
                    result = excess(
                        stock_series, bench, entry_date, day,
                        stock_start=price["open"] * price["adj"], benchmark_start=baseline,
                        code=code, halted_on=halted_on,
                    )
                if result is None:
                    missing.append(horizon)
                else:
                    returns[horizon] = result | {"date": day}
            out["rows"].append({"code": code, "group": group, "returns": returns, "missing": missing})
    for horizon, day in dates.items():
        stats = {
            g: h1_group_stats([r["returns"][horizon]["excess"] for r in out["rows"]
                               if r["group"] == g and horizon in r["returns"]])
            for g in groups
        }
        # Missing filled-stock observations must not silently change the comparison universe.
        complete = all(horizon in r["returns"] for r in out["rows"])
        difference = (
            stats["BOTTOM"]["mean"] - stats["TOP"]["mean"]
            if complete and all(stats[g]["n"] for g in groups) else None
        )
        out["horizons"][horizon] = stats | {"date": day, "difference": difference, "complete": complete}
    return out


def summarize_h1(results: list[dict]) -> list[dict]:
    horizons = sorted({h for b in results for h in [*b["configured_horizons"], *b["horizons"]]})
    out = []
    for h in horizons:
        eligible = [b for b in results if b["horizons"].get(h, {}).get("difference") is not None]
        diffs = [b["horizons"][h]["difference"] for b in eligible]
        pooled = {
            g: h1_group_stats([r["returns"][h]["excess"] for b in eligible for r in b["rows"] if r["group"] == g])
            for g in ("TOP", "BOTTOM")
        }
        out.append({
            "horizon": h, "batches": len(eligible), "matured_batches": len(eligible) if h != "latest" else 0,
            "mean": statistics.fmean(diffs) if diffs else None,
            "median": statistics.median(diffs) if diffs else None,
            "bottom_below_top": sum(d < 0 for d in diffs), "pooled": pooled,
            "left_tail_difference": pooled["BOTTOM"]["left_tail"] - pooled["TOP"]["left_tail"] if diffs else None,
        })
    return out


def load_h3_samples(conn) -> list[dict]:
    """Mirror service.company_card eligibility/order (blind reports) as-of run creation without changing live services."""
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT r.id AS report,r.run_id,r.code,r.company_key,u.created_at AS created,"
        "COALESCE(u.finished_at,r.created_at) AS completed,r.body,e.announced,e.doc_key "
        "FROM scan_events e JOIN runs u ON u.id=e.run_id JOIN reports r ON r.run_id=u.id "
        "WHERE e.action='queued_review' AND r.passed=1 AND e.company_key=r.company_key "
        f"AND NOT ({research_queries.HOLDINGS_AWARE}) "
        "ORDER BY r.id,e.announced,e.id"
    ).fetchall()
    grouped = {}
    for r in rows:
        if r["report"] not in grouped:
            prior = conn.execute(
                "SELECT r.id,r.body FROM reports r JOIN runs u ON u.id=r.run_id "
                # Follow-up and prior share the blind input mode, as on the live card.
                f"WHERE r.company_key=? AND {research_queries.BLIND_FORMAL_REPORT} "
                "AND julianday(COALESCE(u.finished_at,r.created_at)) < julianday(?) "
                "ORDER BY r.created_at DESC,r.id DESC LIMIT 1", (r["company_key"], r["created"])
            ).fetchone()
            grouped[r["report"]] = {k: r[k] for k in ("report", "run_id", "code", "created", "completed", "announced")}
            body = report_body.load_report_body(r["body"])
            grouped[r["report"]].update(
                **scoring_identity(body), doc_keys=[], prior_report=prior["id"] if prior else None,
                prior_calc=report_body.load_report_body(prior["body"])["valuation_calc"] if prior else None,
                followup_calc=body["valuation_calc"],
            )
        if r["doc_key"] not in grouped[r["report"]]["doc_keys"]:
            grouped[r["report"]]["doc_keys"].append(r["doc_key"])
    return list(grouped.values())


def h3_sample_reason(sample: dict) -> str | None:
    for label, key in (("先前", "prior_calc"), ("跟进", "followup_calc")):
        calc = sample[key]
        if not isinstance(calc, dict) or not calc or calc.get("not_priced") or "error" in calc:
            return f"{label}报告缺少已定价 valuation_calc（缺失、not_priced 或 error）"
    return None


def score_h3_sample(sample: dict, trade_days: list[str], bench: dict, raw: dict, adjusted: dict,
                    halted_on: HaltLookup | None = None) -> dict:
    completed = datetime.fromisoformat(sample["completed"]).astimezone(SHANGHAI)
    row = {k: v for k, v in sample.items() if k not in ("prior_calc", "followup_calc")}
    latency = (completed.date() - date.fromisoformat(sample["announced"])).days
    row.update(
        latency_days=latency, late=latency > H3_MAX_DAYS, entry=entry_day(completed, trade_days),
        result=None, consistent=None,
    )
    if reason := h3_sample_reason(sample):
        return row | {"reason": reason}
    d = row["entry"]
    if not d or d > max(bench, default=""):
        return row | {"pending": "待入场行情"}
    if d not in raw:
        return row | {"reason": "入场日缺少未复权收盘价，不顺延"}
    row.update(h3_direction(sample["prior_calc"], sample["followup_calc"], raw[d], date.fromisoformat(d).isoformat()))
    if row.get("reason"):
        return row
    target = horizon_dates(trade_days, d, max(bench)).get("60d")
    if target:
        row["result"] = excess(adjusted, bench, d, target, code=sample["code"], halted_on=halted_on)
        if row["result"] is None:
            return row | {"reason": "60d 到期但缺少收益计算行情"}
        row["result"]["date"] = target
        if row["direction"] != "不变" and not row["late"]:
            value = row["result"]["excess"]
            row["consistent"] = value > 0 if row["direction"] == "上调" else value < 0
    return row


def overall_h3(rows: list[dict]) -> dict:
    outcomes = [row["consistent"] for row in rows if row["consistent"] is not None]
    hits = sum(outcomes)
    return {"consistent": hits, "eligible": len(outcomes), "consistency": hits / len(outcomes) if outcomes else None}


def summarize_h3(rows: list[dict]) -> list[dict]:
    out = []
    for direction_name in ("上调", "下调", "不变"):
        group = [r for r in rows if r.get("direction") == direction_name and not r.get("reason")]
        scored = [r for r in group if r["consistent"] is not None]
        out.append({
            "direction": direction_name, "n": len(group),
            "matured": sum(r["result"] is not None for r in group),
            "eligible": len(scored),
            "consistency": statistics.fmean(r["consistent"] for r in scored) if scored else None,
            "median_latency": statistics.median(r["latency_days"] for r in group) if group else None,
            "pending": sum(r["result"] is None for r in group), "late": sum(r["late"] for r in group),
        })
    return out


def score_hypotheses(database: str, pro, today: date, contract: int | None = None) -> dict:
    with closing(sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id,rule,entry,groups,h1_meta FROM batches "
            "WHERE status IN (?, ?) AND entry IS NOT NULL", batches.ENTERED
        )
        selected = [
            b | scoring_identity(b["h1_meta"] or {}) for b in map(batches.load, rows)
            if b["entry"] and ranking_halves(b)
        ]
        selected = filter_contract(selected, contract)
        samples = filter_contract(load_h3_samples(conn), contract)
    starts = [b["entry"]["date"] for b in selected] + [s["completed"][:10].replace("-", "") for s in samples]
    end = compact_date(today)
    trade_days, bench, adjusted, raw = [], {}, {}, {}
    if starts:
        start = min(starts)
        trade_days = market.trade_days(pro, start, end)
        bench = _benchmark_closes(pro, start, end)
        if not bench:
            raise market.ScreenError("H00906.CSI 无可用行情，不能确定到期日")
        sample_codes = {s["code"] for s in samples if not h3_sample_reason(s)}
        codes = {
            c for b in selected for group in ranking_halves(b) for c in group
            if b["entry"]["prices"].get(c, {}).get("filled")
        } | sample_codes
        bench_end = max(bench)
        for code in sorted(codes):
            adj_series, raw_series = {}, {}
            for day, price, adj in _closing_prices(pro, stock_codes.infer_ts_code(code), start, bench_end):
                raw_series[day], adj_series[day] = price, adj
            adjusted[code] = adj_series
            if code in sample_codes:
                raw[code] = raw_series
    halted_on = halt_lookup(pro)
    h1 = [score_h1_batch(b, trade_days, bench, adjusted, halted_on) for b in selected]
    h3 = [
        score_h3_sample(s, trade_days, bench, raw.get(s["code"], {}), adjusted.get(s["code"], {}), halted_on)
        for s in samples
    ]
    return {
        "benchmark": BENCHMARK, "benchmark_last": max(bench, default=None), "note": H3_NOTE,
        "contracts": {"h1": contract_counts(h1), "h3": contract_counts(h3)},
        "profile_groups": {
            kind: [identity | {"summary": summarize_fn(group)} for identity, group in profile_groups(rows)]
            for kind, rows, summarize_fn in (("h1", h1, summarize_h1), ("h3", h3, summarize_h3))
        },
        "rows": {"h1": h1, "h3": h3},
        "summary": {
            "h1": summarize_h1(h1), "h3": summarize_h3(h3),
            "h3_overall": overall_h3(h3), "h3_total": len(h3),
            "h3_excluded": sum(bool(r.get("reason")) for r in h3),
            "h3_pending_direction": sum("direction" not in r and not r.get("reason") for r in h3),
        },
    }


def run_hypotheses(database: str, output: str | None, contract: int | None = None) -> None:
    result = score_hypotheses(database, market.client(), datetime.now(SHANGHAI).date(), contract)
    log.info("V3 假设检验：基准 %s 最新 %s；%s", result["benchmark"], result["benchmark_last"], H3_NOTE)
    for kind in ("h1", "h3"):
        log.info("%s %s", kind.upper(), contract_line(result["rows"][kind]))
        for group in result["profile_groups"][kind]:
            log.info(
                "%s 配置档 %s 契约 %s %s", kind.upper(), _profile_label(group), group["contract"],
                json.dumps(group["summary"], ensure_ascii=False),
            )
    for b in result["rows"]["h1"]:
        log.info("H1 批次 #%s 未成交 %s%s", b["batch"], b["unfilled"], " 排除：" + b["reason"] if b.get("reason") else "")
        for h, stats in b["horizons"].items():
            for group in ("TOP", "BOTTOM"):
                g = stats[group]
                log.info(
                    "H1 #%s %s%s %s n=%s 均值 %s 中位 %s 左尾 %s", b["batch"], h,
                    "（中途参考）" if h == "latest" else "", group, g["n"],
                    _pct(g["mean"]), _pct(g["median"]), _pct(g["left_tail"]),
                )
            log.info(
                "H1 #%s %s BOTTOM−TOP %s%s", b["batch"], h, _pct(stats["difference"]),
                "" if stats["complete"] else "（行情缺失，排除批次比较）",
            )
    for g in result["summary"]["h1"]:
        log.info(
            "H1 汇总 %s%s 可比批次 %s 到期 %s 差均值 %s 差中位 %s BOTTOM<TOP %s 左尾差 %s",
            g["horizon"], "（中途参考）" if g["horizon"] == "latest" else "", g["batches"],
            g["matured_batches"], _pct(g["mean"]), _pct(g["median"]), g["bottom_below_top"],
            _pct(g["left_tail_difference"]),
        )
    for r in result["rows"]["h3"]:
        log.info(
            "H3 #%s %s %s 延迟 %s 天%s %s", r["report"], r["code"], r.get("direction", "—"),
            r["latency_days"], "（超时）" if r["late"] else "", r.get("reason") or r.get("pending") or r["result"] or "待到期",
        )
    overall = result["summary"]["h3_overall"]
    log.info("H3 总体 %s/%s 一致率 %s", overall["consistent"], overall["eligible"], _pct(overall["consistency"]))
    for g in result["summary"]["h3"]:
        log.info(
            "H3 汇总 %s n=%s 到期 %s 有效 %s 一致率 %s 延迟中位 %s 天 待到期 %s 超时 %s",
            g["direction"], g["n"], g["matured"], g["eligible"], _pct(g["consistency"]),
            g["median_latency"], g["pending"], g["late"],
        )
    log.info(
        "H3 样本 %s 排除 %s 待方向 %s", result["summary"]["h3_total"], result["summary"]["h3_excluded"],
        result["summary"]["h3_pending_direction"],
    )
    if output:
        Path(output).write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ---------- V4: stance scoring and wait cost ----------

def trigger_met(trigger: dict, actual) -> bool | None:
    """Whether a disclosed table value (stored as text) satisfies an evidence trigger; None if absent."""
    threshold = stances._number(trigger["value"])
    actual = valuation.finite_number(actual)
    if actual is None or threshold is None:
        return None
    return actual >= threshold if trigger["op"] == ">=" else actual <= threshold


def price_wait(lows: dict[str, float], price: float, entry: str, until: str, last: str) -> dict:
    """First unadjusted low touching the report-day price by expiry, pending until the window closes.
    An ex-dividend inside the window lowers subsequent lows and slightly favours a hit."""
    end = min(until.replace("-", ""), last)
    hit = next((d for d in sorted(lows) if entry <= d <= end and lows[d] <= price), None)
    if hit:
        return {"status": "hit", "date": hit}
    return {"status": "missed" if last >= until.replace("-", "") else "pending"}


def evidence_wait(trigger: dict, row: dict, today: date) -> dict:
    """等证据 outcome from the disclosed financial table row (values are stored as text)."""
    if not period_ended(trigger["period"], today):
        return {"status": "pending"}
    actual = (row.get("values") or {}).get(trigger["period"])
    met = trigger_met(trigger, actual)
    if met is None:
        return {"status": "pending", "reason": "目标期尚未披露或数值缺失"}
    return {"status": "met" if met else "not_met", "actual": actual}


def checkpoint_outcome(row: dict, table: dict, today: date) -> dict:
    """Score frozen new checkpoints and legacy waits against the same observed financial row."""
    calc = row.get("stance_calc") or {}
    trigger = calc.get("add_trigger") if row["stance"] == "现在分批" else calc.get("trigger", row.get("trigger"))
    if not trigger:
        return {}
    return evidence_wait(trigger, table.get(trigger["metric"], {}), today)


def summarize_stances(rows: list[dict]) -> dict:
    """Counts of wait outcomes plus each wait's V0 excess at the latest date (the cost or saving of waiting)."""
    out = {}
    for row in rows:
        action, outcome = row["stance"], row.get("stance_outcome") or {}
        key = f"{action}·{outcome['status']}" if outcome else action
        # Boundary stances (close within stance.BOUNDARY of the hurdle) are scored apart, never pooled.
        group = out.setdefault(key + ("·边界" if row.get("boundary") else ""), {"n": 0, "excess": []})
        group["n"] += 1
        if latest := row["returns"].get("latest"):
            group["excess"].append(latest["excess"])
    return {
        key: {
            "n": g["n"], "scored": len(g["excess"]),
            "mean_excess": statistics.fmean(g["excess"]) if g["excess"] else None,
        }
        for key, g in sorted(out.items())
    }


def score_stances(pro, rows: list[dict], today: date) -> list[dict]:
    """Attach V4 wait outcomes to V0-scored rows; prices from TuShare daily lows, evidence from financials."""
    tables = {}
    misses = []
    for cohort in scoring_cohorts(rows).values():
        last = max((result["date"] for r in cohort for result in r["returns"].values()), default=None)
        for row in cohort:
            calc = row["stance_calc"]
            if row["stance"] == "等价格" and calc and calc.get("price") is not None and row["entry"]:
                if last is None or row["entry"] > last:
                    row["stance_outcome"] = {"status": "pending"}
                    continue
                bars = market.retrying_query(
                    pro, "daily", ts_code=row["code"], start_date=row["entry"], end_date=last, fields="trade_date,low"
                )
                values = _date_series(bars, "low", f"{row['code']} daily")
                if values.empty or not all(positive_finite(low) for low in values):
                    raise market.ScreenError(f"{row['code']} 缺少有效最低价，不能判定是否触价")
                lows = {day: float(low) for day, low in values.items()}
                row["stance_outcome"] = price_wait(lows, calc["price"], row["entry"], calc["valid_until"], last)
                if row["stance_outcome"]["status"] == "missed":
                    misses.append((row["code"], row["entry"], calc["valid_until"].replace("-", ""), lows))
            elif (row["stance"] == "等证据" and row.get("trigger")) or (row["stance"] == "现在分批" and calc and calc.get("add_trigger")):
                trigger = calc["add_trigger"] if row["stance"] == "现在分批" else row["trigger"]
                if not period_ended(trigger["period"], today):
                    row["stance_outcome"] = checkpoint_outcome(row, {}, today)
                    continue
                row["stance_outcome"] = checkpoint_outcome(row, _financial_table(tables, row["code"]), today)
    if misses:
        # An observed touch is evidence; a negative verdict requires the entire trading window.
        days = market.trade_days(pro, min(r[1] for r in misses), max(r[2] for r in misses))
        gaps = {(code, d) for code, entry, end, lows in misses for d in days if entry <= d <= end and d not in lows}
        halted = full_day_suspensions(pro, sorted(gaps))
        if not days or any(d not in halted.get(code[:6], ()) for code, d in gaps):
            raise market.ScreenError("等待触价窗口缺少有效最低价，不能判定未触价")
    return rows


# ---------- V5: continuation agenda status ----------

def agenda_group(items: list[dict]) -> str:
    """Report-level bucket for V5; an unknown is never read as nothing having happened."""
    statuses = {item["status"] for item in items}
    if statuses & AGENDA_ADVERSE:
        return AGENDA_GROUPS[0]
    return AGENDA_GROUPS[1] if items and not statuses & AGENDA_UNDECIDED else AGENDA_GROUPS[2]


def agenda_sample(reports: list[dict]) -> dict:
    """Filter before deduplicating, so an unrecorded or same-period rerun never takes a scored slot."""
    picked, unrecorded, reruns, seen = [], [], [], set()
    for report in sorted(reports, key=lambda r: (r["completed"], r["id"])):
        if report["prior_status"] is None:
            unrecorded.append(report)
        elif report["period"] <= report["prior_period"]:
            reruns.append(report)
        # Holdings-aware continuations keep their own slot; batch and active blind reports still share one.
        elif (key := (report.get("source") == "holdings_context", report["code"], report["period"])) not in seen:
            seen.add(key)
            picked.append(report | {"group": agenda_group(report["prior_status"])})
    return {"picked": picked, "unrecorded": unrecorded, "reruns": reruns}


def _share(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def agenda_tally(reports: list[dict]) -> dict:
    """Item counts by section and status, plus each report's share it could not judge."""
    counts = {section: dict.fromkeys(statuses, 0) for section, statuses in agenda.STATUSES.items()}
    per_report = []
    for report in reports:
        items = report["prior_status"]
        for item in items:
            match = agenda._REF.fullmatch(item["ref"])
            assert match is not None
            counts[match[1]][item["status"]] += 1
        per_report.append({
            "id": report["id"], "code": report["code"], "items": len(items),
            "unknown": _share(sum(i["status"] == "无法判断" for i in items), len(items)),
        })
    risks, checkpoints = counts["risks"], counts["checkpoints"]
    return {
        "counts": counts, "per_report": per_report,
        "occurred": _share(risks["已发生"], sum(n for s, n in risks.items() if s not in AGENDA_UNDECIDED)),
        "triggered": _share(checkpoints["已触发"], checkpoints["已触发"] + checkpoints["未触发"]),
    }


def load_agenda(database: str, contract: int | None = None) -> list[dict]:
    """Passed, non-replay, non-feedback continuations with their prior period and status, if recorded."""
    rows = list(original_report_rows(database, "r.coverage, r.body", "AND json_type(r.body, '$.prior') = 'object'"))
    reports = []
    for report_id, code, name, created, intent, aware, has_question, coverage, body in rows:
        body = report_body.load_report_body(body)
        if src := source(intent, bool(aware), batch_question=bool(has_question)):
            reports.append({
                "id": report_id, "code": code, "name": name, "source": src, "period": coverage,
                "completed": datetime.fromisoformat(created), "prior_period": body["prior"]["period"],
                **scoring_identity(body), "prior_status": body["stored"].get("prior_status"),
            })
    return filter_contract(reports, contract)


def score_agenda(reports: list[dict], pro=None, today: date | None = None) -> dict:
    """V5 summary; market data is only requested once a scored sample exists."""
    split = agenda_sample(reports)
    rows = split["picked"]
    if rows:
        rows = score(pro or market.client(), rows, today or datetime.now(SHANGHAI).date())

    def block(mode_rows, unrecorded, reruns) -> dict:
        counts = {name: {"reports": 0, "scored": 0, "pending_entry": 0, "no_market_data": 0} for name in AGENDA_GROUPS}
        for row in mode_rows:
            group = counts[row["group"]]
            group["reports"] += 1
            key = "scored" if row["returns"] else "no_market_data" if row["entry"] else "pending_entry"
            group[key] += 1
        return {"unrecorded": len(unrecorded), "reruns": len(reruns), "tally": agenda_tally(mode_rows), "groups": counts}

    (blind, aware), unrecorded, reruns = (
        split_modes(rows), split_modes(split["unrecorded"]), split_modes(split["reruns"])
    )
    holdings = (
        {"holdings_context": block(aware, unrecorded[1], reruns[1])}
        if aware or unrecorded[1] or reruns[1] else {}
    )
    return {
        "rows": rows, "contracts": contract_counts(rows), **block(blind, unrecorded[0], reruns[0]), **holdings,
        "profile_groups": [identity | {"tally": agenda_tally(group)} for identity, group in profile_groups(rows)],
        "returns": summarize(rows, "group"),
    }


def agenda_lines(result: dict) -> list[str]:
    tally = result["tally"]
    share = lambda v: f"{v:.0%}" if v is not None else "—"
    lines = [
        f"V5 议程状态：入样 {len(split_modes(result['rows'])[0])} 份，历史未记录 {result['unrecorded']} 份，"
        f"同期重跑 {result['reruns']} 份（不入比率）"
    ]
    lines.append(contract_line(result["rows"]))
    if aware := result.get("holdings_context"):
        lines.append(
            f"知仓研究单列（不入下方总计）：入样 {len(split_modes(result['rows'])[1])} 份，"
            f"历史未记录 {aware['unrecorded']} 份，同期重跑 {aware['reruns']} 份，"
            f"旧风险已发生 {share(aware['tally']['occurred'])}，检查点已触发 {share(aware['tally']['triggered'])}"
        )
    for group in result["profile_groups"]:
        lines.append(
            f"配置档 {_profile_label(group)} 契约 {group['contract']}{_mode_suffix(group)}："
            f"旧风险已发生 {share(group['tally']['occurred'])}，"
            f"检查点已触发 {share(group['tally']['triggered'])}"
        )
    for section, label in (("risks", "旧风险"), ("checkpoints", "旧检查点")):
        lines.append(f"{label}：" + "，".join(f"{status} {n}" for status, n in tally["counts"][section].items()))
    lines.append(f"可判定条目中的已发生占比 {share(tally['occurred'])}；检查点已触发占比 {share(tally['triggered'])}")
    lines += [f"#{r['id']} {r['code']} 共 {r['items']} 项，无法判断 {share(r['unknown'])}" for r in tally["per_report"]]
    for name, group in result["groups"].items():
        lines.append(
            f"{name}：{group['reports']} 份，可记分 {group['scored']}，待入场 {group['pending_entry']}，"
            f"缺行情 {group['no_market_data']}"
        )
    for s in result["returns"]:
        lines.append(
            f"{s['source']}{_mode_suffix(s)}·{s['group']} {s['horizon']}：n={s['n']} 平均超额 {_pct(s['mean'])} "
            f"中位 {_pct(s['median'])} 跑赢 {s['beat']:.0%} 左尾 {s['left_tail']:.0%}"
        )
    return lines


# ---------- A3: valuation zone diagnostics ----------

def zone_of(close: float | None, zones: dict) -> str | None:
    """Classify an unadjusted close; thresholds have been validated at loading."""
    return None if close is None else valuation.price_zone(close, zones["support_below"], zones["stretched_above"])


def first_days(labels: dict[str, str | None]) -> list[str]:
    """First day of each run of the same known label, independent of report identity.

    Unknown days (suspension, missing close or PE) neither start nor break a run: a stock that resumes
    in the zone it left is the same observation, not a new one.
    """
    out, previous = [], None
    for day, label in sorted(labels.items()):
        if label is not None and label != previous:
            out.append(day)
            previous = label
    return out


def pe_percentile_labels(pe: dict[str, float | None], trade_days: list[str], *,
                         window: int = PE_WINDOW, minimum: int = PE_MINIMUM) -> dict[str, str | None]:
    """Trailing exchange sessions, excluding today; ties use strict-less rank.

    Missing/nonpositive observations consume a session but not a valid sample.
    Parameters allow checking the same ranking arithmetic on short real captures.
    """
    if not 1 <= minimum <= window:
        raise ValueError("PE 样本下限必须在 1 与窗口长度之间")
    values = [pe.get(day) for day in trade_days]
    out = {}
    for i, (day, value) in enumerate(zip(trade_days, values)):
        history = [v for v in values[max(0, i - window):i] if v is not None and math.isfinite(v) and v > 0]
        label = None
        if value is not None and math.isfinite(value) and value > 0 and len(history) >= minimum:
            percentile = sum(v < value for v in history) / len(history)
            label = "分位低位" if percentile < 0.3 else "分位高位" if percentile > 0.7 else "分位中位"
        out[day] = label
    return out


def zone_observations(reports: list[dict], trade_days: list[str], closes: dict[str, float],
                      pe_labels: dict[str, str | None]) -> list[dict]:
    """One company's report windows (in one input mode) and independent segment starts for both rules."""
    schedule = {}
    for report in sorted(reports, key=lambda r: (r["completed"], r["id"])):
        if entry := entry_day(report["completed"], trade_days):
            schedule[entry] = report
    active, by_day, valuations, percentiles, shadows = None, {}, {}, {}, {}
    next_day = dict(zip(trade_days, trade_days[1:]))
    for day in trade_days:
        active = schedule.get(day, active)
        if active is None:
            continue
        by_day[day] = active
        valuations[day] = zone_of(closes.get(day), active["valuation_calc"]["zones"])
        v2 = active["valuation_calc"].get("v2")
        shadows[day] = zone_of(closes.get(day), v2) if v2 is not None else None
        # Both rules must be observable in the same report/price window.
        percentiles[day] = pe_labels.get(day) if day in closes else None
    rows = []
    for labels, kind in ((valuations, "v1"), (percentiles, "pe"), (shadows, "v2")):
        for day in first_days(labels):
            report = by_day[day]
            row = {
                "report": report["id"], "code": report["code"], "name": report["name"],
                "source": report["source"], "period": report.get("period"), "contract": report.get("contract"),
                "profile_sha256": report.get("profile_sha256") or "未记录",
                **({"models": report["models"]} if "models" in report else {}),
                "rule": {"pe": PE_RULE, "v2": valuation.RULE_V2}.get(kind, report["valuation_calc"]["rule"]),
                "zone": labels[day], "observation": day, "entry": next_day.get(day),
                "valuation_zone": valuations[day], "pe_zone": percentiles[day],
            }
            if kind == "v2":
                row["v2_zone"] = shadows[day]
            rows.append(row)
    return sorted(rows, key=lambda r: (r["observation"], r["rule"]))


def score_zone_observations(rows: list[dict], trade_days: list[str], adjusted: dict[str, float],
                            benchmark: dict[str, float], halted_on: HaltLookup | None = None) -> list[dict]:
    """Score one company's observations without moving a missing entry close."""
    scored = []
    last = max(benchmark, default="")
    for row in rows:
        returns = {}
        if row["entry"]:
            for horizon, end in horizon_dates(trade_days, row["entry"], last).items():
                if result := excess(adjusted, benchmark, row["entry"], end, code=row["code"], halted_on=halted_on):
                    returns[horizon] = result | {"date": end}
        scored.append(row | {"returns": returns})
    return scored


def summarize_zones(rows: list[dict]) -> list[dict]:
    """Per rule/zone/horizon, show empty/pending groups rather than implying zero returns."""
    groups = {}
    for row in rows:
        groups.setdefault(
            (*_profile_key(row), row["rule"], row["zone"]), []
        ).append(row)
    out = []
    partitioned = len({(r.get("contract"), row_mode(r)) for r in rows}) > 1
    for (contract, _, mode, rule, zone), group in sorted(groups.items(), key=lambda item: str(item[0])):
        identity = {"contract": contract, "input_mode": mode} if partitioned or mode != "blind" else {}
        for horizon in ZONE_HORIZONS:
            done = [r for r in group if horizon in r["returns"]]
            values = [r["returns"][horizon]["excess"] for r in done]
            out.append({
                **identity, **profile_audit(group), "rule": rule, "zone": zone,
                "horizon": horizon, **excess_stats(values),
                "companies": len({r["code"] for r in done}), "observations": len(group),
                "pending": len(group) - len(done),
                "periods": sorted({r["period"] for r in done if r.get("period")}),
            })
    return out


def zone_diagnostics(rows: list[dict]) -> dict:
    """Blind observations, with holdings-aware ones counted apart; the maturity gate never pools modes.

    Contracts pool: the zone rules under test do not change with the research contract, and per-contract
    gates never reach maturity when contracts advance every few days.
    """
    blind, aware = split_modes(rows)
    return _zone_diagnostics(blind) | ({"holdings_context": _zone_diagnostics(aware)} if aware else {})


def _zone_diagnostics(rows: list[dict]) -> dict:
    """Count opposing directions once per company/day, plus correlated observations.

    v1-versus-PE metrics ignore v2 shadow rows; v2 only adds its own maturity and v1-difference counts.
    """
    shadow = [r for r in rows if r["rule"] == valuation.RULE_V2]
    days = {}
    for row in (r for r in rows if r["rule"] != valuation.RULE_V2):
        days.setdefault((row["code"], row["observation"]), []).append(row)
    paired = [group[0] for group in days.values() if group[0]["valuation_zone"] and group[0]["pe_zone"]]
    opposites = {("测算支持区", "分位高位"), ("测算透支区", "分位低位")}
    both = sum(len(group) == 2 for group in days.values())
    overlaps = []
    for rule in sorted({r["rule"] for r in rows}):
        for horizon in ZONE_HORIZONS:
            done = sorted(
                (r for r in rows if r["rule"] == rule and horizon in r["returns"]),
                key=lambda r: (r["entry"], r["code"]),
            )
            ends, count, pairs = {}, 0, 0
            for row in done:
                previous = ends.setdefault(row["code"], [])
                while previous and previous[0] <= row["entry"]:
                    heappop(previous)
                count += bool(previous)
                pairs += len(previous)
                heappush(previous, row["returns"][horizon]["date"])
            overlaps.append({"rule": rule, "horizon": horizon, "n": len(done), "overlapping": count, "pairs": pairs})
    matured = [r for r in rows if r["rule"] not in (PE_RULE, valuation.RULE_V2) and "120d" in r["returns"]]
    return {
        "observation_days": len(days), "comparable_days": len(paired),
        "disagreements": sum((r["valuation_zone"], r["pe_zone"]) in opposites for r in paired),
        "both_first_days": both, "both_first_share": both / len(days) if days else None,
        "companies": len({r["code"] for r in rows}),
        "periods": sorted({r["period"] for r in rows if r.get("period")}),
        "unknown_period_observations": sum(r.get("period") is None for r in rows),
        "matured_120d": len(matured), "matured_120d_companies": len({r["code"] for r in matured}),
        "evidence": "证据不足" if len(matured) < 60 else "达到首次诊断观察门槛，仍不自动作有效性结论",
        "return_overlap": overlaps,
        "v2_observations": len(shadow), "v2_differs_from_v1": sum(r["zone"] != r["valuation_zone"] for r in shadow),
        "v2_matured_120d": sum("120d" in r["returns"] for r in shadow),
    }


def load_zone_reports(database: str, contract: int | None = None) -> list[dict]:
    """V0 eligibility, but retain every usable valuation report (no monthly dedup)."""
    rows = list(original_report_rows(database, "r.body"))
    reports = []
    for report_id, code, name, created, intent, aware, has_question, body in rows:
        src = source(intent, bool(aware), batch_question=bool(has_question))
        if src is None:
            continue
        body = report_body.load_report_body(body)
        calc = body["valuation_calc"]
        if calc is None or calc.get("not_priced") or "error" in calc:
            continue
        zones = calc.get("zones")
        if zones is None or zones["inverted"]:
            continue
        v2 = calc.get("v2")
        bounds = [zones["support_below"], zones["stretched_above"]]
        if v2 is not None:
            bounds += [v2.get(key) for key in ("support_below", "stretched_above")]
        if (
            not calc.get("rule")
            or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in bounds)
            or bounds[0] > bounds[1] or (len(bounds) == 4 and bounds[2] > bounds[3])
        ):
            raise ValueError(f"报告 #{report_id} valuation_calc 的规则或区间阈值无效")
        reports.append({
            "id": report_id, "code": code, "name": name, "source": src,
            "completed": datetime.fromisoformat(created), "valuation_calc": calc,
            **scoring_identity(body),
            "period": forecasts.base_period(body["table"]),
        })
    return sorted(filter_contract(reports, contract), key=lambda r: (r["completed"], r["id"]))


def _report_windows(reports: list[dict]) -> dict[tuple[str, str], list[dict]]:
    # Holdings-aware research forms its own report windows, never superseding a blind window; a newer
    # contract's report supersedes an older one like the live card does.
    windows: dict[tuple[str, str], list[dict]] = {}
    for report in reports:
        windows.setdefault((report["code"], row_mode(report)), []).append(report)
    return windows


def load_zone_market(pro, reports: list[dict], today: date) -> tuple[list[str], dict, dict]:
    """All provider reads live here; year chunks stay below TuShare row limits."""
    if not reports:
        return [], {}, {}
    start = min(r["completed"] for r in reports).date()
    end = compact_date(today)
    # Six calendar years comfortably cover the requested 1250 prior SSE sessions.
    calendar = market.trade_days(pro, compact_date(start - timedelta(days=6 * 366)), end)

    def years(since):
        for year in range(int(since[:4]), today.year + 1):
            yield max(since, f"{year}0101"), min(end, f"{year}1231")

    def series(api, code, since, field):
        frames = [
            frame
            for lo, hi in years(since)
            if not (frame := market.retrying_query(
                pro, api, ts_code=code, start_date=lo, end_date=hi, fields=f"trade_date,{field}"
            )).empty
        ]
        if not frames:
            return {}
        combined = pd.concat(frames, ignore_index=True)
        values = _date_series(combined, field, f"{api} {code}")
        out = {}
        for day, value in values.items():
            if not positive_finite(value):
                if field == "pe_ttm":
                    out[day] = None
                    continue
                raise market.ScreenError(f"{api} {code} {day} {field} 无效")
            out[day] = float(value)
        return out

    benchmark = series("index_daily", BENCHMARK, compact_date(start), "close")
    by_code = {}
    for code in sorted({r["code"] for r in reports}):
        since = compact_date(min(r["completed"] for r in reports if r["code"] == code).date())
        prior = [d for d in calendar if d < since]
        pe_start = prior[-PE_WINDOW] if len(prior) >= PE_WINDOW else calendar[0] if calendar else since
        closes, adjusted = {}, {}
        for lo, hi in years(since):
            for day, raw, adj in _closing_prices(pro, code, lo, hi):
                if day in closes:
                    raise market.ScreenError(f"{code} daily 存在重复交易日")
                closes[day], adjusted[day] = raw, adj
        by_code[code] = {"close": closes, "adjusted": adjusted, "pe": series("daily_basic", code, pe_start, "pe_ttm")}
    return calendar, by_code, benchmark


def diagnose_zones(reports: list[dict], trade_days: list[str], market_data: dict, benchmark: dict, *,
                   halted_on: HaltLookup | None = None) -> dict:
    """Offline by default: without confirmation a missing target close is not scored."""
    rows = []
    for (code, _), group in sorted(_report_windows(reports).items(), key=lambda item: str(item[0])):
        data = market_data[code]
        labels = pe_percentile_labels(data["pe"], trade_days)
        company_rows = zone_observations(group, trade_days, data["close"], labels)
        rows.extend(score_zone_observations(company_rows, trade_days, data["adjusted"], benchmark, halted_on))
    blind, aware = split_modes(reports)
    return {
        "benchmark": BENCHMARK, "benchmark_last": max(benchmark, default=None),
        "reports": len(blind), **({"holdings_context_reports": len(aware)} if aware else {}),
        "contracts": contract_counts(reports), "method": ZONE_METHOD, "rows": rows,
        "summary": summarize_zones(rows), "diagnostics": zone_diagnostics(rows),
    }


def compute_zones(reports: list[dict], today: date) -> dict:
    pro = market.client() if reports else None
    calendar, market_data, benchmark = load_zone_market(pro, reports, today)
    return diagnose_zones(reports, calendar, market_data, benchmark, halted_on=halt_lookup(pro))


def run_zones(database: str, output: str | None, contract: int | None = None) -> None:
    # Filter at load: another contract's report would otherwise replace the active one and cost market reads.
    reports = load_zone_reports(database, contract)
    result = compute_zones(reports, datetime.now(SHANGHAI).date())
    log.info(
        "A3 区间条件收益诊断：%s 份有效报告%s，基准 %s，截至 %s", result["reports"],
        f"（知仓 {result['holdings_context_reports']} 份单列）" if "holdings_context_reports" in result else "",
        BENCHMARK, result["benchmark_last"],
    )
    log.info("%s", contract_line(reports))
    for description in ZONE_METHOD.values():
        log.info("%s", description)
    for row in result["rows"]:
        log.info(
            "#%s %s %s %s %s %s 观测 %s 起点 %s 收益 %s", row["report"], row["source"], row["code"],
            row["name"], row["rule"], row["zone"], row["observation"], row["entry"] or "待下一交易日",
            json.dumps(row["returns"], ensure_ascii=False),
        )
    for group in result["summary"]:
        log.info("汇总 %s", json.dumps(group, ensure_ascii=False))
    log.info("诊断 %s", json.dumps(result["diagnostics"], ensure_ascii=False))
    if output:
        with open(output, "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=1)


# ---------- CLI ----------

def cli_parser():
    parser = argparse.ArgumentParser(description="研究判断离线记分（只读，不写库，不调用模型）")
    parser.add_argument("--database", required=True, help="生产或隔离库 app.db，只读打开")
    parser.add_argument("--json", help="另存逐份结果与汇总的 JSON 路径")
    parser.add_argument("--html", help="V1：另存可直接打开的只读复盘快照 HTML")
    parser.add_argument("--frozen", action="store_true", help="仅与 --forecasts 同用：只看冻结预测，不访问行情/财务接口")
    parser.add_argument("--contract", type=int, help="只看指定判断契约；0 表示未记录")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--forecasts", action="store_true", help="V1：为检查点预测记分，而不是计算事后超额")
    modes.add_argument("--hypotheses", action="store_true", help="V3：H1 避坑与 H3 读得快假设记分")
    modes.add_argument("--stances", action="store_true", help="V4：研究立场、加仓检查点与历史等证据兑现与等待代价")
    modes.add_argument("--agenda", action="store_true", help="V5：接续报告对旧风险与检查点的逐项状态及各状态组后续表现")
    modes.add_argument("--zones", action="store_true", help="A3：估值区间条件收益诊断（v1/v2 对照 5 年 PE 分位）")
    modes.add_argument("--capital-review", action="store_true", help="只读核对收盘复查回应、换案依据和未完成任务，不取行情")
    modes.add_argument("--opportunities", action="store_true", help="收盘未建议开仓的近价候选：冻结阻碍与后续超额")
    return parser, modes


def scoring_args(parser):
    args = parser.parse_args()
    if (args.opportunities or args.capital_review) and args.contract is not None:
        parser.error("资金建议使用冻结记录，不按研究契约筛选")
    if (args.html or args.frozen) and not args.forecasts:
        parser.error("--html / --frozen 仅适用于 --forecasts")
    if args.json and Path(args.json).resolve() == Path(args.database).expanduser().resolve():
        parser.error("JSON 输出不能覆盖输入数据库")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    return args


def _write_scores(path, result):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=1, default=str)


def run(args) -> None:
    if args.capital_review:
        result = capital_review(args.database)
        log.info("收盘验收：可核对 %d 份，缺历史材料 %d 份，失败或在途 %d 项。%s",
                 len(result["rows"]), len(result["missing_decisions"]), len(result["unfinished_tasks"]),
                 "逐份核对回应和换案理由，不代表投资效果。" if result["rows"] else "尚无新版样本，待验证。")
        for task in result["unfinished_tasks"]:
            log.info("%s 资金任务 #%s：%s", task["close_day"], task["id"], task["status"])
        for row in result["rows"]:
            comparable = row["previous"] and row["previous"]["same_ledger"]
            switch = ("是" if row["switch"] else "否") if comparable else "不可比"
            log.info("%s %s：%s，复查 %d 项，同账本换案 %s，%s", row["close_day"], row["path"], row["decision"],
                     len(row["reviews"]), switch, "；".join(row["issues"]) or "待人工复核")
        if args.json:
            fs_atomic.write_bytes_atomic(Path(args.json), json.dumps(result, ensure_ascii=False, indent=1).encode())
        return
    if args.hypotheses:
        run_hypotheses(args.database, args.json, args.contract)
        return
    if args.zones:
        run_zones(args.database, args.json, args.contract)
        return
    if args.forecasts:
        items = load_forecasts(args.database, args.contract)
        scored = frozen_forecasts(items) if args.frozen else score_forecasts(items)
        review = forecast_review(scored)
        blocks = review.get("contract_summaries") or [review]
        if "contract_summaries" not in review and "holdings_context" in review:
            blocks = [review, {"input_mode": "holdings_context", **review["holdings_context"]}]
        lines = ["V1 预测记分", review["scope"], contract_line([s for s in scored if s["first"]])]
        for block in blocks:
            summary_block = block["summary"]
            contract = block.get("contract")
            label = f"契约 {contract if contract is not None else '未记录'} · " if "contract" in block else ""
            label += "知仓研究" if row_mode(block) == "holdings_context" else "盲研究"
            lines.append(
                f"{label}：首份 {summary_block['total']} 条（{summary_block['companies']} 家公司、"
                f"{summary_block['periods']} 个目标期，更新 {summary_block['updates']} 条），已兑现 "
                f"{summary_block['scored']}，待披露 {summary_block['pending']}，缺失/不可比 "
                f"{summary_block['unavailable']}，未查询兑现 {summary_block['unchecked']}，"
                f"基期数据已更正 {summary_block['restated']}"
            )
            cov_parts = [f"{c['confidence']}% {c['total']} 条" for c in block["confidence_coverage"]]
            missing_levels = [f"{c['confidence']}%" for c in block["confidence_coverage"] if c["total"] == 0]
            if summary_block["total"]:
                lines.append(
                    "主观把握入样分布（首份）：" + " · ".join(cov_parts)
                    + (f"（缺 {'/'.join(missing_levels)} 样本，校准度暂不完整）" if missing_levels else "")
                )
            for level, g in summary_block["by_confidence"].items():
                lines.append(f"把握 {level}%：n={g['n']} 命中 {g['hit']:.0%}")
            if summary_block["beat_baseline"] is not None:
                lines.append(f"区间中点胜过朴素预测：{summary_block['beat_baseline']:.0%}（n={summary_block['compared']}）")
                if summary_block["distorted_compared"]:
                    lines.append(
                        f"  剔除 {summary_block['distorted_compared']} 条外推失真基线后胜过朴素预测："
                        f"{_pct(summary_block['clean_beat_baseline'])}（n={summary_block['clean_compared']}）"
                    )
        for s in review["items"]:
            r = s["result"]
            lines.append(
                f"#{s['report']}[{s['index']}]{'' if s['first'] else '（更新）'} {s['code']} {s['name']} "
                f"{describe_forecast(s['forecast'], [])} → "
                + (
                    f"实际 {r['actual']:g} {'命中' if r['hit'] else '未中'}，朴素 {r['baseline'] if r['baseline'] is not None else '缺失'}"
                    f"{'，胜过朴素' if r['beat_baseline'] else '，未胜过朴素（含持平）' if r['beat_baseline'] is False else ''}"
                    if r["status"] == "scored" else r.get("reason", "待披露")
                )
            )
            d = s["diagnostics"]
            baseline_err = f"{d['baseline_absolute_error']}{d['difference_unit']}" if d["baseline_absolute_error"] is not None else "缺失"
            lines.append(
                f"  区间宽度 {d['width']:g}{d['difference_unit']}，宽度/冻结朴素值绝对值 "
                f"{_pct(d['width_to_baseline'])}"
                + (f"（{d['baseline_note']}）" if d.get("baseline_note") else "")
                + (
                    f"；中点绝对误差 {d['midpoint_absolute_error']:g}{d['difference_unit']}，"
                    f"朴素绝对误差 {baseline_err}" if r["status"] == "scored" else ""
                )
            )
        for group in review["model_groups"]:
            lines.append(
                f"契约 {group['contract']}{_mode_suffix(group)} 配置档 {_profile_label(group)} "
                f"作者 {group['author']} × 复核 {group['reviewer']}："
                f"{group['reports']} 份报告，{group['companies']} 家公司，{group['periods']} 个目标期，"
                f"首份 {group['total']} 条，已兑现 {group['scored']}，朴素可比 {group['compared']}（仅描述，不作排名）"
            )
            for width in group["width_groups"]:
                distorted_note = (
                    f"；剔除 {width['distorted_baselines']} 条外推失真基线后中位 "
                    f"{_pct(width['clean_median_width_to_baseline'])}（n={width['clean_width_compared']}）"
                    if width["distorted_baselines"] else ""
                )
                lines.append(
                    f"  {width['metric']}（{width['unit']}）把握 {width['confidence']}%："
                    f"首份 {width['total']}，已兑现 {width['scored']}，朴素可比 {width['compared']}；"
                    f"相对宽度中位 {_pct(width['median_width_to_baseline'])}"
                    f"（非零基线 n={width['width_compared']}，含未兑现样本{distorted_note}）"
                )
        if review["shadowed_model_groups"]:
            lines.append("以下契约/模型配置因早期报告已占首份名额，在当前未筛选口径下仅作更新、未计入上方首份分组：")
            for sg in review["shadowed_model_groups"]:
                hint = f"（单独观测请加 --contract {sg['contract']}）" if sg["contract"] is not None else ""
                lines.append(
                    f"  契约 {sg['contract']}{_mode_suffix(sg)} 配置档 {_profile_label(sg)} "
                    f"作者 {sg['author']} × 复核 {sg['reviewer']}："
                    f"{sg['reports']} 份报告，{sg['companies']} 家公司，更新 {sg['updates']} 条{hint}"
                )
        if review["contract_independent_first"]:
            lines.append("按契约独立去重（不受早期契约占槽影响）：")
            for cs in review["contract_independent_first"]:
                lines.append(
                    f"  契约 {cs['contract']}{_mode_suffix(cs)}：首份 {cs['total']} 条（{cs['companies']} 家公司、"
                    f"{cs['periods']} 个目标期、已兑现 {cs['scored']}）；完整详情加 --contract {cs['contract']}"
                )
        log.info("\n%s", "\n".join(lines))
        if args.html:
            write_forecast_html(review, args.html)
        if args.json:
            fields = (
                "summary", "model_groups", "shadowed_model_groups", "contract_independent_first",
                "confidence_coverage", "generated_at", "scope",
            )
            result = {
                "forecasts": review["items"], **{key: review[key] for key in fields},
                **{key: review[key] for key in ("holdings_context", "contract_summaries") if key in review},
            }
            _write_scores(args.json, result | {"contracts": contract_counts([s for s in scored if s["first"]])})
        return
    if args.agenda:
        result = score_agenda(load_agenda(args.database, args.contract))
        log.info("\n%s", "\n".join(agenda_lines(result)))
        if args.json:
            _write_scores(args.json, result)
        return
    pro, today = market.client(), datetime.now(SHANGHAI).date()
    if args.opportunities:
        result = score_opportunities(pro, args.database, today)
        lines = [
            f"未建议开仓（非实际成交）· 按公司/月/阻碍组合取首条 · 相对 {BENCHMARK}",
            "组合间公司可重叠；至今窗口长短不一，不能据此判定估值偏差。",
            f"缺冻结材料或就绪口径的建议：{result['missing_decisions']}",
        ]
        for row in result["rows"]:
            latest = row["returns"].get("latest")
            lines.append(
                f"#{row['id']} {row['close_day']} {row['name']} {row['code']} {row['reason']} · "
                + (f"{row['entry']}→{latest['date']} 超额 {_pct(latest['excess'])}" if latest else "待观察")
            )
        for g in result["summary"]:
            lines.append(f"{g['reason']} {g['horizon']} n={g['n']} 平均超额 {_pct(g['mean'])} 跑赢 {_pct(g['beat'])}")
        log.info("\n%s", "\n".join(lines))
        if args.json:
            _write_scores(args.json, result)
        return
    if args.stances:
        stance_reports = _first_stance_per_month(_load_eligible_reports(args.database, args.contract))
        rows = score_stances(pro, score(pro, stance_reports, today), today)
        blind, aware = split_modes(rows)
        summary = summarize_stances(blind)
        holdings = {"holdings_context": {"summary": summarize_stances(aware)}} if aware else {}
        profiles = [identity | {"summary": summarize_stances(group)} for identity, group in profile_groups(rows)]
        lines = [
            f"V4 研究立场记分（{len(blind)} 份带立场报告{f'，知仓 {len(aware)} 份单列' if aware else ''}；"
            f"超额为入场至今相对 {BENCHMARK}）"
        ]
        lines.append(contract_line(rows))
        for row in rows:
            outcome = row.get("stance_outcome") or {}
            latest = row["returns"].get("latest")
            target = (
                f" 门槛价 {row['stance_calc']['price']:.2f} 至 {row['stance_calc']['valid_until']}"
                if row["stance"] == "等价格"
                else f" {row['trigger']['period']} {row['trigger']['metric']} {row['trigger']['op']} {row['trigger']['value']:g}"
                if row["stance"] == "等证据" and row["trigger"] else ""
            )
            if row.get("add_trigger"):
                t = row["add_trigger"]
                target = f" 加仓检查点（参考） {t['period']} {t['metric']} {t['op']} {t['value']:g}"
            status = (
                {"met": "达成", "not_met": "未达成", "pending": "待披露"}.get(outcome.get("status"), outcome.get("status", "—"))
                if row["stance"] != "等价格" else outcome.get("status", "—")
            )
            lines.append(
                f"#{row['id']} {row['code']} {row['name']} {row['stance']}{'（边界）' if row.get('boundary') else ''}{target} → {status}"
                f"{' ' + outcome['date'] if outcome.get('date') else ''} 至今超额 {_pct(latest['excess']) if latest else '—'}"
            )
        for profile in profiles:
            for key, g in profile["summary"].items():
                lines.append(
                    f"配置档 {_profile_label(profile)} 契约 {profile['contract']}{_mode_suffix(profile)} {key} "
                    f"n={g['n']} 已入场 {g['scored']} 平均超额 {_pct(g['mean_excess'])}"
                )
        log.info("\n%s", "\n".join(lines))
        if args.json:
            _write_scores(
                args.json,
                {"rows": rows, "summary": summary, **holdings, "profile_groups": profiles, "contracts": contract_counts(rows)},
            )
        return
    result = excess_returns(pro, args.database, today, args.contract)
    rows, stance_rows, summary = result["rows"], result["stance_rows"], result["summary"]
    lines = [f"V0 事后超额（基准 {BENCHMARK}，起点为报告完成后首个完整交易日收盘）", contract_line(rows), ""]
    for row in rows:
        latest = row["returns"].get("latest")
        lines.append(
            f"#{row['id']} {row['source']} {row['code']} {row['name']} {row['verdict']} 入场 {row['entry'] or '待入场'} "
            f"市值 {row['mv'] and round(row['mv'])}亿 至今超额 {_pct(latest['excess']) if latest else '—'}"
        )
    for key in ("verdict", "size", "stance"):
        groups = summary[key]
        heading = (
            f"按研究立场汇总（同月首份有效立场 n={len(split_modes(stance_rows)[0])}，未记录不占名额；"
            f"{contract_line(stance_rows)}）"
            if key == "stance" else f"按{ {'verdict': '结论', 'size': '市值三分位'}[key] }汇总"
        )
        lines += ["", heading]
        for g in groups:
            lines.append(
                f"{g['source']}{_mode_suffix(g)} {g[key]} {g['horizon']} n={g['n']} 均值 {_pct(g['mean'])} 中位 {_pct(g['median'])} "
                f"跑赢 {g['beat']:.0%} 左尾≤{LEFT_TAIL:.0%} {g['left_tail']:.0%}"
            )
    log.info("\n%s", "\n".join(lines))
    if args.json:
        _write_scores(args.json, result)


def main() -> None:
    parser, _ = cli_parser()
    run(scoring_args(parser))


if __name__ == "__main__":
    main()
