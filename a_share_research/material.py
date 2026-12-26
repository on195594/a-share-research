"""Research material: TuShare tables, the annual report's MD&A pages and the persisted snapshot."""

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import NamedTuple

import pandas as pd

from a_share_research import base_rates, db, evidence, gate, sources
from a_share_research.disclosure_checks import IDENTITY_CONFLICT_REASON
from a_share_research.formats import render_format
from a_share_research.report import RunRequest, UserQuestionRun
from a_share_research.sources import Document

# (id, label, unit, statement, column, divisor)
METRICS = [
    ("revenue", "营业总收入", "亿元", "income", "total_revenue", 1e8),
    ("net_profit", "归母净利润", "亿元", "income", "n_income_attr_p", 1e8),
    ("op_cash", "经营活动现金流净额", "亿元", "cashflow", "n_cashflow_act", 1e8),
    ("revenue_yoy", "营业收入同比", "%", "indicator", "or_yoy", 1),
    ("profit_yoy", "归母净利同比", "%", "indicator", "netprofit_yoy", 1),
    ("core_profit_yoy", "扣非净利同比", "%", "indicator", "dt_netprofit_yoy", 1),
    ("gross_margin", "毛利率", "%", "indicator", "grossprofit_margin", 1),
    ("roe", "加权ROE", "%", "indicator", "roe_waa", 1),
    ("debt_ratio", "资产负债率", "%", "indicator", "debt_to_assets", 1),
    ("core_profit", "扣非归母净利润", "亿元", "deducted", "profit_dedt", 1e8),
    ("capex", "购建长期资产支付的现金", "亿元", "cashflow", "c_pay_acq_const_fiolta", 1e8),
    ("fcf", "经营现金流减购建长期资产现金", "亿元", "cashflow", "fcf", 1e8),
    ("cash", "货币资金", "亿元", "balance", "money_cap", 1e8),
    ("interest_debt", "四项债务合计（短借、一年内到期非流动负债、长借、债券；数据源空白项按无余额计）", "亿元", "balance", "interest_debt", 1e8),
    ("receivables", "应收票据及应收账款", "亿元", "balance", "accounts_receiv_bill", 1e8),
    ("inventory", "存货", "亿元", "balance", "inventories", 1e8),
    ("contract_liab", "合同负债", "亿元", "balance", "contract_liab", 1e8),
    ("goodwill", "商誉", "亿元", "balance", "goodwill", 1e8),
    ("equity_parent", "归属于母公司股东权益", "亿元", "balance", "total_hldr_eqy_exc_min_int", 1e8),
    ("bps", "每股净资产（各期期末股本口径，送转前后不可直接比较）", "元", "indicator", "bps", 1),
    ("total_share", "期末总股本", "亿股", "balance", "total_share", 1e8),
    ("rd_exp", "研发费用（利润表费用化部分）", "亿元", "income", "rd_exp", 1e8),
    ("rd_capitalized", "开发支出（资产负债表上资本化、尚未转入无形资产的研发余额）", "亿元", "balance", "r_and_d", 1e8),
    ("other_income", "其他收益（主要为与日常活动相关的政府补助）", "亿元", "income", "oth_income", 1e8),
    ("asset_impairment", "资产减值损失（负数为损失）", "亿元", "income", "assets_impair_loss", 1e8),
    ("credit_impairment", "信用减值损失（负数为损失）", "亿元", "income", "credit_impa_loss", 1e8),
    ("interest_expense", "财务费用中的利息费用", "亿元", "income", "fin_exp_int_exp", 1e8),
    ("interest_income", "财务费用中的利息收入", "亿元", "income", "fin_exp_int_inc", 1e8),
    ("fin_exp_other", "财务费用中利息以外部分（财务费用 − 利息费用 + 利息收入；主要为汇兑净损益与手续费，正数为费用或汇兑损失）",
     "亿元", "income", "fin_exp_other", 1e8),
]
MARKET = [
    ("close", "收盘价", "元", 1),
    ("pe_ttm", "市盈率TTM", "倍", 1),
    ("pb", "市净率", "倍", 1),
    ("dv_ttm", "股息率TTM", "%", 1),
    ("total_mv", "总市值", "亿元", 1e4),  # TuShare reports 万元
]
# M.pb and M.dv_ttm carry a basis_meta the program recomputes from table rows; formats/market_basis.j2 words it.
# TuShare PB equals close / fina_indicator BPS or market cap / parent equity of one period at 4 decimals
# (42 of 42 companies on 2026-11-27; 34 match both, 7 only per share, 300475 only in aggregate).
PB_MATCH = Decimal("0.001")
# Relative gap beyond which market cap / parent equity is not the same ratio as close / BPS (share bases differ).
PB_AGGREGATE_GAP = Decimal("0.01")
# Same-definition recomputations of dv_ttm stayed within 0.8% (38 of 42 companies, 2026-11-27); the
# rest count dividends by report period or another share base, which the basis note names.
DIVIDEND_MATCH = Decimal("0.01")
# disclosure_checks metric -> (label, TuShare column per estimate source)
ESTIMATE_METRICS = {
    "T.net_profit": ("归母净利润", {"forecast": ("net_profit_min", "net_profit_max"), "express": ("n_income",)}),
    "T.revenue": ("营业收入", {"express": ("revenue",)}),
}


class ScopeError(Exception):
    pass


class ResearchError(Exception):
    pass


@dataclass
class Material:
    code: str
    name: str
    doc: Document
    pages: dict[int, str]  # MD&A pages of the annual report, 1-based page numbers
    raw_pages: dict[int, str]  # same pages in content-stream order, only for quote matching
    table: list[dict]
    market_date: str
    extra: dict = field(default_factory=dict)
    # Loaded from runs on both start and resume. Neither the request nor instructions are evidence.
    request: RunRequest | None = None

    @property
    def question(self) -> str:
        return self.request.question if isinstance(self.request, UserQuestionRun) else ""

    def replay_start(self) -> dict:
        """Mark append-only prefixes and the D0 pages held before workspace preload."""
        catalog = self.extra.get("catalog", {})
        start = {"rows": len(self.table), "gaps": len(self.extra.get("gaps", [])), "catalog": list(catalog),
                 "pages": list(self.pages), "raw_pages": list(self.raw_pages)}
        # A corrupted but in-range count or a reassigned source must not admit later evidence.
        identities = [(doc.get("url"), doc.get("sha256")) for doc in catalog.values()]
        events = [(event["id"], event["source"]) for event in self.extra.get("events", [])]
        start["sha256"] = gate.digest([start, identities, events])
        return start

    def snapshot(self) -> dict:
        data = {
            "code": self.code, "name": self.name,
            "doc": self.doc.info(),
            "pages": self.pages, "raw_pages": self.raw_pages,
            "table": self.table, "market_date": self.market_date,
        }
        if self.extra:
            data["extra"] = self.extra
        return {"version": 2 if self.extra else 1, "data": data}

    def source_registry(self) -> dict:
        return evidence.source_registry(self.doc.info(), self.pages, self.raw_pages,
                                        self.extra.get("sources"), self.extra.get("catalog"))

    @classmethod
    def from_snapshot(cls, snapshot: dict) -> "Material":
        """Restore the held evidence. JSON object keys are strings, document page numbers are integers."""
        if snapshot.get("version") not in (1, 2):
            raise ResearchError("不支持的材料快照版本")
        data = snapshot["data"]
        for item in (data, *data.get("extra", {}).get("sources", {}).values()):
            for key in ("pages", "raw_pages"):
                if key in item:
                    item[key] = {int(n): text for n, text in item[key].items()}
        return cls(code=data["code"], name=data["name"], doc=Document(**data["doc"]),
                   pages=data["pages"], raw_pages=data["raw_pages"], table=data["table"],
                   market_date=data["market_date"], extra=data.get("extra", {}))


