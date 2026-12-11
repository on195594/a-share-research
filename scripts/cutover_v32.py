"""Offline v31 export and v32 conversion. Mount this file into each matching image."""

import argparse
from collections import defaultdict
from contextlib import closing, contextmanager, ExitStack
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch


# Frozen v31 wordings used only for the offline backfill.
_BATCH_QUESTION_V31 = ("候选初筛深挖：从 6–12 个月持有角度，回报来源是什么？利润、现金与估值的改善是否依赖同一行业景气；"
                       "是否存在周期高点低市盈率、低基数增长或杠杆推高 ROE；哪些证据会使判断失效？")
_PRIOR_QUESTION_V31 = re.compile(
    r"相对上次研究（资料至 [0-9]{4}-[0-9]{2}-[0-9]{2}），哪些风险与检查点发生了变化？"
    r"|上次研究的财报期为 [0-9]{4}-[0-9]{2}-[0-9]{2}，(?:本公司公告检索截止日未记录|"
    r"本公司公告检索最晚至 [0-9]{4}-[0-9]{2}-[0-9]{2}，覆盖范围以各次查询的关键词和实际返回目录为准)"
    r"。优先核查新增或更正披露，沿用本次材料已有的原文与表值，按缺口补读历史原文。哪些风险与检查点发生了变化？"
)


def _derive_run_intent_v31(row, runs_by_id, capital_keys, batch_ids) -> str:
    from a_share_research import event_discovery, research_queries

    visited = set()
    while retry := re.fullmatch(r"web-retry:([0-9]+)", row["request_id"] or ""):
        if row["id"] in visited:
            raise ValueError(f"runs.{row['id']}: web-retry 链成环")
        visited.add(row["id"])
        original = int(retry[1])
        if original not in runs_by_id:
            raise ValueError(f"runs.{row['id']}: web-retry 缺少原任务 {original}")
        row = runs_by_id[original]

    kind = row["kind"]
    if kind in ("price", "diagnostic"):
        return kind
    req = json.loads(row["request"] or "{}") or {}
    key = row["request_id"] or ""
    question = req.get("question")
    if req.get("feedback") is not None:
        return "feedback"
    if req.get("independent") is True:
        return "blind_second_check"
    if key in capital_keys or key.startswith("capital-decision:"):
        return "capital_followup"
    if key.startswith("event-discovery:"):
        return "discovery_screen"
    company_key = row["company_key"]
    if key.startswith("research:"):
        submitted = date.fromisoformat(row["created_at"][:10])
        days = (submitted - timedelta(days=i) for i in range(event_discovery.MAX_CALENDAR_LOOKBACK_DAYS))
        if any(key == research_queries.request_key(event_discovery.REQUESTER, f"{day:%Y%m%d}:{company_key}") for day in days):
            return "discovery_screen"
    if (row["batch_id"] is not None or key.startswith("screening-batch:") or question == _BATCH_QUESTION_V31
            or (key.startswith("research:") and any(
                key == research_queries.request_key("screening-batch", f"batch{b}:{company_key}") for b in batch_ids))):
        return "batch_screen"
    if req.get("events") and (key.startswith("scan-") or not question):
        return "event_review"
    if kind == "research" and (not question or (isinstance(question, str) and _PRIOR_QUESTION_V31.fullmatch(question))):
        return "continuation"
    return "user_question"


