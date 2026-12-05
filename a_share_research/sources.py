"""Official disclosures from cninfo and structured financials from TuShare."""

import fcntl
import hashlib
import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import cache
from pathlib import Path

import pandas as pd
from a_share_research.core.providers.tushare_financials import TushareDividendProvider, TushareFinancialProvider
from a_share_research.core.providers.tushare_valuation import TushareValuationProvider

from a_share_research.db import DATA, SHANGHAI
from a_share_research import db, market, stock_codes
from a_share_research.companies import CNINFO, SESSION, SourceError, company

log = logging.getLogger(__name__)
KINDS = {"年度报告": "12-31", "半年度报告": "06-30", "一季度报告": "03-31", "三季度报告": "09-30"}
ANNOUNCEMENT_PAGE_SIZE = 30
# 150 rows hold the busiest 180-day catalog seen (300750: 107); 300 would cost ~71k prompt chars per search.
ANNOUNCEMENT_MAX_PAGES = 5
PERIODIC_CATEGORY = "category_ndbg_szsh;category_bndbg_szsh;category_sjdbg_szsh;category_yjdbg_szsh;"
PERIODIC_SKIP_WORDS = ("摘要", "英文", "English", "取消", "更正公告")
PDF_PATH = re.compile(r"finalpage/\d{4}-\d{2}-\d{2}/\d+\.PDF", re.IGNORECASE)
TITLE_RE = re.compile(r"([0-9]{4})\s*年?\s*(半年度报告|年度报告|第?[一三]季度报告)")

@dataclass
class Document:
    code: str
    name: str
    title: str
    period: str  # e.g. 2025-12-31
    announced: str
    url: str
    sha256: str = ""
    retrieved_at: str = ""
    pages: list[str] = field(default_factory=list, repr=False)  # pdftotext -layout, shown to the model
    raw_pages: list[str] = field(default_factory=list, repr=False)  # -raw keeps table cells contiguous

    def info(self) -> dict:
        """Identity fields stored with evidence; the page texts are kept separately."""
        return {key: getattr(self, key) for key in
                ("code", "name", "title", "period", "announced", "url", "sha256", "retrieved_at")}


SW_LEVELS = ("l1", "l2", "l3")


def peer_members(subject: pd.DataFrame, members: pd.DataFrame, level: str) -> dict:
    """Current SW2021 membership of one company and its industry at `level`, validated at the boundary."""
    row = _membership(subject, level)
    _membership(members, level, single=False)
    if (members[f"{level}_code"] != row[f"{level}_code"]).any():
        raise SourceError("申万行业成分返回了其他行业的公司")
    return {
        "classification": "SW2021", "level": level, "source": "TuShare index_member_all (is_new=Y)",
        "retrieved_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "industry": {lv: row[f"{lv}_name"] for lv in SW_LEVELS},
        "members": sorted(
            # Live membership includes nonstandard identifiers such as T00018.SH that are not listed stocks.
            ({"code": str(m.ts_code)[:6], "name": str(m.name), "l3": str(m.l3_name)}
             for m in members.drop_duplicates("ts_code").itertuples()
             if m.ts_code != row.ts_code and stock_codes.CODE_RE.fullmatch(m.ts_code)),
            key=lambda m: m["code"]),
    }


def _membership(frame, level: str, *, single: bool = True):
    """Check an index_member_all response; with single, return the one company row."""
    if level not in SW_LEVELS:
        raise SourceError(f"申万行业层级须为 {'/'.join(SW_LEVELS)}")
    need = {"ts_code", "name", *(f"{lv}_{k}" for lv in SW_LEVELS for k in ("code", "name"))}
    if not isinstance(frame, pd.DataFrame) or not need <= set(frame.columns):
        raise SourceError("TuShare index_member_all 返回数据缺少必要列")
    if single and len(frame) != 1:
        raise SourceError(f"申万行业成分中该公司记录数为 {len(frame)}，无法确定所属行业")
    return frame.iloc[0] if single else None


def industry_peers(code: str, level: str = "l3") -> dict:
    """Companies in the same current SW2021 industry (TuShare), the screen's own classification."""
    try:
        pro = market.client()
        subject = market.query(pro, "index_member_all", ts_code=stock_codes.to_tushare_stock_code(code), is_new="Y")
        row = _membership(subject, level)
        members = market.query(pro, "index_member_all", **{f"{level}_code": row[f"{level}_code"]}, is_new="Y")
    except SourceError:
        raise
    except Exception as exc:
        raise SourceError(f"TuShare index_member_all: {exc}") from exc
    return peer_members(subject, members, level)