def holdings_projection(snapshot: dict | None) -> dict | None:
    """The active theses are hypotheses to check. The ledger remains on the host."""
    if not snapshot:
        return None
    view = {k: snapshot[k] for k in ("status", "reason") if snapshot.get(k) is not None}
    if position := snapshot.get("position"):
        view["theses"] = [{k: thesis[k] for k in ("l1", "l2")} for thesis in position["theses"]]
    return {"status": snapshot["status"], "facts": json.dumps(view, ensure_ascii=False)}


def _latest_rows(frame: pd.DataFrame, *, consolidated: bool) -> pd.DataFrame:
    frame = frame.copy()
    if consolidated:
        frame = frame[frame["report_type"].astype(str) == "1"]  # consolidated statements
    frame["end_date"] = frame["end_date"].astype(str)
    order = [c for c in ("ann_date", "f_ann_date", "update_flag") if c in frame]
    return frame.sort_values(order, na_position="first").groupby("end_date").tail(1).set_index("end_date")


def latest_statements(fin):
    # Indicators have no report_type; the provider keeps that common column null.
    return {name: _latest_rows(frame, consolidated=name in ("income", "cashflow", "balance"))
            for name, frame in fin.items()}


def _correction_dates(frame: pd.DataFrame) -> dict[str, set[str]]:
    """The days each financial year was corrected, for statement rows indexed by period."""
    corrections: dict[str, set[str]] = {}
    for period, row in frame.iterrows():
        announced, actual = row.get("ann_date"), row.get("f_ann_date")
        if pd.notna(announced) and pd.notna(actual) and str(actual) > str(announced):
            corrections.setdefault(period[:4], set()).add(str(actual))
    return corrections


def _unreconciled_periods(frame: pd.DataFrame) -> dict[str, str]:
    """A later correction in the same financial year makes older versions uncertain, not zero."""
    corrections = {year: max(days) for year, days in _correction_dates(frame).items()}
    return {period: corrections[period[:4]] for period, row in frame.iterrows()
            if period[:4] in corrections and
            (str(row["f_ann_date"]) if pd.notna(row.get("f_ann_date")) else str(row.get("ann_date", "")))
            < corrections[period[:4]]}


def _statement_row(frame, period):
    return frame.loc[period] if period in frame.index else {}


def _financial_value(row, column: str) -> Decimal | None:
    raw = row.get(column)
    return Decimal(str(raw)) if raw is not None and pd.notna(raw) else None


def _financial_metric(row, key: str, column: str) -> tuple[Decimal | None, list[tuple[str, int]]]:
    columns = [(column, 1)]
    if key == "fcf":
        columns = [("n_cashflow_act", 1), ("c_pay_acq_const_fiolta", -1)]
    elif key == "interest_debt":
        columns = [(c, 1) for c in ("st_borr", "non_cur_liab_due_1y", "lt_borr", "bond_payable")]
    elif key == "fin_exp_other":
        # All three lines must be disclosed: a blank interest line would pass interest off as exchange loss.
        columns = [("fin_exp", 1), ("fin_exp_int_exp", -1), ("fin_exp_int_inc", 1)]
    elif key == "receivables" and _financial_value(row, column) is None:
        columns = [("notes_receiv", 1), ("accounts_receiv", 1)]
    amounts = [(v, weight) for field, weight in columns if (v := _financial_value(row, field)) is not None]
    # A blank debt item means no balance. All other metrics need every component.
    if not amounts or (key != "interest_debt" and len(amounts) != len(columns)):
        return None, columns
    return sum(v * weight for v, weight in amounts), columns


SHARE_COUNT_RANGE = (Decimal("0.5"), Decimal("2"))


def _share_count_mismatches(statements: dict[str, pd.DataFrame], shares: dict[str, str]) -> list[str]:
    """Periods whose balance-sheet share count disagrees with equity ÷ BPS beyond SHARE_COUNT_RANGE.

    TuShare first-release rows for companies with a 0.1-yuan par value (601899) carry share capital in
    yuan, 1/10 of the count, until update_flag=1 replaces them. Preferred shares or perpetual bonds move
    the ratio by far less than the range.
    """
    balance, indicator = statements.get("balance", pd.DataFrame()), statements.get("indicator", pd.DataFrame())
    out = []
    for period, count in shares.items():
        equity = _financial_value(_statement_row(balance, period), "total_hldr_eqy_exc_min_int")
        bps = _financial_value(_statement_row(indicator, period), "bps")
        if equity and bps and equity > 0 and bps > 0:
            ratio = Decimal(count) * Decimal("1e8") / (equity / bps)
            if not SHARE_COUNT_RANGE[0] <= ratio <= SHARE_COUNT_RANGE[1]:
                out.append(period)
    return out


def pb_basis(market: dict, statements: dict[str, pd.DataFrame], latest: str) -> dict:
    """Which period's book value reproduces the source PB, and whether the two share bases disagree."""
    basis = {"ratio": "pb", "latest_period": latest, "matched_period": None, "matched_by": None,
             "aggregate_differs": False}
    pb = Decimal(str(market["pb"]))
    candidates = {"bps": Decimal(str(market["close"]))}
    if pd.notna(market.get("total_mv")):
        candidates["equity"] = Decimal(str(market["total_mv"])) * 10000  # 万元
    columns = {"bps": ("indicator", "bps"), "equity": ("balance", "total_hldr_eqy_exc_min_int")}

    def ratio(by: str, period: str) -> Decimal | None:
        frame = statements.get(columns[by][0], pd.DataFrame())
        book = _financial_value(_statement_row(frame, period), columns[by][1])
        return candidates[by] / book if by in candidates and book and book > 0 else None

    periods = sorted({p for name in ("indicator", "balance") for p in statements.get(name, pd.DataFrame()).index
                      if p <= latest}, reverse=True)[:4]
    for period in periods:
        if by := next((b for b in ("bps", "equity") if (r := ratio(b, period)) is not None
                       and abs(r - pb) <= pb * PB_MATCH), None):
            basis.update(matched_period=period, matched_by=by)
            break
    if basis["matched_period"] == latest and None not in (per_share := ratio("bps", latest), aggregate := ratio("equity", latest)):
        basis["aggregate_differs"] = abs(aggregate - per_share) > per_share * PB_AGGREGATE_GAP
    return basis