def _json_default(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(type(value).__name__)


def _json(value):
    return json.dumps(value, default=_json_default, ensure_ascii=False, allow_nan=False, sort_keys=True)


@contextmanager
def _offline_path(path):
    """Recover any uncheckpointed pages on a private copy, never on the cold backup."""
    if not path.is_file():
        raise ValueError(f"缺少数据库 {path.name}")
    logs = [p for p in _sidecars(path) if not p.name.endswith("-shm") and p.is_file() and p.stat().st_size]
    if not logs:
        yield path
        return
    # SQLite mode=ro may still create a shared-memory index next to a WAL.
    # immutable=1 on the original would silently skip committed WAL frames.
    with tempfile.TemporaryDirectory(prefix="cutover-read-") as scratch:
        copy = Path(scratch) / path.name
        shutil.copyfile(path, copy)
        for log in logs:
            shutil.copyfile(log, copy.parent / log.name)
        with closing(sqlite3.connect(copy)) as db_copy:
            db_copy.execute("SELECT count(*) FROM sqlite_schema").fetchone()
            if db_copy.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                raise ValueError("无法读取冷备库 WAL")
        yield copy


def _readonly(path):
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _day(value):
    return date.fromisoformat(str(value)[:10])


class OfflineMarket:
    """Index frozen split-format TuShare responses. The cache contains request hashes, not API names."""

    BENCH = "H00906.CSI"
    FIELDS = {"close", "adj_factor", "low", "pe_ttm", "total_mv"}

    @staticmethod
    def _key(api, params):
        payload = json.dumps({"api": api, "params": params}, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(payload.encode()).hexdigest()

    def __init__(self, conn, cache, codes):
        self.cache = cache
        self.requested = set()
        anonymous = []
        self.values = defaultdict(dict)
        self.calendar = {}
        self.halts = defaultdict(set)
        self.latest = None
        self.codes = {code.split(".")[0] for code in codes} | {self.BENCH.split(".")[0]}
        # A price reference's latest adjusted bar is on the raw close basis.
        for code, day, close in conn.execute(
            "SELECT code,as_of,body ->> '$.levels.close' FROM prices ORDER BY id"
        ):
            if close is not None:
                self._put(code, _day(day), {"close": close})
        if cache is not None:
            for key, data in cache.execute(
                "SELECT key,data FROM tushare_cache WHERE instr(data,'trade_date') OR instr(data,'cal_date') ORDER BY rowid"
            ):
                frame = json.loads(data)
                columns = frame.get("columns", [])  # The cache also stores API cooldown and backfill control records.
                if not {"cal_date", "trade_date"}.intersection(columns):
                    continue
                if set(columns) == {"trade_date", "close"} and frame["data"]:
                    day_idx = columns.index("trade_date")
                    dates = [r[day_idx] for r in frame["data"]]
                    anonymous.append((key, _day(min(dates)), _day(max(dates))))
                for raw in frame["data"]:
                    row = dict(zip(columns, raw, strict=True))
                    if "cal_date" in row and "is_open" in row:
                        if row.get("exchange", "SSE") == "SSE":
                            self.calendar[_day(row["cal_date"])] = str(row["is_open"]) == "1"
                        continue
                    if not row.get("trade_date"):
                        continue
                    day = _day(row["trade_date"])
                    if row.get("close") is not None:
                        self.latest = max(self.latest or day, day)
                    if code := row.get("ts_code"):
                        if code.split(".")[0] in self.codes:
                            self._put(code, day, row)
        # The account provider requests only trade_date,close for H00906.
        # A different account/report window can reuse such a frame only after
        # verifying its opaque hash. Account for non-session range endpoints.
        for key, first, last in anonymous:
            for start in self._bounds(first, -1):
                for end in self._bounds(last, 1):
                    params = dict(ts_code=self.BENCH, start_date=start.strftime("%Y%m%d"),
                                  end_date=end.strftime("%Y%m%d"), fields="trade_date,close")
                    if key == self._key("index_daily", params):
                        self.exact("index_daily", self.BENCH, start, end, params["fields"])

    def _bounds(self, day, direction):
        yield day
        day += timedelta(days=direction)
        while self.calendar.get(day, day.weekday() < 5) is False:
            yield day
            day += timedelta(days=direction)

    def _put(self, code, day, row):
        # Keep index and exchange identities distinct even for securities
        # sharing six digits with an index (e.g. 000300.SH).
        code = self.symbol(code)
        if row.get("suspend_type") == "S" and not row.get("suspend_timing"):
            self.halts[code].add(day)
        for field in self.FIELDS.intersection(row):
            if row[field] is not None:
                value = Decimal(str(row[field]))
                if value.is_finite():
                    self.values[code, field][day] = value
        if row.get("close") is not None:
            self.latest = max(self.latest or day, day)

    @staticmethod
    def symbol(code):
        if "." in code:
            return code
        suffix = "SH" if code.startswith(("5", "6")) else "BJ" if code.startswith(("4", "8", "92")) else "SZ"
        return f"{code}.{suffix}"

    def exact(self, api, code, start, end, fields=None, *, on_day=False, **extra):
        """Recover symbol-less frames only when their original request hash proves attribution."""
        if self.cache is None:
            return
        params = dict(ts_code=self.symbol(code), start_date=start.strftime("%Y%m%d"),
                      end_date=end.strftime("%Y%m%d"), **extra)
        if on_day:
            params = {"ts_code": self.symbol(code), "trade_date": start.strftime("%Y%m%d")}
        if fields:
            params["fields"] = fields
        key = self._key(api, params)
        if key in self.requested:
            return
        self.requested.add(key)
        saved = self.cache.execute("SELECT data FROM tushare_cache WHERE key=?", (key,)).fetchone()
        if saved:
            frame = json.loads(saved[0])
            for raw in frame["data"]:
                row = dict(zip(frame["columns"], raw, strict=True))
                day = start if on_day else _day(row["trade_date"])
                self._put(code, day, row)

    def closes(self, code, start, end):
        api = "fund_daily" if code.startswith(("5", "159")) else "daily"
        self.exact(api, code, start, end, "ts_code,trade_date,open,high,low,close,vol,amount")
        self.exact(api, code, start, end, "trade_date,close")
        return self.between(code, "close", start, end)

    def index(self, start, end):
        self.exact("index_daily", self.BENCH, start, end, "trade_date,close")
        self.exact("index_daily", self.BENCH, start, end)
        return self.between(self.BENCH, "close", start, end)

    def trading_days(self, start, end):
        # Benchmark publication also witnesses an open session if no SSE
        # calendar response for that day was cached.
        return {day for day, opened in self.calendar.items() if opened and start <= day <= end} | set(self.index(start, end))

    def suspended(self, code, start, end):
        self.exact("suspend_d", code, start, end, "trade_date,suspend_type,suspend_timing", suspend_type="S")
        return {d for d in self.halts[self.symbol(code)] if start <= d <= end}

    def between(self, code, field, start, end):
        return {day: v for day, v in self.values[self.symbol(code), field].items() if start <= day <= end}

    def series(self, code, field, end):
        return {day.strftime("%Y%m%d"): float(v) for day, v in self.values[self.symbol(code), field].items()
                if day <= end}

    def trade_days(self, pro, start, end):
        return sorted(d.strftime("%Y%m%d") for d in self.trading_days(_day(start), _day(end)))

    def retrying_query(self, pro, api, *, ts_code, start_date=None, end_date=None, trade_date=None, fields=None):
        """DataFrame boundary for the installed validation.score/score_stances implementations."""
        import pandas as pd

        start, end = _day(trade_date or start_date), _day(trade_date or end_date)
        if api not in ("daily", "daily_basic", "index_daily", "adj_factor"):
            raise ValueError(f"Unsupported offline scoring API {api}")
        self.exact(api, ts_code, start, end, fields, on_day=trade_date is not None)
        field = {"daily": "low" if fields == "trade_date,low" else "close", "index_daily": "close",
                 "adj_factor": "adj_factor", "daily_basic": "pe_ttm" if fields == "trade_date,pe_ttm" else "total_mv"}[api]
        values = self.between(ts_code, field, start, end)
        if api == "daily" and field == "close":
            # V0 consumes adjusted observations. Missing factors are not a
            # license to assume a split-adjustment factor of one.
            self.exact("adj_factor", ts_code, start, end)
            factors = self.values[self.symbol(ts_code), "adj_factor"]
            values = {d: v for d, v in values.items() if d in factors}
        return pd.DataFrame([(d.strftime("%Y%m%d"), float(v)) for d, v in sorted(values.items())],
                            columns=["trade_date", field])


def _score_snapshot(conn, path, feed, today, batches, hypotheses, validation, zones, material, sources):
    """Run the installed scoring algorithms against frozen prices and the disclosed financial tables."""
    # The installed path-based loaders open their own connections. Use the same
    # read-only URI options even on an unwritable, checkpointed WAL backup.
    readers = SimpleNamespace(connect=lambda *args, **kwargs: _readonly(path))
    with ExitStack() as scope:
        scope.enter_context(patch.object(validation, "sqlite3", readers))
        if hasattr(zones, "sqlite3"):  # v31 opens its own connection; v32 delegates to validation.
            scope.enter_context(patch.object(zones, "sqlite3", readers))
        eligible = sorted(validation._load_eligible_reports(path), key=lambda r: (r["completed"], r["id"]))
        forecasts = validation.load_forecasts(path)
        agenda = validation.load_agenda(path)
        zone_reports = zones.load_reports(path)
    entered = [batches.load(row) for row in conn.execute(
        "SELECT * FROM batches WHERE status IN ('tracking','closed') ORDER BY id")]
    samples = hypotheses.load_samples(conn)
    # The online scorer obtains its financial table by fetching raw statements.
    # Offline use the latest already-disclosed financial rows for each metric/period.
    tables = defaultdict(dict)
    for code, table in conn.execute(
        "SELECT r.company_key,r.body -> '$.table' FROM reports r WHERE r.passed=1 AND substr(r.created_at,1,10)<=? "
        "AND json_type(r.body,'$.table')='array' ORDER BY r.created_at,r.id", (today.isoformat(),)
    ):
        for item in json.loads(table):
            metric = item["id"]
            dest = tables[code].setdefault(metric, {})
            for field in ("values", "exact_values", "unavailable"):
                dest[field] = dest.get(field, {}) | (item.get(field) or {})
            dest.update({k: v for k, v in item.items() if k not in ("values", "exact_values", "unavailable")})

    # The v31 scoring entry points hardwire their market and financial readers.
    # Replace only those boundaries; score, excess, horizons and all four
    # classifications are executed by the installed version.
    with ExitStack() as scope:
        scope.enter_context(patch.object(sources, "financials", lambda code: tables[code.split(".")[0]].values()))
        scope.enter_context(patch.object(material, "financial_table", lambda rows, _: rows))
        scope.enter_context(patch.object(validation.market, "trade_days", feed.trade_days))
        scope.enter_context(patch.object(validation.market, "retrying_query", feed.retrying_query))
        v0 = validation.score(feed, validation.first_per_month(eligible), today)
        v4 = validation.score_stances(feed, validation.score(feed, validation._first_stance_per_month(eligible), today), today)
        validation.score_forecasts(forecasts, today=today)
        v5 = validation.score_agenda(agenda, pro=feed, today=today)

        # Let the A3 loader request its six-year calendar and 1,250-session
        # PE history using exactly the range keys used by the installed engine.
        calendar, zone_market, benchmark = zones.load_market(feed, zone_reports, today)
        for code, values in zone_market.items():
            values["close"].update(feed.series(code, "close", today))
        a3 = zones.diagnose(zone_reports, calendar, zone_market, benchmark)

    selected = [b for b in entered if b.get("entry") and batches.ranking_halves(b)]
    starts = [_day(b["entry"]["date"]) for b in selected] + [_day(r["completed"]) for r in samples]
    start = min(starts, default=today)
    feed.index(start, today)
    bench = feed.series(feed.BENCH, "close", today)
    days = feed.trade_days(feed, start, today)
    codes = {code for b in selected for group in batches.ranking_halves(b) for code in group}
    codes.update(s["code"] for s in samples)
    adjusted, raw = {}, {}
    for code in sorted(codes):
        if bench:
            end = _day(max(bench))
            feed.closes(code, start, end)
            feed.exact("adj_factor", code, start, end)
        raw[code] = feed.series(code, "close", today)
        factors = feed.series(code, "adj_factor", today)
        adjusted[code] = {d: v * factors[d] for d, v in raw[code].items() if d in factors}
    h1 = [hypotheses.score_batch(b, days, bench, adjusted) for b in selected]
    h3 = [hypotheses.score_sample(s, days, bench, raw[s["code"]], adjusted[s["code"]]) for s in samples]
    return {
        "validation": {
            "cohorts": [{"id": r["id"], "source": r["source"], "contract": r["contract"],
                         "profile_sha256": r["profile_sha256"]} for r in eligible],
            "V0": {"rows": [{k: r[k] for k in ("id", "source", "entry", "returns", "mv", "size", "verdict")} for r in v0],
                   "verdict": validation.summarize(v0, "verdict"), "size": validation.summarize(v0, "size")},
            "V1": {"rows": forecasts, "summary": validation.summarize_forecasts(forecasts)},
            "V4": {"rows": v4, "summary": [validation.summarize_stances(group) for group in validation.split_modes(v4)]},
            "V5": v5,
        },
        "hypotheses": {"returns": [[b["id"], batches.returns(b)] for b in entered], "H1": h1, "samples": samples,
                       "H3": h3, "summary_h1": hypotheses.summarize_h1(h1), "summary_h3": hypotheses.summarize_h3(h3)},
        "zones": a3,
    }


def _companies(conn):
    return [r[0] for r in conn.execute(
        "SELECT company_key FROM reports UNION SELECT company_key FROM subscriptions "
        "UNION SELECT company_key FROM scan_events ORDER BY 1")]


def _market_codes(conn):
    codes = set(_companies(conn))
    for (projection,) in conn.execute("SELECT projection FROM account_position_books"):
        codes.update(c["code"] for c in json.loads(projection)["cycles"])
    for (code,) in conn.execute("SELECT j.key FROM batches,json_each(entry,'$.prices') j"):
        codes.add(code)
    return codes


def _citation(body, event, sections):
    documents = {"D0": body.get("document") or {}}
    documents.update({k: v.get("document") or {} for k, v in (body.get("sources") or {}).items() if v})
    keys = {k for k, v in documents.items() if v.get("url") == event["url"] and event["url"]}
    questions = {q.get("where") for q in body.get("open_questions") or []}
    cited, substring = [], []
    for section in sections:
        for i, item in enumerate(body.get(section) or []):
            if not isinstance(item, dict) or not any(
                isinstance(c, dict) and "ref" not in c and c.get("source", "D0") in keys for c in item.get("cites") or []
            ):
                continue
            ref = f"{section}[{i}]"
            cited.append(ref)
            if (section not in questions and ref not in questions and item.get("status") != "无法判断"
                    and "无法判断" in str(item.get("text", ""))):
                substring.append(ref)
    return cited, substring


def _events_snapshot(conn, today, scans, ready_set, evidence_engine):
    opened, ready, audits, resolutions = {}, {}, {}, {}
    history = scans.ScanHistory(conn)
    for code in _companies(conn):
        events = scans.events(conn, code=code)
        reviews = scans.event_reviews(conn, code, company_events=events)
        opened[code] = {str(e["id"]): e for e in scans.open_events(conn, code)}
        resolutions[code] = {str(e["id"]): e["review"]["report_id"] for e in reviews
                             if e["review"]["state"] == "included"}
        card = scans.card_or_none(conn, code, history=history, reviews=reviews)
        proof = ready_set.period_evidence(conn, card, today)
        close = history.close(code)["last_close"]
        ready[code] = {"status": proof.status, "cards": proof.cards, "card_status": card and card["status"],
                       "ready": bool(card and card["status"] == "有效" and proof.is_ready(close)),
                       "thresholds_met": all(c["stance_action"] in ("现在分批", "等价格") and close is not None
                                             and c["threshold"] is not None and Decimal(str(close)) > 0
                                             and Decimal(str(close)) <= Decimal(str(c["threshold"])) for c in proof.cards),
                       "older_blockers": []}
        older = proof.cards[1] if len(proof.cards) > 1 else None
        for row in conn.execute("SELECT id,body FROM reports WHERE company_key=? ORDER BY id", (code,)):
            body = json.loads(row["body"])
            literal = "无法判断" in json.dumps(body, ensure_ascii=False)
            if not literal and (not older or row["id"] != older["report_id"]):
                continue
            citations = []
            for e in events:
                cited, substring = _citation(body, e, evidence_engine.CITED_SECTIONS)
                review = evidence_engine.event_evidence(body, e)
                if (older and row["id"] == older["report_id"] and e["severity"] >= 2
                        and e["kind"] in ("major_risk", "forecast") and e["action"] in ("deferred", "queued_review", "covered")
                        and e["announced"] >= older["period"] and review["state"] not in evidence_engine.RESOLVED):
                    ready[code]["older_blockers"].append(e["id"])
                if literal and cited:
                    citations.append({"event": e["id"], "url": e["url"], "items": cited, "substring": substring, "state": review["state"]})
            if literal:
                audits[str(row["id"])] = citations
    return {"open_events": opened, "ready_set": ready, "citation_audit": audits, "resolutions": resolutions}


def _snapshot(conn, path, data_dir, as_of, accounts, batches, hypotheses, validation, zones,
              material, sources, scans, ready_set, evidence_engine, capital_scoring):
    cache_path = data_dir / "tushare_cache.db"
    with ExitStack() as stack:
        cache = None
        if cache_path.is_file():
            snapshot = stack.enter_context(_offline_path(cache_path))
            cache = stack.enter_context(closing(_readonly(snapshot)))
        feed = OfflineMarket(conn, cache, _market_codes(conn))
        # Never use the wall clock. A book without observations has an explicitly
        # empty market window; report dates still determine frozen period eligibility.
        latest_report = conn.execute("SELECT max(substr(created_at,1,10)) FROM reports").fetchone()[0]
        today = as_of or feed.latest or _day(latest_report or "1970-01-01")
        result = {"as_of": today.isoformat(), **accounts(conn, feed, today)}
        result.update(_score_snapshot(conn, path, feed, today, batches, hypotheses, validation, zones, material, sources))
    result.update(_events_snapshot(conn, today, scans, ready_set, evidence_engine))
    result["capital"] = {
        "recommendations": [list(r) for r in conn.execute("SELECT id,content_hash FROM capital_recommendations ORDER BY id")],
        "simulations": [list(r) for r in conn.execute(
            "SELECT recommendation_id,finished,error,state -> '$.result.checkpoints',state FROM capital_simulations ORDER BY 1")],
        "pending": [list(r) for r in conn.execute(
            f"SELECT r.id,{capital_scoring._ACCOUNT_ID} {capital_scoring._PENDING} ORDER BY r.id", (today.isoformat(),))],
    }
    return json.loads(_json(result))


def _overlap(path, protected):
    return any(path.resolve() == p.resolve() or path.exists() and p.exists() and path.samefile(p) for p in protected)


def export_baseline(source, data_dir, output):
    from a_share_research import batches, capital_scoring, hypotheses, material, ready_set, scans, sources, validation, zones

    if _overlap(output, [source, data_dir / "tushare_cache.db", *_sidecars(source), *_sidecars(data_dir / "tushare_cache.db")]):
        raise ValueError("基准输出与只读输入重叠")
    with _offline_path(source) as snapshot, closing(_readonly(snapshot)) as conn:
        _version(conn, 31)
        baseline = _snapshot(conn, snapshot, data_dir, None, accounts_baseline_v31, batches, hypotheses, validation,
                             zones, material, sources, scans, ready_set, scans, capital_scoring)
    with tempfile.NamedTemporaryFile("w", dir=output.parent, delete=False, encoding="utf-8") as out:
        tmp = Path(out.name)
        try:
            json.dump(baseline, out, ensure_ascii=False, allow_nan=False)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
            os.replace(tmp, output)
        finally:
            tmp.unlink(missing_ok=True)
    return {"exported": True, "schema_version": 31, "as_of": baseline["as_of"]}


def _version(conn, required):
    actual = conn.execute("PRAGMA user_version").fetchone()[0]
    if actual != required:
        raise ValueError(f"user_version={actual}, expected {required}")


def _same(before, after, path):
    # Python equates True, 1 and 1.0. Frozen counts and flags must retain their types.
    if type(before) is type(after):
        # SQLite REAL in the old monitor and Decimal in the new monitor can
        # carry different display scales for exactly the same monetary value.
        if isinstance(before, str) and path.startswith("account.") and path.rsplit(".", 1)[-1] in (
            "cash", "cost_price", "stop_loss_15", "stop_loss_20", "reference_cost", "main_entry_basis", "additions_since_main",
        ):
            field = path.rsplit(".", 1)[-1]
            try:
                old_dec, new_dec = Decimal(before), Decimal(after)
                if old_dec == new_dec:
                    return
                if (
                    field == "reference_cost"
                    and float(old_dec) == float(new_dec)
                    and abs(old_dec - new_dec) <= Decimal("1e-12")
                ):
                    return
            except InvalidOperation:
                raise ValueError(f"parity mismatch: {path}") from None
        if isinstance(before, dict) and before.keys() == after.keys():
            for k in sorted(before):
                _same(before[k], after[k], f"{path}.{k}")
            return
        if isinstance(before, list) and len(before) == len(after):
            for i, (old, new) in enumerate(zip(before, after, strict=True)):
                _same(old, new, f"{path}[{i}]")
            return
        if not isinstance(before, (dict, list)) and before == after:
            return
    raise ValueError(f"parity mismatch: {path}")


def _parity(before, after):
    special = {"open_events", "ready_set", "citation_audit", "resolutions"}
    _same(sorted(before), sorted(after), "baseline fields")
    for metric in sorted(before.keys() - special):
        _same(before[metric], after[metric], metric)

    witnesses = set()
    audits = []
    old_proof, new_proof = before["citation_audit"], after["citation_audit"]
    _same(list(sorted(old_proof)), list(sorted(new_proof)), "citation_audit.reports")
    for report, old in old_proof.items():
        new = new_proof[report]
        _same(len(old), len(new), f"citation_audit.{report}")
        for a, b in zip(old, new, strict=True):
            if (a["state"] in ("unable", "open") and b["state"] == "included" and a["substring"]
                    and a | {"state": "included"} == b):
                witnesses.add((str(a["event"]), int(report)))
            else:
                _same(a, b, f"citation_audit.{report}.{a['event']}")

    for metric in ("open_events", "ready_set", "resolutions"):
        _same(sorted(before[metric]), sorted(after[metric]), metric + ".companies")
    for code, old in before["open_events"].items():
        new = after["open_events"][code]
        if new.keys() - old.keys():
            raise ValueError("parity mismatch: open_events newly opened event")
        closed = old.keys() - new.keys()
        old_resolved, resolved = before["resolutions"][code], after["resolutions"][code]
        for event in old.keys() & new.keys():
            _same(old[event], new[event], f"open_events.{event}")
        for event in closed:
            report = resolved.get(event)
            if (event, report) not in witnesses:
                raise ValueError(f"parity mismatch: open_events.{event} no matching announcement citation")
            audits.append({"event_id": int(event), "report_id": report})
        for event in old_resolved.keys() | resolved.keys():
            if event not in closed and old_resolved.get(event) != resolved.get(event):
                if (event, resolved.get(event)) not in witnesses:
                    raise ValueError(f"parity mismatch: resolutions.{event}")

        old_ready, new_ready = before["ready_set"][code], after["ready_set"][code]
        expected = dict(old_ready)
        if closed and not new and old_ready["card_status"] == "待复核" and new_ready["card_status"] == "有效":
            expected["card_status"] = "有效"
        removed = set(old_ready["older_blockers"]) - set(new_ready["older_blockers"])
        if removed:
            older_report = old_ready["cards"][1]["report_id"]
            for event in removed:
                if (str(event), older_report) not in witnesses:
                    raise ValueError(f"parity mismatch: ready_set.older_blockers.{event}")
                audits.append({"event_id": event, "report_id": older_report})
            expected["older_blockers"] = [i for i in old_ready["older_blockers"] if i not in removed]
            if not expected["older_blockers"] and expected["status"] == "首卡未覆盖重大披露":
                expected["status"] = "已独立二检"
        if expected != old_ready:
            expected["ready"] = (expected["status"] == "已独立二检" and expected["card_status"] == "有效"
                                 and expected["thresholds_met"])
        _same(expected, new_ready, "ready_set")
    return audits


def _account_binding_v31(conn):
    from a_share_research import gate

    row = conn.execute("SELECT mode,watermark FROM account_source WHERE id=1").fetchone()
    if row is None:
        if any(conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table in
               ("account_books", "account_analysis_history")):
            raise ValueError("account_source: 现存账户数据缺少 ledger 绑定")
        return None
    if row[0] != "ledger":
        raise ValueError("account_source.mode 必须为 ledger")
    binding = gate.loads_strict(row[1])
    account = binding["account_id"]
    active = conn.execute(
        "SELECT v.manifest FROM policy_activations a LEFT JOIN policy_versions v ON v.identity=a.identity "
        "ORDER BY a.id DESC LIMIT 1"
    ).fetchone()
    policy_scope = gate.loads_strict(active[0])["parameters"].get("account_scope") if active and active[0] is not None else None
    scope = binding.get("account_scope", policy_scope)
    if not isinstance(scope, str) or not scope or scope != scope.strip():
        raise ValueError("account_source.account_scope 须为非空字符串且首尾无空白")
    if policy_scope is not None and scope != policy_scope:
        raise ValueError("account_source.account_scope 与生效政策的 account_scope 不一致")
    if not conn.execute("SELECT 1 FROM account_books WHERE account_id=?", (account,)).fetchone():
        raise ValueError("account_source.account_id 未指向账本")
    return account, scope


def _amount_text(value):
    amount = Decimal(str(value))
    if not amount.is_finite():
        raise ValueError("账户金额必须是有限数")
    return str(amount)


def _ledger_balances(conn, book):
    from a_share_research.account.reconciliation import Event, Opening, project

    account = book["account_id"]
    rows = conn.execute(
        "SELECT j.* FROM account_journal j LEFT JOIN account_voids v ON v.event_id=j.id "
        "WHERE j.account_id=? AND v.event_id IS NULL ORDER BY j.id", (account,)
    ).fetchall()
    events = [(r["business_id"], Event.model_validate_json(r["event"])) for r in rows]
    opening = Opening.model_validate_json(book["opening"])
    closing = project(opening, [event for _, event in events])
    saved = Opening.model_validate_json(book["projection"])
    if saved.cash != closing.cash:
        raise ValueError(f"account.cash ({account}): 期末现金与流水重放不一致")
    if saved.positions != closing.positions:
        raise ValueError(f"account.closing.positions ({account}): 期末股数与流水重放不一致")
    return opening, closing, rows, events


def _raw_nav(conn, account, history, as_of):
    # daily() formats the presentation at 6 decimals. Use its installed valuation
    # functions and the installed 34-digit Modified Dietz engine before formatting.
    from a_share_research import db
    from a_share_research.account import nav
    from a_share_research.core import account_nav

    opened_at, opening, events = nav._book(conn, account)
    first = opened_at.astimezone(db.SHANGHAI).date()

    def result(rows, first_gap):
        return {"series": [[row["date"].isoformat(), str(row["nav"])] for row in rows],
                "first_gap": first_gap}

    trading = history.trading_days(first, as_of) if first <= as_of else set()
    if not trading:
        return result([], {"date": first.isoformat(), "field": "trading_days", "reason": "no_observed_session"})
    # The first available session may already have closed when the ledger was opened.
    local = opened_at.astimezone(db.SHANGHAI)
    if max(trading) == local.date() and (local.hour, local.minute, local.second, local.microsecond) > (15, 0, 0, 0):
        return result([], {"date": first.isoformat(), "field": "trading_days", "reason": "no_close_after_opening"})
    stamps = nav._closing_stamps(opened_at, trading)
    holdings = nav._closing_positions(stamps, opening, events)
    index = history.index(stamps[0][0], as_of)
    missing = [(day, "index", "H00906.CSI", "missing_benchmark_close") for day, _ in stamps if day not in index]
    history_days = {}
    for day, position, *_ in holdings:
        for code in position.positions:
            history_days.setdefault(code, []).append(day)
    # Determine which exact input ends the comparable window, including suspensions
    # with no earlier price. Preserve calculation errors from every covered day.
    closes, suspended = {}, {}
    for code, held in history_days.items():
        prices = closes[code] = history.closes(code, first - nav.PRICE_LOOKBACK, as_of)
        absent = [day for day in held if day not in prices]
        if absent:
            stops = suspended[code] = history.suspended(code, absent[0], absent[-1])
            for day in absent:
                if day not in stops:
                    missing.append((day, "close", code, "no_close_or_confirmed_suspension"))
                    break
                if not any(stamp <= day for stamp in prices):
                    missing.append((day, "close", code, "no_pre_suspension_close"))
                    break
    first_gap = None
    if missing:
        day, field, code, reason = min(missing)
        first_gap = {"date": day.isoformat(), "field": field, "code": code, "reason": reason}
        holdings = [item for item in holdings if item[0] < day]
    if not holdings:
        return result([], first_gap)
    gaps = []
    values = nav._valuations(holdings, first, as_of, lambda code, *_: closes[code],
                             lambda code, *_: suspended[code], gaps)
    if gaps:
        raise ValueError(f"nav.series: {gaps[0]}")
    days = [account_nav.Day(**point.model_dump(), benchmark=index[point.date]) for point in values]
    if first_gap and not any(point.total_assets > 0 for point in days):
        return result([], first_gap)
    rows = account_nav.series(days[nav._first_funded(days):])
    return result(rows, first_gap)


def _account_measurements(conn, binding, history, as_of, cycles):
    if binding is None:
        return {"account": None, "nav": {"series": [], "first_gap": None}}
    account, scope = binding
    book = conn.execute("SELECT * FROM account_books WHERE account_id=?", (account,)).fetchone()
    opening, closing, _, _ = _ledger_balances(conn, book)

    cost = conn.execute("SELECT basis,projection FROM account_position_books WHERE account_id=?", (account,)).fetchone()
    if cost is None:
        raise ValueError(f"account.{account}.costs: 绑定账本缺少成本期初")

    def costs(cycles):
        return {c["cycle_id"]: {"code": c["code"], "shares": c["shares"], "cost_price": _amount_text(c["cost_price"]),
                                "buy_date": c["buy_date"], "exit_date": c.get("exit_date")} for c in cycles}

    opening_facts = {"cash": _amount_text(opening.cash), "positions": opening.positions,
                     "costs": costs(json.loads(cost["basis"]))}
    closing_facts = {"cash": _amount_text(closing.cash), "positions": closing.positions,
                     "costs": costs(json.loads(cost["projection"])["cycles"])}

    holdings, sleeve = {}, None
    for cycle, risk in cycles:
        if cycle["exit_date"] is not None:
            continue
        code = cycle["code"]
        entry = {"code": code, "cycle_id": cycle["cycle_id"], "buy_date": cycle["buy_date"],
                 "shares": cycle["shares"], "cost_price": _amount_text(cycle["cost_price"])}
        if code == "515800":
            sleeve = entry
        else:
            for field in ("reference_cost", "stop_loss_15", "stop_loss_20", "main_entry_basis", "additions_since_main"):
                if risk[field] is None:
                    raise ValueError(f"account.holdings.{code}.{field} 缺失")
                entry[field] = _amount_text(risk[field])
            if risk["initial_shares"] is None:
                raise ValueError(f"account.holdings.{code}.initial_shares 缺失")
            entry["initial_shares"] = risk["initial_shares"]
            holdings[code] = entry
    return {"account": {"account_id": account, "account_scope": scope,
                        "opening": opening_facts, "closing": closing_facts, "cash": _amount_text(closing.cash),
                        "holdings": holdings, "sleeve": sleeve},
            "nav": _raw_nav(conn, account, history, as_of)}


def accounts_baseline_v31(conn, history, as_of):
    from a_share_research.account import projection_ids
    from a_share_research.policy.v0 import account_store

    binding = _account_binding_v31(conn)
    cycles = []
    if binding:
        account = binding[0]
        # This is the v31 monitor's source of reference cost and both stop lines.
        policies = {row["id"]: row for row in account_store.project(conn, account)["holdings"]}
        ids = projection_ids.lookup(conn, account, "cycle")
        raw, = conn.execute("SELECT projection FROM account_position_books WHERE account_id=?", (account,)).fetchone()
        cycles = [(cycle, policies[ids[cycle["cycle_id"]]]) for cycle in json.loads(raw)["cycles"]]
    return _account_measurements(conn, binding, history, as_of, cycles)


def accounts_baseline_v32(conn, history, as_of):
    from a_share_research.policy import monitor_engine, service

    binding = conn.execute("SELECT account_id,account_scope FROM account_books WHERE is_bound=1").fetchone()
    if binding is None and conn.execute("SELECT 1 FROM account_books LIMIT 1").fetchone():
        raise ValueError("account.account_id: 缺少绑定账本")
    cycles = []
    if binding:
        for facts in service.cycle_facts(conn, binding[0]):
            cycle = facts.cycle.model_dump(mode="json")
            risk = (monitor_engine.cycle_risk_basis(facts).model_dump()
                    if cycle["code"] != "515800" and cycle["exit_date"] is None else {})
            cycles.append((cycle, risk))
    return _account_measurements(conn, binding, history, as_of, cycles)


def _v31_entry_context(conn, account, rows):
    from a_share_research.account import position_store
    from a_share_research.account.reconciliation import Event, identity

    entries = {}
    for request, keys in position_store.active_batch_requests(conn, rows):
        for index, entry in request.get("position_entries", {}).items():
            event = Event.model_validate(request["events"][int(index)])
            business_id = identity(event, account)
            if business_id in keys:
                entries["event:" + business_id] = entry
    return entries


def _v32_cost_book(conn, target, book, cost, policy_opening):
    from a_share_research import gate
    from a_share_research.account import positions, position_store

    account = book["account_id"]
    opening, closing, rows, events = _ledger_balances(conn, book)
    if cost["version"] != book["version"]:
        raise ValueError(f"account_position_books.{account}.version 与账本版本不一致")
    legacy = {} if policy_opening is None else {
        row["id"]: row for row in json.loads(policy_opening["snapshot"])["holdings"]
    }
    old_seeds = json.loads(cost["basis"])
    seeds, seed_rows = [], {}
    for seed in old_seeds:
        holding = legacy.get(seed["legacy_holding_id"])
        if policy_opening is not None:
            if (holding is None or holding["code"] != seed["code"] or holding["shares"] != seed["shares"]
                    or holding["buy_date"] != seed["buy_date"]
                    or Decimal(str(holding["cost_price"])) != Decimal(str(seed["cost_price"]))
                    or holding["exit_date"] is not None):
                raise ValueError(f"account_position_books.{account}.{seed['cycle_id']}: 成本与政策期初种子不一致")
            seed_rows[seed["cycle_id"]] = holding
        clean = {k: v for k, v in seed.items() if k not in ("policy_identity", "legacy_holding_id")}
        clean["name"] = holding["name"] if holding is not None else None
        seeds.append(positions.PositionSeed.model_validate(clean))

    if positions.replay(seeds, [], {})["positions"] != {k: v for k, v in opening.positions.items() if v}:
        raise ValueError(f"account_position_books.{account}.basis: 期初股数不一致")
    batches = list(position_store.active_batch_requests(conn, rows))
    replayed = positions.replay(seeds, events, position_store.batch_context(account, batches, "position_entries"),
                                dividend_cycles=position_store.batch_context(account, batches, "position_dividends"))
    expected = json.loads(cost["projection"])
    old_cycles = {c["cycle_id"]: c.copy() for c in expected["cycles"]}
    for cycle in expected["cycles"]:
        cycle.pop("legacy_holding_id")
        cycle.pop("policy_identity")
        if cycle["cycle_id"] in seed_rows:
            cycle["name"] = seed_rows[cycle["cycle_id"]]["name"]
    if expected != replayed or replayed["positions"] != closing.positions:
        raise ValueError(f"account_position_books.{account}.projection: 成本、数量或经济流水步骤重放不一致")
    evidence = json.loads(cost["evidence_hashes"])
    if policy_opening is not None:
        evidence = list(dict.fromkeys([*evidence, *json.loads(policy_opening["evidence_hashes"])]))
    target.execute("INSERT INTO account_position_books(account_id,version,created_at,evidence_hashes,basis,projection) "
                   "VALUES(?,?,?,?,?,?)",
                   (account, cost["version"], cost["created_at"], gate.canonical(evidence),
                    gate.canonical([s.model_dump(mode="json") for s in seeds]), gate.canonical(replayed)))
    return old_cycles, seed_rows, legacy, _v31_entry_context(conn, account, rows)


def _legacy_analysis_state(snapshot, baseline, holding_id):
    from a_share_research.account.cycle_models import CycleAnalysisState

    tiers = snapshot["holding_tier_state"]
    theses = snapshot["holding_thesis_versions"]
    active = [t["version"] for t in theses if t["status"] == "active"]
    if len(tiers) > 1 or len(active) > 1 or any(row["holding_id"] != holding_id
                                                 for values in snapshot.values() for row in values):
        raise ValueError(f"持仓 {holding_id} 的旧分析状态行归属或活动版本不一致")
    return CycleAnalysisState(policy_baseline=baseline, theses=theses, active_thesis_version=next(iter(active), None),
                              l3_conditions=snapshot["holding_l3_conditions"], alerts=snapshot["holding_alerts"],
                              tier=tiers[0] if tiers else {})


def _legacy_analysis_tables(conn, hid):
    from a_share_research.account.cycle_models import CycleAlert, L3Condition, Thesis, TierState

    tables = {"holding_tier_state": TierState, "holding_thesis_versions": Thesis,
              "holding_l3_conditions": L3Condition, "holding_alerts": CycleAlert}
    return {table: [dict(row) for row in conn.execute(
        f"SELECT {','.join(model.model_fields)} FROM {table} WHERE holding_id=? ORDER BY 1", (hid,))]
            for table, model in tables.items()}


def _freeze_v31_policy(profiles, identity, fields, seed, opened_at):
    from a_share_research.account.cycle_models import CyclePolicyBaseline

    profile = profiles.get(identity)
    framework = fields.get("framework")
    if profile is None or framework not in profile["stops"]:
        raise ValueError(f"无法冻结周期止损参数: profile={identity!r}, framework={framework!r}")
    confident = fields.get("framework_confident", False)
    if confident not in (0, 1):
        raise ValueError("framework_confident 必须为 0 或 1")
    seed_fields = {}
    if seed is not None:
        seed_fields = {"seed_reference_cost": _amount_text(seed["reference_cost"]),
                       "seed_stop_loss": (_amount_text(seed["stop_loss_15"]), _amount_text(seed["stop_loss_20"])),
                       "seed_initial_shares": seed["initial_shares"],
                       "seed_main_entry_basis": _amount_text(seed["main_entry_basis"]),
                       "seed_additions_since_main": _amount_text(seed["additions_since_main"]),
                       "dividend_checked_through": opened_at[:10]}
    return CyclePolicyBaseline(policy_identity=identity, framework=framework, framework_confident=bool(confident),
                               stop_loss_pct=profile["stops"][framework], main_entry_ratio=profile["main_entry_ratio"],
                               **seed_fields)


def _write_cycle_history(target, book, cycle_id, code, hid, baseline, revisions, initial_snapshot, initial_evidence, stamp):
    from a_share_research import gate

    account = book["account_id"]
    if not revisions:
        request = {"source": "cutover_v31", "account_id": account, "cycle_id": cycle_id,
                   "holding_id": hid, "policy_baseline": baseline.model_dump(mode="json") if baseline else None}
        revisions = [{"created_at": stamp, "actor_key_id": None, "source": "cutover_v31",
                      "request": gate.canonical(request), "request_hash": gate.digest(request),
                      "evidence_hashes": gate.canonical(initial_evidence), "snapshot": gate.canonical(initial_snapshot)}]
    seen = set()
    for version, row in enumerate(revisions):
        request, request_hash = row["request"], row["request_hash"]
        if gate.digest(gate.loads_strict(request)) != request_hash:
            raise ValueError(f"account_analysis_history.{account}.{cycle_id}.{version}.request_hash 不一致")
        if request_hash in seen:
            # The old unique constraint was per branch. Keep both receipts when
            # two commissions submitted exactly the same request in their branches.
            original = {"v31_revision_id": row["id"], "v31_request": gate.loads_strict(request),
                        "v31_request_hash": request_hash}
            request, request_hash = gate.canonical(original), gate.digest(original)
        seen.add(request_hash)
        state = _legacy_analysis_state(gate.loads_strict(row["snapshot"]), baseline, hid)
        target.execute(
            "INSERT INTO account_analysis_history(account_id,cycle_id,company_key,version,request_hash,source,"
            "actor_key_id,created_at,evidence_hashes,request,snapshot) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (account, cycle_id, code, version, request_hash, row["source"], row["actor_key_id"], row["created_at"],
             row["evidence_hashes"], request, gate.canonical(state.model_dump(mode="json")))
        )


def _convert_cycle_histories(conn, target, book, cost, opening, profiles, economic, *, bound):
    from collections import defaultdict

    account = book["account_id"]
    cycles, seed_rows, legacy, entries = economic
    policy_id = opening["profile_identity"] if opening is not None else None
    mapped = dict(conn.execute("SELECT identity,legacy_id FROM account_projection_ids "
                               "WHERE account_id=? AND kind='cycle'", (account,)))
    for cid, seed in seed_rows.items():
        if cid in mapped and mapped[cid] != seed["id"]:
            raise ValueError(f"account_projection_ids.{account}.{cid}: 原种子与持仓映射不一致")
        mapped[cid] = seed["id"]
    by_hid = {hid: cid for cid, hid in mapped.items()}
    if len(by_hid) != len(mapped):
        raise ValueError(f"account_projection_ids.{account}: 同一持仓关联了多个周期")
    # Old closed holdings need not have a cost seed or an account_projection_ids row.
    if bound:
        for row in conn.execute("SELECT * FROM holdings ORDER BY id"):
            hid = row["id"]
            if hid in legacy and row["code"] != legacy[hid]["code"]:
                raise ValueError(f"holdings.{hid}.code 与冻结的政策期初不一致")
            legacy.setdefault(hid, dict(row))
    legacy_by_cycle = {}
    for hid, values in legacy.items():
        cid = by_hid.get(hid, f"legacy:{hid}")
        if cid in mapped and mapped[cid] != hid:
            raise ValueError(f"account_projection_ids.{account}.{cid}: 历史持仓编号冲突")
        legacy_by_cycle[cid] = values
        by_hid[hid] = cid

    # Keep unscoped snapshots on the bound account, followed by the entire
    # journal-analysis branch (whose independent v0 may reference a legacy revision).
    revisions = defaultdict(list)
    previous = {}
    for row in conn.execute(
        "SELECT * FROM account_analysis_history WHERE account_id=? OR (? AND account_id='') "
        "ORDER BY account_id!='',holding_id,version", (account, bound)
    ):
        hid = row["holding_id"]
        cid = by_hid.get(hid)
        if cid is None or (row["account_id"] and row["cycle_id"] != cid):
            raise ValueError(f"account_analysis_history.{row['id']}: 不能确定原持仓周期")
        branch = (row["account_id"], hid)
        if (row["version"], row["parent_id"]) != previous.get(branch, (0, None)):
            raise ValueError(f"account_analysis_history.{row['id']}: 旧版本或前序关系不连续")
        previous[branch] = row["version"] + 1, row["id"]
        revisions[cid].append(row)

    ids = cycles.keys() | legacy_by_cycle.keys() | revisions.keys()
    # A corrected opening no longer has an economic projection. Its immutable
    # journal and original position_entries still identify the retired cycle's policy.
    retired = revisions.keys() - cycles.keys() - legacy_by_cycle.keys()
    if retired:
        all_rows = conn.execute("SELECT * FROM account_journal WHERE account_id=? ORDER BY id", (account,)).fetchall()
        historic_entries = _v31_entry_context(conn, account, all_rows)
        entries.update({cid: historic_entries[cid] for cid in retired if cid in historic_entries})

    for cid in sorted(ids):
        holding = legacy_by_cycle.get(cid)
        active = cycles.get(cid)
        old = revisions[cid]
        code = (active["code"] if active else holding["code"] if holding else old[-1]["company_key"])
        hid = mapped.get(cid, holding["id"] if holding is not None else None)
        if hid is None or any(row["company_key"] != code for row in old):
            raise ValueError(f"account_analysis_history.{account}.{cid}: 历史版本的周期或公司归属不一致")
        if active is not None and active["legacy_holding_id"] is not None and active["legacy_holding_id"] != hid:
            raise ValueError(f"account_projection_ids.{account}.{cid}: 成本种子绑定了其他持仓")
        if code == "515800" and not old:
            continue
        entry = entries.get(cid, {})
        fields = holding if holding is not None else entry
        identity = policy_id if holding is not None else entry.get("policy_identity")
        baseline = None
        if code != "515800" and (bound or identity is not None and fields.get("framework") is not None):
            baseline = _freeze_v31_policy(profiles, identity, fields, seed_rows.get(cid), book["opened_at"])
        stamp = opening["created_at"] if opening is not None else cost["created_at"]
        hashes = json.loads(opening["evidence_hashes"] if opening is not None else cost["evidence_hashes"])
        if not old and cid.startswith("event:"):
            batch = conn.execute(
                "SELECT b.created_at,b.request FROM account_journal j JOIN account_batches b ON b.id=j.batch_id "
                "LEFT JOIN account_voids v ON v.event_id=j.id WHERE j.account_id=? AND j.business_id=? "
                "AND v.event_id IS NULL", (account, cid.removeprefix("event:"))
            ).fetchone()
            if batch is not None:
                stamp, hashes = batch[0], json.loads(batch[1])["evidence_hashes"]
        initial = _legacy_analysis_tables(conn, hid) if not old else None
        _write_cycle_history(target, book, cid, code, hid, baseline, old, initial, hashes, stamp)


def convert_accounts(source_conn, target_conn):
    """Convert books before copying their journal children. Replay reads the frozen source only."""
    from a_share_research import gate

    binding = _account_binding_v31(source_conn)
    if binding is None:
        return
    profiles = {}
    for identity, raw in source_conn.execute("SELECT identity,parameters FROM policy_v0_profiles"):
        profile = gate.loads_strict(raw)
        if identity != "v0:" + gate.digest(profile) or profile.get("algorithm_version") != 1:
            raise ValueError(f"policy_v0_profiles.{identity}: 参数身份或算法版本无效")
        profiles[identity] = profile

    orphan = source_conn.execute(
        "SELECT h.id FROM account_analysis_history h LEFT JOIN account_position_books p ON p.account_id=h.account_id "
        "WHERE h.account_id!='' AND p.account_id IS NULL LIMIT 1").fetchone()
    if orphan:
        raise ValueError(f"account_analysis_history.{orphan[0]} 缺少周期所属的成本账本")
    bound_account, scope = binding
    for book in source_conn.execute("SELECT * FROM account_books ORDER BY account_id"):
        account = book["account_id"]
        bound = account == bound_account
        fields = {key: book[key] for key in ("account_id", "version", "opened_at", "created_at", "opening_evidence",
                                             "tolerance", "opening", "projection")}
        if bound:
            fields.update(account_scope=scope, is_bound=1)
        target_conn.execute(f"INSERT INTO account_books({','.join(fields)}) VALUES({','.join('?' for _ in fields)})",
                            tuple(fields.values()))
        cost = source_conn.execute("SELECT * FROM account_position_books WHERE account_id=?", (account,)).fetchone()
        opening = source_conn.execute("SELECT * FROM policy_v0_account_openings WHERE account_id=?", (account,)).fetchone()
        if bound and (cost is None or opening is None):
            raise ValueError(f"account_position_books.{account}: 绑定账本须有成本与政策期初")
        if cost is None:
            _ledger_balances(source_conn, book)
            continue
        economic = _v32_cost_book(source_conn, target_conn, book, cost, opening)
        _convert_cycle_histories(source_conn, target_conn, book, cost, opening, profiles, economic, bound=bound)


def _batch_columns(row):
    old = {k: json.loads(row[k]) if row[k] is not None else None for k in
           ("rule", "q20", "q5", "l5", "s10", "sq3", "sl3", "selection", "small_selection")}
    rule = old["rule"]
    large, small = old["selection"] or {}, old["small_selection"] or {}
    ranking = large.get("ranking") or small.get("ranking") or {}
    meta = {}
    frozen_by = large.get("frozen_by") or (old["l5"] or {}).get("frozen_by") or small.get("frozen_by") or (old["sl3"] or {}).get("frozen_by")
    if ranking or frozen_by is not None:
        meta = {"order": ranking.get("order"), "judgment": ranking.get("judgment"), "frozen_by": frozen_by}
    groups = {}
    # S10 was displayed but never tracked by v1.2/v1.3; retain its
    # candidate rows on its SQ3 selection without introducing an extra return.
    mechanical = rule["version"] in ("screen-v1.4", "screen-v1.5", "screen-v1.6")
    annual = rule["version"] == "screen-v1.6"
    for name, candidates, enabled, default in (
        ("Q20", old["q20"], True, 20), ("S10", old["s10"], mechanical, 10)
    ):
        if enabled and candidates is not None:
            groups[name] = dict(codes=[c["code"] for c in candidates], seats=len(candidates) or default,
                                candidates=candidates)
    for name, old_value, enabled, capacity in (
        ("Q5", old["q5"], not annual, rule.get("picks")),
        ("L5", old["l5"], not mechanical, rule.get("picks")),
        ("SQ3", old["sq3"], not annual, rule.get("small", {}).get("picks")),
        ("SL3", old["sl3"], not mechanical, rule.get("small", {}).get("picks")),
    ):
        if enabled and old_value is not None:
            groups[name] = {"codes": old_value["codes"] if isinstance(old_value, dict) else old_value, "seats": capacity}
    if not mechanical and old["s10"] is not None and "SQ3" in groups:
        groups["SQ3"]["candidates"] = old["s10"]
    order = meta.get("order") or []
    if len(order) >= 2:
        half = len(order) // 2
        groups.update(TOP={"codes": order[:half], "seats": half}, BOTTOM={"codes": order[-half:], "seats": half})
    return {"groups": _json(groups), "h1_meta": _json(meta) if meta else None}


def _scan_summary(raw):
    if raw is None:
        return _json({"checks": {}, "checks_succeeded": [], "check_failures": [], "coverage_gaps": [],
                      "failures": [], "closes": {}, "cards": {}, "notify": [], "queued_runs": [], "names": {},
                      "completed_runs": [], "announcements_succeeded": [], "scope": []})
    summary = json.loads(raw)
    changed = False
    for failure in summary.get("check_failures", []):
        if failure.get("report_id") is None:
            code = failure["code"]
            failure["report_id"] = ((summary.get("before", {}).get(code) or {}).get("report_id")
                                    or (summary.get("cards", {}).get(code) or {}).get("report_id"))
            changed = True
    return _json(summary) if changed else raw


def _copy_table(source, target, table, transform=None):
    # table_info intentionally excludes generated columns. Copy each SQLite value
    # directly without deserializing frozen payloads. Bound peak memory to one row.
    cols = [r["name"] for r in target.execute(f'PRAGMA table_info("{table}")')]
    names = ",".join(f'"{c}"' for c in cols)
    marks = ",".join("?" for _ in cols)
    if transform is None:
        rows = source.execute(f'SELECT {names} FROM "{table}" ORDER BY rowid')
    else:
        def mapped():
            for row in source.execute(f'SELECT * FROM "{table}" ORDER BY rowid'):
                extra = transform(row)
                yield tuple(extra[c] if c in extra else row[c] for c in cols)
        rows = mapped()
    target.executemany(f'INSERT INTO "{table}" ({names}) VALUES ({marks})', rows)


def _sequences(source, target):
    old = dict(source.execute("SELECT name,seq FROM sqlite_sequence"))
    for (table,) in target.execute("SELECT name FROM sqlite_schema WHERE type='table' AND sql LIKE '%AUTOINCREMENT%'"):
        seq = max(old.get(table, 0), *(c.execute(f'SELECT coalesce(max(id),0) FROM "{table}"').fetchone()[0]
                                       for c in (source, target)))
        target.execute("DELETE FROM sqlite_sequence WHERE name=?", (table,))
        target.execute("INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)", (table, seq))


def _sidecars(path):
    return [Path(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")]


def _check_target_files(target):
    # Renaming only the database over an existing WAL or a hot rollback journal
    # could attach the old database's committed pages to the replacement.
    if any(p.exists() for p in _sidecars(target)):
        raise ValueError("目标库仍有 SQLite 日志文件，请在停机并完成 checkpoint 后重试")


def _validate(tmp, data_dir, baseline):
    from a_share_research import (batches, capital_scoring, db, hypotheses, integrity, material,
                                  ready_set, report, scans, sources, validation, zones)

    audits = []
    with closing(_readonly(tmp)) as conn:
        _version(conn, 32)
        db.check_ready(conn)
        if [r[0] for r in conn.execute("PRAGMA integrity_check")] != ["ok"]:
            raise ValueError("PRAGMA integrity_check failed")
        fk = conn.execute("PRAGMA foreign_key_check").fetchone()
        if fk:
            raise ValueError(f"foreign_key_check: {fk[0]} row {fk[1]}")
        for row in conn.execute("SELECT id,intent,request FROM runs"):
            try:
                report.stored_run_request(row["intent"], json.loads(row["request"] or "{}"))
            except ValueError as exc:
                raise ValueError(f"runs.{row['id']}: 无法按 {row['intent']} 还原请求") from exc
        if baseline is not None:
            before = json.loads(baseline.read_text(encoding="utf-8"))
            current = _snapshot(conn, tmp, data_dir, _day(before["as_of"]), accounts_baseline_v32, batches, hypotheses,
                                validation, zones, material, sources, scans, ready_set, report, capital_scoring)
            audits = _parity(before, current)
        counts = {t: conn.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in sorted(db.REQUIRED_TABLES)}
    reader = SimpleNamespace(connect=lambda *a, **kw: _readonly(tmp), Row=sqlite3.Row, DatabaseError=sqlite3.DatabaseError)
    with patch.object(integrity, "sqlite3", reader):
        problems, _ = integrity.check(tmp, data_dir / "pdf", data_dir / "account-evidence")
    if problems:
        raise ValueError("integrity.check: " + "；".join(problems))
    return {"schema_version": 32, "counts": counts, "parity": "passed" if baseline else "not_requested", "audit": audits}


def convert(source, target, data_dir, verify_baseline=None, overwrite=False):
    # Serialize cutovers sharing this directory so one retry cannot unlink
    # another writer's temporary database. The lock disappears on process exit.
    parent_fd = os.open(target.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        fcntl.flock(parent_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _convert(source, target, data_dir, verify_baseline, overwrite)
    finally:
        os.close(parent_fd)


def _convert(source, target, data_dir, verify_baseline, overwrite):
    from a_share_research import db, research_queries

    if not source.is_file():
        raise ValueError("source database does not exist")
    if target.exists() and not overwrite:
        raise ValueError("target exists: --overwrite required")
    if shutil.disk_usage(target.parent).free < 3 * source.stat().st_size:
        raise ValueError("insufficient disk space: require three times the source database size")
    tmp = target.with_name(target.name + ".tmp")
    protected = [source, *_sidecars(source), data_dir / "tushare_cache.db", *_sidecars(data_dir / "tushare_cache.db")]
    if verify_baseline:
        protected.append(verify_baseline)
    if any(_overlap(p, protected) for p in [target, tmp, *_sidecars(tmp)]) or _overlap(tmp, [target]):
        raise ValueError("转换路径与只读输入或目标重叠")
    _check_target_files(target)
    with _offline_path(source) as snapshot, closing(_readonly(snapshot)) as src:
        _version(src, 31)
        if src.execute("SELECT 1 FROM api_keys WHERE role='research' AND revoked_at IS NULL LIMIT 1").fetchone():
            raise ValueError("unrevoked research api_keys: 请先撤销旧角色密钥")
        active = src.execute(
            "SELECT v.manifest FROM policy_activations a LEFT JOIN policy_versions v ON v.identity=a.identity "
            "ORDER BY a.id DESC LIMIT 1").fetchone()
        if active and (not active[0] or json.loads(active[0]).get("schema_version") != 4):
            raise ValueError("active policy schema_version must be 4")

        # The cutover is offline and single-writer. Only clean up our private
        # incomplete generation. Never touch any part of an installed target.
        for p in [tmp, *_sidecars(tmp)]:
            p.unlink(missing_ok=True)
        os.close(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        try:
            with closing(sqlite3.connect(tmp)) as out:
                out.row_factory = sqlite3.Row
                out.execute("PRAGMA foreign_keys=OFF")
                out.executescript(db.BASELINE_SCHEMA_V32)
                out.execute("PRAGMA user_version=32")
                with out:
                    batch_ids = [r[0] for r in src.execute("SELECT id FROM batches")]
                    capital_keys = {
                        research_queries.request_key("capital-decision", f"{rec_id}:{code}") for rec_id, code in src.execute(
                            "SELECT r.id, ask.value ->> '$.code' FROM capital_recommendations r, json_each(r.proposal, '$.research') ask")
                    }
                    runs_by_id = {r["id"]: r for r in src.execute(
                        "SELECT id, kind, request_id, company_key, created_at, batch_id, request FROM runs")}
                    _copy_table(src, out, "runs", lambda r: {"intent": _derive_run_intent_v31(
                        r, runs_by_id, capital_keys, batch_ids)})
                    _copy_table(src, out, "scans", lambda r: {"summary": _scan_summary(r["summary"])})
                    _copy_table(src, out, "scheduled_runs", lambda r: {"evaluation_id": None})
                    _copy_table(src, out, "batches", _batch_columns)
                    convert_accounts(src, out)
                    converted = {"runs", "scans", "scheduled_runs", "batches", "account_books",
                                 "account_position_books", "account_analysis_history", "policy_evaluations"}
                    for table in sorted(db.REQUIRED_TABLES - converted):
                        _copy_table(src, out, table)
                    # INSERT triggers rematerialize these two stored columns.
                    # Reject drift instead of silently repairing a frozen input.
                    for table, column in (("reports", "coverage"), ("runs", "replay_of")):
                        sql = f'SELECT id,"{column}" FROM "{table}" ORDER BY id'
                        if any(a != b for a, b in zip(src.execute(sql), out.execute(sql), strict=True)):
                            raise ValueError(f"{table}.{column} changed during copy")
                    _sequences(src, out)
                out.execute("PRAGMA foreign_keys=ON")
                if out.execute("PRAGMA foreign_key_check").fetchone():
                    raise ValueError("foreign_key_check failed after bulk copy")

            result = _validate(tmp, data_dir, verify_baseline)
            with closing(sqlite3.connect(tmp)) as out:
                out.execute("PRAGMA journal_mode=WAL")
                if out.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                    raise ValueError("WAL checkpoint busy")
            _check_target_files(target)
            os.replace(tmp, target)
        finally:
            for p in [tmp, *_sidecars(tmp)]:
                p.unlink(missing_ok=True)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--target", type=Path)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--export-baseline", type=Path)
    modes.add_argument("--verify-baseline", type=Path)
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args(argv)
    if args.export_baseline and (args.target or args.overwrite):
        parser.error("--export-baseline cannot be combined with --target/--overwrite")
    if not args.target and (args.overwrite or not (args.verify_baseline or args.export_baseline)):
        parser.error("--target is required for conversion")
    if not args.data_dir.is_dir():
        parser.error("--data-dir must be an existing directory")
    os.environ["DATA_DIR"] = str(args.data_dir.resolve())
    try:
        if args.export_baseline:
            result = export_baseline(args.source, args.data_dir, args.export_baseline)
        elif args.target:
            result = convert(args.source, args.target, args.data_dir, args.verify_baseline, args.overwrite)
        else:
            with _offline_path(args.source) as snapshot:
                result = _validate(snapshot, args.data_dir, args.verify_baseline)
    except (ValueError, RuntimeError, sqlite3.Error, OSError, KeyError) as exc:
        parser.exit(1, f"cutover: {exc}\n")
    for item in result.get("audit", []):
        print(f"公告引文审计 event_id={item['event_id']} report_id={item['report_id']} 已核实“无法判断”假阳性", file=sys.stderr)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    # The image runs from /app with uv --no-install-project. When this single
    # file is bind-mounted, import the package belonging to the executing image.
    if (Path.cwd() / "a_share_research").is_dir():
        sys.path.insert(0, str(Path.cwd()))
    main()