def _query_announcements(code: str, days: int, query: str, category: str, max_pages: int) -> tuple[list[dict], dict]:
    org = company(code)
    end = datetime.now(SHANGHAI).date()
    rows = []
    for page in range(1, max_pages + 1):
        response = SESSION.post(f"{CNINFO}/hisAnnouncement/query", timeout=30, data={
            "stock": f"{stock_codes.normalize_key(code)},{org['orgId']}", "tabName": "fulltext", "pageSize": str(ANNOUNCEMENT_PAGE_SIZE),
            "pageNum": str(page), "column": "", "plate": "", "searchkey": query, "secid": "",
            "category": category,
            "seDate": f"{end - timedelta(days=days)}~{end}", "sortName": "", "sortType": "",
            "isHLtitle": "false",
        })
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or "announcements" not in data:
            raise SourceError("巨潮公告目录返回格式异常")
        rows += data.get("announcements") or []
        if not data.get("hasMore"):
            break
    return rows, {"since": str(end - timedelta(days=days)), "until": str(end), "query": query,
                  "truncated": bool(data.get("hasMore")), "scanned": len(rows)}


def reports(code: str, days: int = 550) -> list[Document]:
    """Periodic reports announced in the last `days`, newest period first, one version per period."""
    rows, _ = _query_announcements(code, days, "", PERIODIC_CATEGORY, 5)
    by_period: dict[str, list[Document]] = {}
    for raw in rows:
        doc = announcement_document(raw, code)
        if doc is None or not doc.period or any(w in doc.title for w in PERIODIC_SKIP_WORDS):
            continue
        by_period.setdefault(doc.period, []).append(doc)
    # A later or explicitly revised version supersedes the original.
    chosen = [
        max(docs, key=lambda d: (d.announced, any(w in d.title for w in ("修订", "更新", "更正后"))))
        for docs in by_period.values()
    ]
    return sorted(chosen, key=lambda d: d.period, reverse=True)


def title_period(title: str) -> str:
    """Report period named by a periodic report title; other announcements have none."""
    match = TITLE_RE.search(title)
    return f"{match[1]}-{KINDS[match[2].removeprefix('第')]}" if match else ""


def announcement_document(raw: dict, code: str) -> Document | None:
    """Keep official company PDFs; an event date is never a financial period."""
    if raw.get("secCode") != stock_codes.normalize_key(code) or not PDF_PATH.fullmatch(raw.get("adjunctUrl", "")):
        return None
    title = re.sub(r"<[^>]+>", "", raw.get("announcementTitle", ""))
    return Document(
        code=stock_codes.to_tushare_stock_code(code), name=raw.get("secName", ""), title=title,
        period=title_period(title),
        announced=datetime.fromtimestamp(raw["announcementTime"] / 1000, SHANGHAI).date().isoformat(),
        url="https://static.cninfo.com.cn/" + raw["adjunctUrl"],
    )


def announcements(code: str, query: str = "", days: int = 180) -> tuple[list[Document], dict]:
    """Search recent official announcements, including forecasts, flash reports and events."""
    if not isinstance(query, str) or len(query) > 40 or type(days) is not int or not 1 <= days <= 550:
        raise ValueError("公告关键词最多 40 字；回看范围为 1–550 天")
    rows, coverage = _query_announcements(code, days, query, "", ANNOUNCEMENT_MAX_PAGES)
    docs = [doc for raw in rows if (doc := announcement_document(raw, code)) is not None]
    return sorted(docs, key=lambda d: d.announced, reverse=True), coverage


def fetch(doc: Document) -> Document:
    """Download the PDF (stored by content hash) and extract per-page text."""
    response = SESSION.get(doc.url, timeout=(10, 120))
    response.raise_for_status()
    payload = response.content
    if not payload.startswith(b"%PDF"):
        raise SourceError(f"{doc.url} is not a PDF")
    doc.sha256 = hashlib.sha256(payload).hexdigest()
    doc.retrieved_at = datetime.now(SHANGHAI).isoformat(timespec="seconds")
    pdf = store_pdf(DATA / "pdf", payload, doc.sha256)
    doc.pages = _pages(pdf, doc.sha256, "-layout")
    doc.raw_pages = _pages(pdf, doc.sha256, "-raw")
    if len(doc.raw_pages) != len(doc.pages):
        raise SourceError(f"{doc.url}: page count differs between text extractions")
    return doc