def dividend_ttm(dividends: pd.DataFrame, trade_date: str) -> dict:
    """Implemented cash dividends per share with ex-dates in the 12 months to `trade_date`.

    Amounts are restated to the current share base: a bonus or transfer issue on or after an ex-date
    divides that dividend. TuShare repeats one implementation under several announcements or report
    periods, so one ex-date counts once; conflicting amounts on one ex-date are reported, not summed.
    """
    end = pd.Timestamp(trade_date)
    start, last = (end - pd.DateOffset(years=1)).date().isoformat(), end.date().isoformat()
    implemented = dividends[(dividends["div_proc"] == "实施") & dividends["ex_date"].notna()] if not dividends.empty else dividends
    events = {}
    for row in implemented.itertuples():
        ex = pd.Timestamp(row.ex_date).date().isoformat()
        if not start < ex <= last:
            continue  # Older conflicts (600989 in 2024) do not touch this window.
        cash = Decimal("0") if pd.isna(row.cash_div_tax) else Decimal(str(row.cash_div_tax))
        shares = Decimal("0") if pd.isna(row.stk_div) else Decimal(str(row.stk_div))
        event = {"ex_date": ex, "period": pd.Timestamp(row.end_date).date().isoformat(), "cash": cash, "shares": shares, "periods": set()}
        if ex in events and (events[ex]["cash"], events[ex]["shares"]) != (cash, shares):
            return {"conflict": ex}
        events.setdefault(ex, event)["periods"].add(event["period"])
    window = [e for e in sorted(events.values(), key=lambda e: e["ex_date"]) if e["cash"] > 0]
    total = Decimal("0")
    for event in window:
        factor = Decimal("1")
        for later in events.values():
            if later["ex_date"] >= event["ex_date"]:
                factor *= 1 + later["shares"]
        event["restated"] = event["cash"] / factor
        total += event["restated"]
    return {"value": total, "events": window}


def dividend_row(ttm: dict, trade_date: str) -> dict:
    """Citable M.dps_ttm row; the note lists each counted ex-date so the model can match announcements."""
    parts = [f"除权日 {e['ex_date']} 每股 {e['cash'].normalize():f} 元（{e['period']} 期"
             + (f"，其后送转折算为 {e['restated'].quantize(Decimal('0.0001')).normalize():f} 元" if e["restated"] != e["cash"] else "")
             + "）" for e in ttm["events"]]
    row = _table_row("M.dps_ttm", "近 12 个月已实施每股现金分红（税前，按除权日计，折算到当前股本）", "元", {trade_date: ttm["value"]})
    return row | {"note": "；".join(parts) or "近 12 个月没有已实施的现金分红记录"}


def paid_dividend_row(ttm: dict, year: int, trade_date: str) -> dict | None:
    """What the first forecast year has already paid out: a buyer at today's price no longer receives it.
    Nothing when the source files one payout under two fiscal years (601918), as neither can be ruled out."""
    if any(len(years := {period[:4] for period in e["periods"]}) > 1 and str(year) in years for e in ttm["events"]):
        return None
    paid = sum((e["restated"] for e in ttm["events"] if e["period"].startswith(str(year))), Decimal("0"))
    return _table_row("M.dps_paid", f"{year} 年度利润已除权的每股现金分红（税前，现在买入收不到）", "元", {trade_date: paid})


def _table_row(key, label, unit, values):
    """Keep display and exact strings derived from the same period-indexed measurements."""
    return {"id": key, "label": label, "unit": unit, "values": {p: f"{v:.2f}" for p, v in values.items()},
            "exact_values": {p: str(v) for p, v in values.items()}}


def financial_table(fin: dict[str, pd.DataFrame], market: dict, dividends: pd.DataFrame | None = None) -> list[dict]:
    """Statement rows, then market rows when `market` is given; `dividends` adds the dividend anchor."""
    statements = latest_statements(fin)
    ends = sorted(statements["income"].index)
    annual = [e for e in ends if e.endswith("12-31")][-3:]
    latest = ends[-1]
    current = [p for p in ends if p[:4] == latest[:4]]
    prior = [f"{int(p[:4]) - 1}{p[4:]}" for p in current]
    periods = sorted(set(annual + current + [p for p in prior if p in ends]))
    table = []
    for key, label, unit, statement, column, divisor in METRICS:
        frame = statements.get(statement, pd.DataFrame())
        uncertain = _unreconciled_periods(frame) if statement in ("income", "cashflow") else {}
        measurements = {}
        for p in periods:
            raw, _ = _financial_metric(_statement_row(frame, p), key, column)
            if raw is not None and p not in uncertain:
                measurements[p] = raw / Decimal(str(divisor))
        row = _table_row(f"T.{key}", label, unit, measurements)
        if unavailable := {p: f"同年{'利润表' if statement == 'income' else '现金流量表'}于 {uncertain[p]} 有更正，"
                              "本期未见同步版本，暂不作为可比数值。"
                           for p in periods if p in uncertain}:
            row["unavailable"] = unavailable
        if key == "total_share":
            for p in _share_count_mismatches(statements, row["exact_values"]):
                del row["values"][p], row["exact_values"][p]
                row.setdefault("unavailable", {})[p] = "期末总股本与归母权益 ÷ 每股净资产相差一倍以上，数据源版本有误。"
        table.append(row)
    table.extend(quarter_rows(table))
    table.extend(capital_return_rows(statements, periods, annual))
    ttm = dividend_ttm(dividends, str(market["trade_date"])) if market and dividends is not None else None
    for key, label, unit, divisor in MARKET:
        if pd.notna(market.get(key)):
            value = Decimal(str(market[key])) / Decimal(str(divisor))
            row = _table_row(f"M.{key}", label, unit, {market["trade_date"]: value})
            if key == "pb":
                row["basis_meta"] = pb_basis(market, statements, latest)
            elif key == "dv_ttm":
                row["basis_meta"] = {"ratio": key, "latest_period": latest, "dividends": dividend_status(ttm, market)}
            table.append(row)
    # A one-off loss blanks the source's own multiple exactly when this one is worth having.
    if market and "indicator" in fin and (core := core_pe_row(market, fin["indicator"], fin["income"])):
        table.append(core)
    if ttm and "value" in ttm:
        table.append(dividend_row(ttm, str(market["trade_date"])))
        if annual and (paid := paid_dividend_row(ttm, int(annual[-1][:4]) + 1, str(market["trade_date"]))):
            table.append(paid)
    return table


QUARTERLY = ("revenue", "net_profit", "core_profit", "op_cash")


def quarter_rows(table: list[dict]) -> list[dict]:
    """Single-quarter flows (cumulative minus the previous quarter's cumulative) for the main flow rows.

    Reviewers kept asking for these differences; computing them here spares a calculate call each and
    lets the gate check them like any table value."""
    quarters = ("03-31", "06-30", "09-30", "12-31")
    rows = []
    for row in table:
        key = row["id"].removeprefix("T.")
        if key not in QUARTERLY:
            continue
        exact = {p: Decimal(v) for p, v in row["exact_values"].items()}
        values = {}
        for p, value in exact.items():
            index = quarters.index(p[5:])
            if index == 0:
                values[p] = value
            elif (previous := f"{p[:4]}-{quarters[index - 1]}") in exact:
                values[p] = value - exact[previous]
        rows.append(_table_row(f"T.{key}_q", f"{row['label']}（单季，本期累计减上季累计）", row["unit"], values))
    return rows


def capital_return_rows(statements: dict[str, pd.DataFrame], periods: list[str], annual: list[str]) -> list[dict]:
    """T.ebit, T.minority_equity, T.invested_capital and the annual after-tax T.roic.

    Capital is counted from the financing side (equity incl. minority + four debt items − cash), so the
    operating profit excludes interest income as well as interest expense. Tax is the year's effective
    rate applied to EBIT, which keeps the debt tax shield out of the numerator (method card, 11-14).
    """
    income, balance = statements.get("income", pd.DataFrame()), statements.get("balance", pd.DataFrame())
    uncertain = _unreconciled_periods(income)

    def ebit(period):
        row = _statement_row(income, period)
        profit = _financial_value(row, "total_profit") if period not in uncertain else None
        if profit is None:
            return None
        # A blank interest line has no amount, as with the debt items (TuShare leaves it null when nil).
        return profit + (_financial_value(row, "fin_exp_int_exp") or 0) - (_financial_value(row, "fin_exp_int_inc") or 0)

    def minority(period):
        return _financial_value(_statement_row(balance, period), "minority_int")

    def invested(period):
        row = _statement_row(balance, period)
        equity, cash = _financial_value(row, "total_hldr_eqy_exc_min_int"), _financial_value(row, "money_cap")
        debt, _ = _financial_metric(row, "interest_debt", "interest_debt")
        if None in (equity, cash, debt):
            return None
        return equity + (minority(period) or 0) + debt - cash

    def roic(period):
        operating, base = ebit(period), invested(f"{int(period[:4]) - 1}-12-31")
        row = _statement_row(income, period)
        profit, tax = _financial_value(row, "total_profit"), _financial_value(row, "income_tax")
        if None in (operating, base, profit, tax) or profit <= 0 or base <= 0:
            return None
        return operating * (1 - tax / profit) / base * 100

    specs = [
        ("ebit", "息税前利润（利润总额 + 利息费用 − 利息收入，含投资收益与营业外收支；利息空白项按无发生额计）", "亿元", ebit, periods, Decimal("1e8")),
        ("minority_equity", "少数股东权益", "亿元", minority, periods, Decimal("1e8")),
        ("invested_capital", "投入资本（归母权益 + 少数股东权益 + 四项债务 − 货币资金；少数股东权益空白按无计）", "亿元", invested, periods, Decimal("1e8")),
        ("roic", "税后投入资本回报率（年度息税前利润 ×（1 − 所得税 ÷ 利润总额）÷ 上年末投入资本；利润总额或上年末投入资本不为正的年度不计算；货币资金接近权益时分母很小，比率失真）", "%", roic, annual, Decimal("1")),
    ]
    rows = []
    for key, label, unit, compute, dates, divisor in specs:
        values = {p: raw / divisor for p in dates if (raw := compute(p)) is not None}
        rows.append(_table_row(f"T.{key}", label, unit, values))
    return rows


def _region_amount(raw) -> Decimal | None:
    if raw is None or pd.isna(raw) or isinstance(raw, bool):
        return None
    value = Decimal(str(raw))
    return value if value.is_finite() else None


def _format_yi(value: Decimal | None) -> str | None:
    """Exact 亿元 string: the snapshot keeps every digit so ratios recompute; only the prompt rounds."""
    return None if value is None else f"{value / Decimal('1e8'):f}"


def region_table(regions: pd.DataFrame, income: pd.DataFrame, retrieved_at: str, code: str) -> dict | None:
    """Deduplicate CNY fina_mainbz (type D) rows without classifying or summing them. As the provider supplies
    no announcement date, admit only periods with a disclosed, reconciled consolidated income statement."""
    if regions.empty:
        return None
    latest = _latest_rows(income, consolidated=True)
    uncertain = _unreconciled_periods(latest)
    announced = sorted(p for p in set(regions["end_date"].astype(str)) if p in latest.index and p not in uncertain)
    periods = sorted([p for p in announced if p.endswith("12-31")][-3:] + [p for p in announced if p.endswith("06-30")][-2:])
    entries = []
    for period in periods:
        seen = set()
        rows = []
        for row in regions[regions["end_date"].astype(str) == period].itertuples():
            raw_item = getattr(row, "bz_item", None)
            name = str(raw_item).strip() if pd.notna(raw_item) else ""
            raw_currency = getattr(row, "curr_type", None)
            currency = str(raw_currency).strip().upper() if pd.notna(raw_currency) else ""
            if not name or currency != "CNY":
                continue
            amounts = {field: _region_amount(getattr(row, f"bz_{field}", None)) for field in ("sales", "cost", "profit")}
            key = (name, *amounts.values(), currency)
            if all(v is None for v in amounts.values()) or key in seen:
                continue
            seen.add(key)
            rows.append({"item": name, **{k: _format_yi(v) for k, v in amounts.items()}, "currency": currency})
        if rows:
            entries.append({"period": period, "rows": rows})
    source = {"provider": "TuShare", "api": "fina_mainbz", "params": {"type": "D"}, "code": code, "retrieved_at": retrieved_at}
    return {"source": source, "unit": "亿元", "periods": entries} if entries else None


def dividend_status(ttm: dict | None, market: dict) -> str:
    """unavailable / conflict / same / differs: how M.dps_ttm ÷ M.close compares with the source yield."""
    if ttm is None:
        return "unavailable"
    if "conflict" in ttm:
        return f"conflict:{ttm['conflict']}"
    recomputed = ttm["value"] / Decimal(str(market["close"])) * 100
    source = Decimal(str(market["dv_ttm"]))
    return "same" if abs(recomputed - source) <= source * DIVIDEND_MATCH else "differs"


def estimate_source(title: str) -> str | None:
    """The one structured source an announcement title names; None when it names both or neither."""
    express = "快报" in title
    forecast = any(word in title for word in ("预告", "预增", "预减", "预亏", "预盈"))
    return None if express == forecast else "express" if express else "forecast"