def store_pdf(directory: Path, payload: bytes, sha: str) -> Path:
    """Keep the downloaded bytes at <sha>.pdf; a stored copy that no longer matches is replaced."""
    pdf = directory / f"{sha}.pdf"
    if pdf.exists():
        if hashlib.sha256(pdf.read_bytes()).hexdigest() == sha:
            return pdf
        log.warning("stored %s no longer matches its hash; replacing it with the fresh download", pdf.name)
    directory.mkdir(parents=True, exist_ok=True)
    _write_atomic(pdf, payload)
    return pdf


@cache
def extractor() -> str:
    """Bind page caches to both the extractor and its CJK mapping package."""
    out = subprocess.run(["pdftotext", "-v"], capture_output=True, text=True, check=True, timeout=10)
    try:
        package = subprocess.run(["dpkg-query", "-W", "-f=${Version}", "poppler-data"],
                                 capture_output=True, text=True, check=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SourceError("无法确认 poppler-data 版本；请安装 poppler-data，缺少该包会导致 PDF 中文静默丢失") from exc
    if not package.stdout.strip():
        raise SourceError("缺少 poppler-data 版本；请安装 poppler-data，避免 PDF 中文静默丢失")
    return f"{(out.stderr or out.stdout).splitlines()[0].strip()}; poppler-data {package.stdout.strip()}"


def _pages(pdf: Path, sha: str, mode: str) -> list[str]:
    """Per-page text of a PDF the caller has verified to hash to sha."""
    cache = pdf.with_suffix(f".{mode.lstrip('-')}.json")
    identity = {"pdf_sha256": sha, "extractor": extractor(), "mode": mode}
    pages = _read_cached_pages(cache, identity)
    if pages is not None:
        return pages
    db.DATA.mkdir(parents=True, exist_ok=True)
    with open(db.DATA / ".pdf-extract.lock", "a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        pages = _read_cached_pages(cache, identity)
        if pages is not None:
            return pages
        if cache.exists():
            log.warning("re-extracting %s: cached text is damaged or from another PDF/extractor", cache.name)
        text = subprocess.run(
            ["pdftotext", mode, "-enc", "UTF-8", str(pdf), "-"],
            capture_output=True, text=True, check=True, timeout=120,
        ).stdout
        pages = text.split("\f")[:-1] if text.endswith("\f") else text.split("\f")
        saved = identity | {"pages_sha256": _pages_hash(pages), "pages": pages}
        _write_atomic(cache, json.dumps(saved, ensure_ascii=False).encode())
        return pages


def _read_cached_pages(cache: Path, identity: dict) -> list[str] | None:
    try:
        saved = json.loads(cache.read_text(encoding="utf-8"))
    except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if (isinstance(saved, dict) and isinstance(saved.get("pages"), list)
            and all(saved.get(key) == value for key, value in identity.items())
            and saved.get("pages_sha256") == _pages_hash(saved["pages"])):
        return saved["pages"]
    return None


def _pages_hash(pages: list) -> str:
    return hashlib.sha256(json.dumps(pages, ensure_ascii=False).encode()).hexdigest()


def _write_atomic(path: Path, payload: bytes) -> None:
    # A crash mid-write must not leave a truncated PDF or cache under the final name.
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(payload)
    os.replace(tmp, path)


def _frame(provider, fetch, *args, **kwargs) -> pd.DataFrame:
    result = fetch(*args, **kwargs)
    if result.value is None:
        # Chained so research can name a typed upstream failure such as TuShare's HTTP 502.
        raise SourceError(f"{result.source}: {result.error_code} {result.error_message}") from provider.last_error
    return result.value


def financials(code: str, years: int = 7) -> dict[str, pd.DataFrame]:
    """Three statements and indicators for recent periods (TuShare)."""
    start = date(datetime.now(SHANGHAI).year - years, 1, 1).isoformat()
    provider = TushareFinancialProvider()
    indicator = _frame(provider, provider.fetch_indicator_history, code, start_date=start)
    if "profit_dedt" not in indicator.columns:
        raise SourceError("TuShare fina_indicator: 返回数据缺少必要列 profit_dedt")
    return {
        "income": _frame(provider, provider.fetch_income_history, code, start_date=start),
        "cashflow": _frame(provider, provider.fetch_cashflow_history, code, start_date=start),
        "balance": _frame(provider, provider.fetch_balance_history, code, start_date=start),
        # The same indicator rows, projected to the columns the deducted-profit series has always stored.
        "deducted": indicator[["ts_code", "ann_date", "end_date", "update_flag", "profit_dedt"]].copy(),
        "indicator": indicator,
    }


def region_mix(code: str, years: int = 4) -> pd.DataFrame:
    """Main-business revenue by region (TuShare fina_mainbz type D); an empty frame means none recorded."""
    start = date(datetime.now(SHANGHAI).year - years, 1, 1).isoformat()
    provider = TushareFinancialProvider()
    return _frame(provider, provider.fetch_region_mix_history, code, start_date=start)


def ownership(code: str) -> dict | None:
    """Actual controller and its enterprise type as TuShare stock_basic registers them today."""
    frame = market.query(market.client(), "stock_basic", ts_code=stock_codes.to_tushare_stock_code(code),
                         fields="ts_code,act_name,act_ent_type")
    if not {"act_name", "act_ent_type"} <= set(frame.columns) or len(frame) != 1:
        raise SourceError("TuShare stock_basic 未返回唯一的实控人记录")
    row = frame.iloc[0]
    kind = row["act_ent_type"] if pd.notna(row["act_ent_type"]) and str(row["act_ent_type"]).strip() else None
    if kind is None:
        return None
    name = row["act_name"] if pd.notna(row["act_name"]) and str(row["act_name"]).strip() else None
    return {"controller": name, "type": str(kind).strip(), "source": {"provider": "TuShare", "api": "stock_basic",
                                                                     "fields": ["act_name", "act_ent_type"]}}


DIVIDEND_COLUMNS = {"div_proc", "end_date", "ex_date", "cash_div_tax", "stk_div"}


def dividends(code: str) -> pd.DataFrame:
    """All TuShare dividend records (plans and implementations); an empty frame means none recorded."""
    provider = TushareDividendProvider()
    frame = _frame(provider, provider.fetch_dividend_history, code)
    if not frame.empty and (missing := DIVIDEND_COLUMNS - set(frame.columns)):
        raise SourceError(f"TuShare dividend: 返回数据缺少必要列 {'、'.join(sorted(missing))}")
    return frame


def earnings_estimates(code: str, period: str) -> dict[str, list[dict]]:
    """Raw TuShare forecast and express rows of one period, with the income rows that fix the revenue basis."""
    pro = market.client()
    ts_code = stock_codes.to_tushare_stock_code(code)

    def rows(api: str, **params) -> list[dict]:
        frame = market.query(pro, api, ts_code=ts_code, **params)
        return frame.astype(object).where(frame.notna(), None).to_dict(orient="records")

    result = {api: rows(api, period=period.replace("-", "")) for api in ("forecast", "express")}
    result["income"] = []
    if result["express"]:
        # An absent target statement leaves the latest disclosed basis as a dated reference only.
        result["income"] = rows("income", period=period.replace("-", ""), report_type="1") or rows("income", report_type="1")
    return result


def valuation(code: str) -> dict:
    """Latest daily_basic row: close, PE(TTM), PB, dividend yield, market cap."""
    end = datetime.now(SHANGHAI).date()
    provider = TushareValuationProvider(query_cache=market.cached_query)
    frame = _frame(provider, provider.fetch_valuation_history,
                   code, start_date=(end - timedelta(days=14)).isoformat(), end_date=end.isoformat())
    if frame.empty:
        raise SourceError(f"no valuation rows for {code}")
    return frame.sort_values("trade_date").iloc[-1].to_dict()


def valuation_with_history(code: str) -> tuple[dict, pd.DataFrame]:
    """Fetch once for the latest valuation and the five-year PE reference."""
    end = datetime.now(SHANGHAI).date()
    provider = TushareValuationProvider(query_cache=market.cached_query)
    # Include the days before today's five-year boundary when the latest close is older.
    frame = _frame(provider, provider.fetch_valuation_history, code,
                   start_date=str(end - timedelta(days=5 * 366 + 14)), end_date=str(end))
    recent = frame.loc[pd.to_datetime(frame["trade_date"]).dt.date >= end - timedelta(days=14)]
    if recent.empty:
        raise SourceError(f"no valuation rows for {code}")
    return recent.sort_values("trade_date").iloc[-1].to_dict(), frame


def pe_quantiles(frame: pd.DataFrame, code: str, market_date: str) -> dict:
    """Five-year positive daily PE observations, with linear sample quantiles."""
    required = {"ts_code", "trade_date", "pe_ttm"}
    if not isinstance(frame, pd.DataFrame) or not required <= set(frame.columns):
        raise SourceError("TuShare daily_basic 估值历史缺少 ts_code、trade_date 或 pe_ttm")
    if not frame["ts_code"].eq(stock_codes.to_tushare_stock_code(code)).all():
        raise SourceError("TuShare daily_basic 估值历史含其他公司，无法作为本公司 PE 参照")
    end = date.fromisoformat(market_date)
    start = end.replace(year=end.year - 5, day=min(end.day, 28)) if end.month == 2 and end.day == 29 else end.replace(year=end.year - 5)
    dates = pd.to_datetime(frame["trade_date"], errors="raise").dt.date
    selected = frame.loc[(dates >= start) & (dates <= end)].copy()
    # One observation per trading day; duplicated rows must not inflate coverage.
    selected = selected.drop_duplicates("trade_date")
    values = pd.to_numeric(selected["pe_ttm"], errors="raise")
    values = values[values.notna() & (values > 0) & (values < float("inf"))]
    if len(values) < 250:
        raise SourceError(f"近 5 年正值 PE TTM 仅 {len(values)} 个交易日，少于 250 个，未提供历史 PE 分位参照")
    return {**{f"p{p}": float(values.quantile(p / 100, interpolation="linear")) for p in (30, 50, 70)},
            "n": len(values), "source": {"provider": "TuShare daily_basic.pe_ttm", "code": code,
            "start_date": str(start), "end_date": market_date, "samples": len(values),
            "method": "positive daily observations; linear quantile"}}


def report_rc_window(as_of: str, *, days: int = 90, code: str | None = None,
                     max_calls: int | None = None, include_rows: bool = True) -> dict:
    """Read daily market-wide reports within the shared daily budget."""
    cutoff = date.fromisoformat(as_of)
    end = min(cutoff, datetime.now(SHANGHAI).date() - timedelta(days=1))
    start = cutoff - timedelta(days=days)
    result = {"rows": [], "trading_days": 0, "covered_days": 0, "missing_days": [], "empty_days": [], "truncated_days": []}
    used_before = market.report_rc_status()["used"]

    def failure(exc):
        reason = market.redact_error(exc)
        result["reason"] = f"TuShare report_rc: {reason}"
        log.warning("report_rc window %s: %s", as_of, reason)

    try:
        calendar_params = {"exchange": "SSE", "is_open": "1", "start_date": start.strftime("%Y%m%d"),
                           "end_date": end.strftime("%Y%m%d")}
        pro = None
        if start > end:
            trading_days = []
        else:
            pro = market.client()
            trading_days = sorted(set(market.trade_days(
                pro, calendar_params["start_date"], calendar_params["end_date"])), reverse=True)
    except Exception as exc:
        failure(exc)
        return result
    result["trading_days"] = len(trading_days)
    stopped = False
    calls = 0
    for day in trading_days:
        params = {"start_date": day, "end_date": day}
        try:
            frame = market.cached_response("report_rc", params)
            if frame is None:
                if stopped or (max_calls is not None and calls >= max_calls):
                    result["missing_days"].append(day)
                    continue
                calls += 1
                frame = market.query(pro, "report_rc", **params)
            if include_rows:
                result["rows"].extend(market.report_rc_rows(frame, day, code))
            else:
                market.validate_report_rc_day(frame, day)
            result["covered_days"] += 1
            if frame.empty:
                result["empty_days"].append(day)
            if len(frame) >= market.REPORT_RC_ROW_CAP:
                result["truncated_days"].append(day)
        except Exception as exc:
            if isinstance(exc, (market.ReportRCBudgetExhausted, market.ReportRCCoolingDown)):
                result["reason"] = str(exc)
            else:
                failure(exc)
            result["missing_days"].append(day)
            # Never retry the next missing day after an upstream failure.
            stopped = True
    pacing = market.report_rc_status()
    result["upstream_attempts"] = max(0, pacing["used"] - used_before)
    result["retry_at"] = pacing["retry_at"]
    return result