def estimate_rows(observations: list[dict], *, code: str, period: str, announced: str,
                  revenue_basis: tuple[bool | None, str | None], retrieved_at: str,
                  expected_source: str | None = None) -> tuple[list[dict], str | None]:
    """Map normalized disclosure observations to citable figures. Match expected_source on the announcement day
    and use the company-period revenue basis from disclosure_checks.revenue_basis."""
    wanted = {"forecast": "业绩预告", "express": "业绩快报"}.get(expected_source, "预告或快报")
    matches = [o for o in observations if o["period"] == period and o["announced"] == announced
               and expected_source in (None, o["source"])]
    if not matches:
        return [], f"结构化数据中没有公告日 {announced}、期间 {period} 的{wanted}记录"
    if len(matches) > 1:
        return [], f"公告日 {announced}、期间 {period} 匹配到 {len(matches)} 条结构化记录，无法确定对应本公告"
    observation = matches[0]
    if observation.get("type_conflict") or any(
            v.get("reason") == IDENTITY_CONFLICT_REASON for v in observation["values"].values()):
        return [], IDENTITY_CONFLICT_REASON
    source = observation["source"]
    kind = {"forecast": "业绩预告", "express": "业绩快报"}[source]
    detail = f"，类型 {observation['type']}" if observation.get("type") else ""
    rows = []
    for metric, interval in observation["values"].items():
        name, columns = ESTIMATE_METRICS[metric]
        bounds = ((interval["low"], "下限"), (interval["high"], "上限")) if source == "forecast" else (
            (interval["low"], ""),)
        for (number, bound), column in zip(bounds, columns[source]):
            if number is None:
                continue
            matched, reference = revenue_basis
            note = render_format(
                "estimate_note.j2", tolerance=f"{t.normalize():f}" if (t := interval.get("tolerance")) else None,
                revenue=source == "express" and metric == "T.revenue",
                period=period, matched=matched, reference=reference)
            row = {"id": f"X.{source}.{code}.{period}.{announced}.{column}",
                   "label": f"{kind}·{name}{bound}（{announced} 公告{detail}）", "unit": "亿元",
                   "values": {period: f"{number:.4f}"}, "exact_values": {period: str(number)},
                   "source": {"provider": "TuShare", "api": source, "field": column, "code": code,
                              "params": {"period": period.replace("-", "")}, "announced": announced,
                              "identity": observation["identity"], "retrieved_at": retrieved_at}}
            if note:
                row["note"] = note
            rows.append(row)
    return rows, None if rows else "结构化记录未给出可用数值"


def financial_series(fin: dict[str, pd.DataFrame], code: str, retrieved_at: str) -> dict:
    """Human-readable operating history; the series itself stays outside model evidence."""
    latest = latest_statements(fin)
    quarters = ("03-31", "06-30", "09-30", "12-31")

    def recent_quarters(end: str) -> list[str]:
        number = int(end[:4]) * 4 + quarters.index(end[5:])
        return [f"{n // 4}-{quarters[n % 4]}" for n in range(number - 7, number + 1)]

    def annual_periods(ends) -> list[str]:
        years = [int(p[:4]) for p in ends if p.endswith("12-31")]
        return [f"{year}-12-31" for year in range(max(years) - 4, max(years) + 1)] if years else []

    income_ends = sorted(latest["income"].index)
    end = income_ends[-1]
    balance_ends = sorted(latest.get("balance", pd.DataFrame()).index)
    periods = {"annual": annual_periods(income_ends), "quarterly": recent_quarters(end), "ttm": [end],
               "balance": sorted(set(annual_periods(balance_ends) + (recent_quarters(balance_ends[-1]) if balance_ends else [])))}
    result = {kind: {"periods": dates, "rows": []} for kind, dates in periods.items()}
    result["source"] = {"provider": "TuShare", "code": code, "retrieved_at": retrieved_at}

    for key, label, unit, statement, column, divisor in METRICS:
        if unit != "亿元":
            continue  # Ratios and share counts are not amounts; the page labels every series row 亿元.
        frame = latest.get(statement, pd.DataFrame())
        uncertain = _unreconciled_periods(frame) if statement in ("income", "cashflow") else {}
        versions = fin.get(statement, pd.DataFrame())
        if statement in ("income", "cashflow", "balance") and not versions.empty:
            versions = versions[versions["report_type"].astype(str) == "1"]
        cells = {}
        for p, row in frame.iterrows():
            raw, columns = _financial_metric(row, key, column)
            history = versions[versions["end_date"] == p]
            historical = {_financial_metric(v, key, column)[0] for _, v in history.iterrows()}
            historical.discard(None)
            metadata = {name: str(row[name]) if name in row and pd.notna(row[name]) else None
                        for name in ("ann_date", "f_ann_date", "update_flag")}
            later = bool(metadata["f_ann_date"] and metadata["ann_date"]
                         and metadata["f_ann_date"] > metadata["ann_date"])
            inputs = []
            for c, weight in columns:
                past = {_financial_value(v, c) for _, v in history.iterrows()}
                past.discard(None)
                value = _financial_value(row, c)
                inputs.append({"statement": statement, "column": c, "period": p, "weight": weight,
                               "value": str(value) if value is not None else None, **metadata,
                               "retrieved_at": retrieved_at, "corrected": later or len(past) > 1})
            cells[p] = {"value": raw, "inputs": inputs,
                        "corrected": len(historical) > 1 or any(item["corrected"] for item in inputs),
                        "unreconciled_since": uncertain.get(p)}

        def measure(kind: str, p: str) -> dict:
            year, quarter = int(p[:4]), quarters.index(p[5:])
            terms = [(p, 1)]
            if kind == "quarterly" and quarter:
                terms += [(f"{year}-{quarters[quarter - 1]}", -1)]
            elif kind == "ttm" and quarter != 3:
                terms += [(f"{year - 1}-12-31", 1), (f"{year - 1}-{quarters[quarter]}", -1)]
            selected = [cells.get(date, {"value": None, "inputs": [], "corrected": False}) for date, _ in terms]
            unreconciled = {date: cell["unreconciled_since"] for (date, _), cell in zip(terms, selected)
                            if cell.get("unreconciled_since")}
            raw = sum(cell["value"] * weight for cell, (_, weight) in zip(selected, terms)) if not unreconciled and all(cell["value"] is not None for cell in selected) else None
            return {"value": str(raw) if raw is not None else None,
                    "display": f"{raw / Decimal('1e8'):.2f}" if raw is not None else None,
                    "inputs": [item | {"weight": item["weight"] * weight}
                               for cell, (_, weight) in zip(selected, terms) for item in cell["inputs"]],
                    "missing": [date for (date, _), cell in zip(terms, selected) if cell["value"] is None],
                    "corrected": any(cell["corrected"] for cell in selected),
                    **({"unreconciled": unreconciled} if unreconciled else {})}

        for kind in ("balance",) if statement == "balance" else ("annual", "quarterly", "ttm"):
            values = {}
            for p in periods[kind]:
                cell = measure(kind, p)
                if kind != "balance":
                    base_period = f"{int(p[:4]) - 1}{p[4:]}"
                    base = measure(kind, base_period)
                    base_raw = Decimal(base["value"]) if base["value"] is not None else None
                    cell["yoy"] = {"value": f"{(Decimal(cell['value']) / base_raw - 1) * 100:+.2f}" if cell["value"] is not None and base_raw is not None and base_raw > 0 else None,
                                   "period": base_period, "base": base}
                values[p] = cell
            result[kind]["rows"].append({"id": key, "label": label, "values": values})
    return result


# Titles never quote; a wrapped cross-reference like 第四节“经营情况讨论与分析”之… does.
HEADING = re.compile(r"^\s*第[一二三四五六七八九十]+节\s*([^\s.…“”\"《][^.…“”\"《]*)$")
MDNA_GAP = "年报 D0 未能自动定位“管理层讨论与分析”一节，未预载正文。"


TOC_SECTION = re.compile(r"^第[一二三四五六七八九十]+节$")
PAGE_NUMBER = re.compile(r"(?:^|\s)(\d{1,3})(?:\s*/\s*\d{1,3})?$")
# 中国海油 prints centered footers such as "- 85 -"; require both decorations.
DASHED_PAGE_NUMBER = re.compile(r"^-\s*(\d{1,3})\s*-$")
# Designed reports print the number first on left-hand pages: "3       Annual Report 2025".
LEADING_PAGE_NUMBER = re.compile(r"^(\d{1,3})\s{2,}\S")
# Number-first contents entries, possibly two columns per line: "34   管理层讨论与分析      94   债券相关情况".
TOC_ENTRY = re.compile(r"(?<!\S)(\d{1,3})\s+([^\d\s]\S*)")


DOTTED_TOC_ENTRY = re.compile(r"^\s*([^\d\s.…·][^.…·]*?)\s*[.…·]{3,}\s*(\d{1,3})\s*$", re.M)
RED_CHIP_BUSINESS = re.compile(r"业务(?:概览|回顾)")
RED_CHIP_FINANCE = re.compile(r"财务(?:概览|回顾)")


def _toc_sections(doc: Document) -> list[tuple[str, int]]:
    """(title, printed page) per 第X节 entry of the table of contents, in order."""
    for page in doc.pages[:10]:
        tokens = re.sub(r"[.…·]+", " ", page).split()
        entries: list[list] = []
        for token in tokens:
            if TOC_SECTION.match(token):
                entries.append(["", None])
            elif entries and entries[-1][1] is None and token.isdigit() and len(token) <= 3:
                entries[-1][1] = int(token)
            elif entries:
                entries[-1][0] += token
        if len(entries) >= 5 and all(n is not None for _, n in entries):
            return [(title, n) for title, n in entries]
    for page in doc.pages[:10]:
        if "目录" not in re.sub(r"\s+", "", page):
            continue
        # Title-first dotted leaders, one per line: "业务概览 .......... 15".
        entries = [(title, int(n)) for title, n in DOTTED_TOC_ENTRY.findall(page)]
        if len(entries) >= 5 and [n for _, n in entries] == sorted(n for _, n in entries):
            return entries
        # Columns interleave in reading order, so order entries by page number instead.
        entries = sorted({(int(n), title) for n, title in TOC_ENTRY.findall(page)})
        if len(entries) >= 5:
            return [(title, n) for n, title in entries]
    return []


def _page_offset(doc: Document) -> int | None:
    """PDF page minus printed page number, agreed by most numbered headers or footers."""
    # Keep established numbering ahead of dashed footers: a financial appendix may
    # restart dashed numbering and outnumber the report's main-body page scheme.
    for matchers in ((PAGE_NUMBER.search, LEADING_PAGE_NUMBER.match), (DASHED_PAGE_NUMBER.fullmatch,)):
        offsets = []
        for i, page in enumerate(doc.pages):
            lines = [line.strip() for line in page.splitlines() if line.strip()]
            for line in lines[:1] + lines[-1:]:
                if m := next((m for match in matchers if (m := match(line))), None):
                    offsets.append(i + 1 - int(m[1]))
                    break
        if not offsets:
            continue
        counts = sorted((offsets.count(o) for o in set(offsets)), reverse=True)
        if len(counts) > 1 and counts[0] == counts[1]:
            return None  # two numbering schemes agree equally: the section could sit in either
        best = max(set(offsets), key=offsets.count)
        # Designed reports number only their front part; financial statements restart or go unnumbered.
        if offsets.count(best) >= max(10, len(offsets) * 2 / 3):
            return best
    return None


def _mdna_span_from_toc(doc: Document) -> tuple[int, int] | None:
    """Section bounds from the table of contents, for designed reports whose body headings are images."""
    sections = _toc_sections(doc)
    offset = _page_offset(doc)
    at = next((i for i, (title, _) in enumerate(sections) if "管理层讨论与分析" in title), None)
    last = at
    if at is None:
        # Red-chip reports in their overseas format (e.g. 中国移动) split the MD&A into 业务概览 … 财务概览.
        at = next((i for i, (title, _) in enumerate(sections) if RED_CHIP_BUSINESS.fullmatch(title)), None)
        last = next((i for i, (title, _) in enumerate(sections)
                     if at is not None and i >= at and RED_CHIP_FINANCE.fullmatch(title)), None)
    if at is None or last is None or offset is None or last + 1 >= len(sections):
        return None
    start, end = sections[at][1] + offset, sections[last + 1][1] + offset
    return (start, end) if 1 <= start <= end <= len(doc.pages) else None


def mdna_pages(doc: Document) -> dict[int, str]:
    """Preload 管理层讨论与分析 pages with whitespace collapsed. Unrecognised layouts fall back to MDNA_GAP and read_disclosure."""
    heads = [(i + 1, m[1]) for i, page in enumerate(doc.pages)
             for line in page.splitlines() if (m := HEADING.match(line))]
    starts = [p for p, title in heads if "管理层讨论与分析" in title]
    if starts:
        start = max(starts)  # the table of contents repeats headings earlier
        end = min((p for p, _ in heads if p > start), default=min(start + 40, len(doc.pages)))
    elif span := _mdna_span_from_toc(doc):
        start, end = span
    else:
        return {}
    return {n: evidence.normalize_page(doc.pages[n - 1]) for n in range(start, end + 1)}


# Two versions this close (relative) count as one figure. A year-earlier base may miss the disclosed growth by this share of
# the rolling total: that bounds its effect on the multiple near 1%, it does not prove the base was never restated.
DEDUCTED_CONFLICT = 0.01
# Percentage points between a disclosed growth rate (two decimals) and the one its two profits imply.
GROWTH_ROUNDING = 0.01


class DeductedVersion(NamedTuple):
    day: str  # from which the figure counts
    period: str
    profit: float
    growth: float  # year-on-year rate the source files with it, NaN when absent
    proven: bool  # False: on file by `day`, but nothing shows when it was first published


def _iso_dates(frame: pd.DataFrame, *columns: str) -> pd.DataFrame:
    return frame.assign(**{c: pd.to_datetime(frame[c]).dt.strftime("%Y-%m-%d") for c in columns if c in frame})


def _deducted_versions(indicator: pd.DataFrame, income: pd.DataFrame,
                       corrections: dict[str, set[str]]) -> list[DeductedVersion]:
    """Date each deducted figure. Indicators keep the first announcement date on corrected figures (000858), so in a year
    the income statement was corrected that date proves nothing. There a row belongs to the income version whose profit
    gives the attributable growth filed in the same row; with no single match it counts only from the last correction, unproven."""
    released: dict[str, list[tuple[str, float]]] = {}
    for row in income.to_dict("records"):
        if pd.notna(row["n_income_attr_p"]):
            day = row["f_ann_date"] if pd.notna(row["f_ann_date"]) else row["ann_date"]
            released.setdefault(row["end_date"], []).append((day, float(row["n_income_attr_p"])))
    versions = []
    filed = indicator.reindex(columns=["ann_date", "end_date", "profit_dedt", "dt_netprofit_yoy", "netprofit_yoy"])
    for announced, period, *figures in filed[filed["profit_dedt"].notna()].itertuples(index=False):
        profit, growth, attributable = (float(v) if pd.notna(v) else float("nan") for v in figures)
        corrected = max(corrections.get(period[:4], ()), default="")
        if announced >= corrected:
            versions.append(DeductedVersion(announced, period, profit, growth, True))
            continue
        matches = {day for day, value in released.get(period, []) for base_day, base in released.get(_year_earlier(period), [])
                   if base_day <= day and base and abs((value - base) / abs(base) * 100 - attributable) <= GROWTH_ROUNDING}
        proven = len(matches) == 1
        versions.append(DeductedVersion(max(announced, matches.pop()) if proven else corrected, period, profit, growth, proven))
    return versions


def _year_earlier(period: str) -> str:
    return f"{int(period[:4]) - 1}{period[4:]}"


def deducted_ttm(indicator: pd.DataFrame, income: pd.DataFrame | None = None) -> pd.DataFrame:
    """Rolling 12-month deducted profit (元) from each announcement date on, using only figures provably disclosed by then.

    `ttm` is NaN from the day a new report cannot give a comparable total until a later one can: the older total no longer
    describes the company, and guessing would put hindsight or mixed bases into the history. That is the case when
    - a report is out but its deducted profit is not on file, or cannot be shown to be the version published that day;
    - the source keeps different figures under one date and nothing tells them apart;
    - the year-earlier figure is undisclosed, common just after listing;
    - no year-earlier figure on file gives the disclosed growth, or there are several and no growth to choose by."""
    indicator = _iso_dates(indicator[indicator["ann_date"].notna()], "ann_date", "end_date")
    if income is None:
        income = pd.DataFrame(columns=["ann_date", "f_ann_date", "end_date", "n_income_attr_p"])
    elif "report_type" in income:
        income = income[income["report_type"].astype(str) == "1"]
    income = _iso_dates(income[income["ann_date"].notna()], "ann_date", "f_ann_date", "end_date")
    corrections = _correction_dates(income.set_index("end_date"))
    versions = _deducted_versions(indicator, income, corrections)
    disclosed = {(row["ann_date"], row["end_date"]) for frame in (indicator, income) for row in frame.to_dict("records")}
    rows = []
    for day in sorted({day for day, _ in disclosed} | {v.day for v in versions}.union(*corrections.values())):
        # A correction ends the standing of every figure its year had before it.
        corrected = {year: max((d for d in days if d <= day), default="") for year, days in corrections.items()}
        known = [v._replace(proven=v.proven and v.day >= corrected.get(v.period[:4], "")) for v in versions if v.day <= day]
        rows.append((pd.Timestamp(day), _rolling_total(max(p for announced, p in disclosed if announced <= day), known, corrected)))
    return pd.DataFrame(rows, columns=["announced", "ttm"])


def _current(period: str, known: list[DeductedVersion]) -> list[DeductedVersion]:
    """The latest version of a period; several when one date carries several, unproven ones only when nothing better exists."""
    filed = [v for v in known if v.period == period]
    latest = [v for v in filed if v.day == max(f.day for f in filed)]
    return [v for v in latest if v.proven] or latest


def _agreed(versions: list[DeductedVersion]) -> float:
    profits = [v.profit for v in versions]
    if not profits or max(profits) - min(profits) > DEDUCTED_CONFLICT * max(map(abs, profits)):
        return float("nan")
    return min(profits)  # Rounding apart; any fixed pick keeps the result independent of row order.


def _settled(versions: list[DeductedVersion]) -> float:
    return _agreed(versions) if all(v.proven for v in versions) else float("nan")


def _rolling_total(period: str, known: list[DeductedVersion], corrected: dict[str, str]) -> float:
    current = _current(period, known)
    profit = _settled(current)
    if period.endswith("12-31") or pd.isna(profit):
        return profit
    before = _year_earlier(period)
    carried = profit + _settled(_current(f"{before[:4]}-12-31", known))
    bases, growth = _current(before, known), [v.growth for v in current if pd.notna(v.growth)]
    if not growth:
        # Any other figure ever filed for the base is evidence of a restatement this report does not settle.
        return carried - _settled(bases) if pd.notna(_agreed([v for v in known if v.period == before])) else float("nan")

    def gap(base: float) -> float:
        return max(abs(profit - base - rate / 100 * abs(base)) for rate in growth)
    # A disclosed growth settles which base it was measured on, but says nothing about a correction made after it.
    fitting = [(gap(v.profit), v.profit) for v in bases if v.proven or current[0].day >= corrected[before[:4]]]
    fitting = [(error, base) for error, base in fitting if error <= DEDUCTED_CONFLICT * abs(carried - base)]
    return carried - min(fitting)[1] if fitting else float("nan")


CORE_PE_NOTE = "总市值 ÷ 当时已披露的滚动四季扣非归母净利润；与扣非利润配套，不与归母口径的 M.pe_ttm 混用"


def _core_pe(history: pd.DataFrame, indicator: pd.DataFrame, income: pd.DataFrame | None = None) -> pd.DataFrame:
    """The market-value history with its ratio put on deducted profit; loss days come out negative, unknown ones empty."""
    if "total_mv" not in history or "profit_dedt" not in indicator:
        raise sources.SourceError("TuShare 返回数据缺少 total_mv 或 profit_dedt")
    frame = history.assign(day=pd.to_datetime(history["trade_date"])).sort_values("day")
    known = deducted_ttm(indicator, income)
    if known.empty:
        raise sources.SourceError("没有可用的扣非归母净利润披露记录")
    profit = pd.merge_asof(frame[["day"]], known, left_on="day", right_on="announced",
                           tolerance=pd.Timedelta(days=366))["ttm"].to_numpy()
    return frame.assign(pe_ttm=pd.to_numeric(frame["total_mv"]).to_numpy() * 1e4 / profit)  # TuShare total_mv is 万元


def core_pe_row(market: dict, indicator: pd.DataFrame, income: pd.DataFrame | None = None) -> dict | None:
    """The closing multiple on deducted profit, or nothing when the last four quarters are a loss or unknown."""
    if pd.isna(market.get("total_mv")):
        return None
    try:
        value = float(_core_pe(pd.DataFrame([market]), indicator, income)["pe_ttm"].iloc[0])
    except sources.SourceError:
        return None
    if not 0 < value < float("inf"):
        return None
    return _table_row("M.core_pe_ttm", "市盈率TTM（扣非）", "倍", {market["trade_date"]: value}) | {"note": CORE_PE_NOTE}


def _quantile_rows(prefix: str, label: str, reference: dict, market_date: str, retrieved_at: str | None) -> list[dict]:
    source = {**reference["source"], **({"retrieved_at": retrieved_at} if retrieved_at is not None else {})}
    blank = "当时利润无法核实" if prefix == "M.core_pe_ttm" else "数据源留空（含亏损）"
    note = (f"窗口内行情 {source['trading_days']} 天，只取正值 {source['samples']} 天"
            f"（{source['first_valid_date']} 至 {source['last_valid_date']}），剔除亏损 {source['loss_days']} 天、"
            f"{blank} {source['missing_days']} 天")
    return [_table_row(f"{prefix}_5y_p{p}", f"近 5 年 PE TTM（{label}）{p}% 分位", "倍", {market_date: reference[f"p{p}"]})
            | {"note": note, "source": source} for p in (30, 50, 70)]


def pe_quantile_rows(valuation_history: pd.DataFrame, code: str, market_date: str,
                     *, retrieved_at: str | None = None) -> list[dict]:
    """Build 5-year PE TTM 30/50/70 percentile rows matching financial_table format."""
    return _quantile_rows("M.pe_ttm", "归母", sources.pe_quantiles(valuation_history, code, market_date), market_date, retrieved_at)


def core_pe_quantile_rows(valuation_history: pd.DataFrame, indicator: pd.DataFrame, code: str, market_date: str,
                          *, income: pd.DataFrame | None = None, retrieved_at: str | None = None) -> list[dict]:
    """The same percentiles on deducted profit: a multiple for deducted profit needs a history on that profit."""
    try:
        reference = sources.pe_quantiles(_core_pe(valuation_history, indicator, income), code, market_date)
    except sources.SourceError as exc:
        raise sources.SourceError(f"扣非口径历史市盈率未提供，不能用归母口径代替：{exc}") from exc
    reference["source"] |= {"provider": "TuShare daily_basic.total_mv ÷ fina_indicator.profit_dedt",
                            "method": "rolling profit provably known on each day, blank where versions or bases are unproven; positive daily observations; linear quantile"}
    return _quantile_rows("M.core_pe_ttm", "扣非", reference, market_date, retrieved_at)


def profit_base_rows(valuation_history: pd.DataFrame, market_date: str) -> list[dict]:
    """How far profit had moved by the exit date for companies whose last year looked like this one's."""
    if (grown := base_rates.growth(valuation_history, market_date)) is None:
        return []
    chosen = base_rates.bucket(grown)
    note = (f"本公司 TTM 归母净利润较一年前 {grown * 100:+.1f}%，对照增幅{base_rates.describe(chosen)}的历史样本 {chosen['n']} 条，"
            "持有期与本次估值相同；到期亏损按 -100% 计")
    return [_table_row(f"{base_rates.ROW}{p}", f"同类公司约 2.35 年后 TTM 利润变化 {p}% 分位", "%", {market_date: chosen[f"p{p}"]})
            | {"note": note} for p in base_rates.PERCENTILES]


def gather(code: str) -> Material:
    fin = sources.financials(code)
    retrieved_at = db.now()
    income = fin["income"].sort_values("end_date")
    if str(income["comp_type"].iloc[-1]) != "1":
        raise ScopeError("银行、保险、券商等金融类公司暂不支持")
    docs = sources.reports(code)
    annual = next((d for d in docs if d.period.endswith("12-31")), None)
    if annual is None:
        raise ResearchError("近 18 个月没有年报")
    sources.fetch(annual)
    market, valuation_history = sources.valuation_with_history(code)
    gaps = set()
    def optional(label, fetch, *args):
        try:
            return fetch(*args)
        except sources.SourceError as exc:
            gaps.add(f"{label}未取得：{exc}")
            return None

    dividends = optional("分红记录", sources.dividends, code)
    table = financial_table(fin, market, dividends)
    for row in table:
        row["source"] = {"provider": "TuShare", "code": annual.code, "retrieved_at": retrieved_at}
    gaps |= {f"{p}：{reason}" for row in table for p, reason in row.get("unavailable", {}).items()}
    market_date = str(market["trade_date"])
    try:
        table.extend(pe_quantile_rows(valuation_history, code, market_date, retrieved_at=retrieved_at))
    except sources.SourceError as exc:
        gaps.add(str(exc))
    table.extend(profit_base_rows(valuation_history, market_date))
    try:
        table.extend(core_pe_quantile_rows(valuation_history, fin["indicator"], code, market_date,
                                           income=fin["income"], retrieved_at=retrieved_at))
    except sources.SourceError as exc:
        gaps.add(str(exc))
    try:
        region_mix = region_table(sources.region_mix(code), fin["income"], retrieved_at, annual.code)
        if region_mix is None:
            gaps.add("主营构成按地区未取得：TuShare fina_mainbz 无已公告人民币记录")
    except sources.SourceError as exc:
        region_mix = None
        gaps.add(f"主营构成按地区未取得：{exc}")
    ownership = optional("实控人企业性质", sources.ownership, code)
    if not (pages := mdna_pages(annual)):
        gaps.add(MDNA_GAP)
    return Material(
        code=annual.code, name=annual.name.replace(" ", ""), doc=annual, pages=pages,
        raw_pages={n: annual.raw_pages[n - 1] for n in pages},
        table=table, market_date=market_date,
        extra={"catalog": {"D0" if d.url == annual.url else f"D{i + 1}": d.info()
                           for i, d in enumerate(docs)}, "sources": {},
               "gaps": sorted(gaps),
               "series": financial_series(fin, annual.code, retrieved_at),
               **({"region_mix": region_mix} if region_mix else {}),
               **({"ownership": {**ownership, "retrieved_at": retrieved_at}} if ownership else {})},
    )
