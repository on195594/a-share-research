"""Research evidence tools, caches, traces and snapshots owned by the worker."""

import hashlib
import json
import logging
import os
import re
import time
from collections.abc import Iterable
from copy import deepcopy
from pathlib import Path
from decimal import Decimal, DecimalException, ROUND_HALF_UP, localcontext
from typing import Annotated, Literal

from pydantic import MISSING, BaseModel, Field, PositiveInt, ValidationError

from a_share_research import report as report_body
from a_share_research import conditions, db, evidence, market, research_queries, sources, valuation as valuations
from a_share_research.core import stock_codes
from a_share_research.core.market_data import ProviderTransportError
from a_share_research.core.json_schema import validation_message
from a_share_research import workspace
from a_share_research.material import financial_table

log = logging.getLogger(__name__)

TREND_LEVEL = "l2"
PEER_LEVEL = "l3"
MAX_LABEL_CHARS = 160
MAX_ASSUMPTION_CHARS = 200
MAX_HOLDING_YEARS = 50
MAX_MORE_OPERANDS = 10
Operation = Literal["difference", "sum", "multiply", "growth_pct", "change_pct", "ratio", "ratio_pct", "annual_return"]


class _StrictArgs(BaseModel, extra="forbid", strict=True, allow_inf_nan=False):
    pass


class OperandArgs(_StrictArgs):
    ref: str | MISSING = MISSING
    period: str | MISSING = MISSING
    source: str | MISSING = MISSING
    page: PositiveInt | MISSING = MISSING
    line: PositiveInt | MISSING = MISSING
    end_line: PositiveInt | MISSING = MISSING
    value: str | float | MISSING = MISSING
    unit: str | MISSING = MISSING
    label: str | MISSING = MISSING
    assumption: Annotated[str, Field(min_length=1, max_length=MAX_ASSUMPTION_CHARS)] | MISSING = MISSING


class _MacroArgs(_StrictArgs):
    series: Literal["pmi", "money", "financing", "lpr", "shibor", "cpi", "ppi", "us_treasury", "usdcnh"]
    count: Annotated[int, Field(ge=1, le=24)] | MISSING = MISSING


class _CommoditiesArgs(_StrictArgs):
    exchange: Literal["SHFE", "DCE", "CZCE", "INE", "GFEX"] | MISSING = MISSING


class _CommodityArgs(_StrictArgs):
    code: str


class _ResearchMethodsArgs(_StrictArgs):
    query: str = Field(min_length=1, max_length=80)


class _AnnouncementsArgs(_StrictArgs):
    code: str = Field(pattern=stock_codes.KEY_PATTERN)
    query: Annotated[str, Field(max_length=40)] | MISSING = MISSING
    days: Annotated[int, Field(ge=1, le=550)] | MISSING = MISSING


class _PeersArgs(_StrictArgs):
    code: str = Field(pattern=stock_codes.KEY_PATTERN)
    level: Literal["l1", "l2", "l3"] | MISSING = MISSING


class _DisclosuresArgs(_StrictArgs):
    code: str = Field(pattern=stock_codes.KEY_PATTERN)


class _ReadDisclosureArgs(_StrictArgs):
    source: str
    query: Annotated[str, Field(max_length=120)] | MISSING = MISSING
    page: PositiveInt | MISSING = MISSING
    count: Annotated[int, Field(ge=1, le=5)] | MISSING = MISSING


class _ValuationArgs(_StrictArgs):
    valuation: valuations.Priced


class _CalculateArgs(_StrictArgs):
    label: str = Field(min_length=1, max_length=MAX_LABEL_CHARS)
    operation: Operation
    holding_years: Annotated[float, Field(gt=0, le=MAX_HOLDING_YEARS)] | MISSING = MISSING
    left: OperandArgs
    right: OperandArgs
    more: Annotated[list[OperandArgs], Field(min_length=1, max_length=MAX_MORE_OPERANDS)] | MISSING = MISSING


COMPUTE_TOOLS = {
    "valuation": _ValuationArgs,
    "calculate": _CalculateArgs,
}
EVIDENCE_TOOLS = {
    "industry_trend": _PeersArgs,
    "macro": _MacroArgs,
    "commodities": _CommoditiesArgs,
    "commodity": _CommodityArgs,
    "research_methods": _ResearchMethodsArgs,
    "announcements": _AnnouncementsArgs,
    "peers": _PeersArgs,
    "disclosures": _DisclosuresArgs,
    "read_disclosure": _ReadDisclosureArgs,
    "financials": _DisclosuresArgs,
    **COMPUTE_TOOLS,
}


CURRENCY_UNITS = {
    "元": Decimal(1), "千元": Decimal("1e3"), "万元": Decimal("1e4"),
    "百万元": Decimal("1e6"), "亿元": Decimal("1e8"),
}
# The same unit vocabulary applies to a declaration, a header cell and a numeric suffix.
FIGURE_UNIT = r"元/股|亿元|百万元|万元|千元|元|[%％]|个百分点|倍|万股|亿股|股|万吨|吨|万人|人|家"
DECLARED_UNIT = re.compile(rf"单位[ \t]*(?:[：:]|为)[ \t]*(?:人民币)?({FIGURE_UNIT})")
HEADER_UNIT = re.compile(rf"(?:人民币|[（(](?:单位[：:])?|^)[ \t]*({FIGURE_UNIT})(?=[）)\s]|$)")
UNIT_SPACE = r"[ \t]*(?:\n[ \t]*)?"
TRAILING_UNIT = re.compile(rf"(?:{UNIT_SPACE}[-−－–—～~至到]{UNIT_SPACE}\d[\d,.]*)?"
                           rf"{UNIT_SPACE}(?:[（(][ \t]*)?({FIGURE_UNIT})")
# 亿 alone is a scale, not a currency. Only recognize it with explicit RMB or an amount label,
# at a boundary that does not cut off a compound suffix (including wrapped units in the samples).
BILLION_SUFFIX = re.compile(rf"{UNIT_SPACE}亿(?P<rmb>[ \t]*人民币)?"
                            r"(?=[ \t]*(?:[，。；、！？,;!?）)]|$|\n(?![ \t]*(?:股|吨|桶|部|公里|千瓦|立方英尺|日元|雷亚尔))))")
# A threshold may wrap after 金额 with the table's left-hand label beside 大于.
BILLION_AMOUNT = re.compile(r"(?:人民币|收入|净利润|金额(?:[ \t]*(?:大于|共计))?"
                            r"|金额[ \t]*\n(?:[ \t]*\S+[ \t]{2,})?[ \t]*大于)[ \t]*\Z")
# A document-wide default stated once before the notes, e.g. "除有特别说明外，均以人民币千元为单位表示".
DEFAULT_UNIT = re.compile(r"除(?:另有|有)?(?:特别)?(?:说明|注明)外[ \t]*[，,]?[^\n。]{0,16}?以(?:人民币)?(百万元|千元|万元|亿元|元)(?:为单位|列示)")
UNIT_LOOKBACK_PAGES = 5
ROW_LOOKAHEAD_LINES = 3
# Titles that open a new table or section, ending the previous unit's scope unless marked as a continuation.
TABLE_HEADING = re.compile(r"^(?:(?:[一二三四五六七八九十]{1,3}|\d{1,2})、|[（(](?:[一二三四五六七八九十]{1,3}|\d{1,2})[）)])"
                           r"|(?:合并|母公司)[^、]{0,10}表$|主要产品")
# A column header that follows another table's rows with no declaration in between opens a new table.
COLUMN_HEADER = re.compile(r"^项目.*(?:期末|期初|本期|上期|年末|年初|本年|上年|发生额|余额)")
PERSONNEL_HEADING = re.compile(r"(?:研发人员|员工|职工)(?:情况|(?:学历|年龄)?结构)(?:表)?$"
                               r"|^(?:项目|类别)?(?:(?:人数|数量|占比|比例)(?:[（(][^）)]*[）)])?)+$"
                               r"|结构人数$")
CONTINUATION_MARK = re.compile(r"续表|续上表|接上页|[（(]续[）)]")
# Statement and note tables number rows like headings: rows carry amounts, end in a colon, label a 分类 group
# or name a line of the income, cash-flow or equity statement (a table title ending in 表 is still a title).
AMOUNT_CELL = re.compile(r"\d{1,3}(?:,\d{3})+|\d+\.\d+")
ROW_LABEL = re.compile(r"[，。；]|[：:]\s*$|分类\s*$"
                       r"|(?:现金流|损益|综合收益|所有者|股东权益|利润分配|专项储备)(?!.*表\s*$)")


# Shortcut: scan existing report JSON; add an index only when measured history size needs it.
ACTIVE_METHODS = (
    "SELECT r.id, r.code, r.created_at, r.body, m.key FROM reports r"
    " JOIN runs u ON u.id = r.run_id JOIN json_each(r.body, '$.methods') m"
    " WHERE r.passed = 1 AND u.status = 'done' AND u.kind = 'research'"
    " AND json_type(u.request, '$.feedback') = 'object'"
    " AND json_type(r.body, '$.methods') = 'array'"
    # Methods learned with holdings in view neither join the shared library nor retire a blind method.
    f" AND NOT ({research_queries.holdings_aware('u')})"
    " AND NOT EXISTS (SELECT 1 FROM reports newer JOIN runs n ON n.id = newer.run_id"
    " WHERE newer.passed = 1 AND n.status = 'done' AND n.kind = 'research'"
    f" AND NOT ({research_queries.holdings_aware('n')})"
    " AND json_type(newer.body, '$.methods') = 'array'"
    " AND n.parent_report_id = r.id"
    " AND json_extract(n.request, '$.feedback.location') = 'methods[' || m.key || ']')"
)


def method_catalog(conn, *, before=None) -> list[dict]:
    """Freeze retrievable methods at a run/batch boundary, including later supersessions."""
    sql = ACTIVE_METHODS.replace(
        " AND n.parent_report_id = r.id",
        " AND (? IS NULL OR newer.created_at <= ?) AND n.parent_report_id = r.id")
    rows = conn.execute(sql + " AND (? IS NULL OR r.created_at <= ?) ORDER BY r.id DESC, m.key",
                        (before, before, before, before)).fetchall()
    found = []
    for row in rows:
        body = report_body.load_report_body(row["body"], conn)
        method = body["methods"][row["key"]]
        sources_by_id = {"D0": {"document": body.get("document", {})}, **body["sources"]}
        found.append({"report_id": row["id"], "code": row["code"], "created_at": row["created_at"],
                      "location": f"methods[{row['key']}]", "method": method,
                      "sources": {c.get("source", "D0"): sources_by_id.get(c.get("source", "D0"))
                                  for c in method["cites"] if "ref" not in c},
                      "table": [r for r in body["table"]
                                if r["id"] in {c.get("ref") for c in method["cites"]}]})
    return found


def _frontmatter(block: str) -> dict[str, str]:
    """Parse top-level YAML-like key/value pairs, merging indented continuation/list lines."""
    meta: dict[str, str] = {}
    key: str | None = None
    for line in block.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line[:1].isspace():
            if key is not None:
                meta[key] = f"{meta[key]}\n{line.strip()}".strip()
        elif ":" in line:
            raw_key, value = line.split(":", 1)
            key = raw_key.strip()
            meta[key] = value.strip()
        else:
            key = None
    return meta


def method_cards_dir() -> Path:
    """The reviewed method-card directory: METHOD_CARDS_DIR, else the repository copy."""
    return Path(os.environ.get("METHOD_CARDS_DIR") or Path(__file__).resolve().parent.parent / "method-cards")


def method_cards(root) -> list[dict]:
    """Reviewed guidance shares method.text with correction methods but carries no report or evidence identity."""
    cards = []
    for path in sorted(Path(root).glob("*.md")):
        raw = path.read_text(encoding="utf-8")
        page = re.fullmatch(r"---\n(.*?)\n---\n(.*)", raw, re.S)
        if not page or (meta := _frontmatter(page[1])).get("status") != "stable" or not meta.get("title"):
            log.warning("方法卡未载入（需 frontmatter 含 title 且 status: stable）：%s", path.name)
            continue
        cards.append({"card": path.stem, "title": meta["title"], "verified_at": meta.get("verified_at") or None,
                      "source_urls": re.findall(r"https?://[^\s,\]]+", meta.get("sources", "")),
                      "method": {"text": page[2].strip()}})
    if not cards:
        log.warning("方法卡目录没有可用卡片：%s", root)
    return cards


def run_method_catalog(conn, *, before, cards_dir=None) -> list[dict]:
    catalog = method_catalog(conn, before=before)
    return catalog if not cards_dir else catalog + method_cards(cards_dir)


def research_methods(conn, query: str, *, catalog=None) -> list[dict]:
    if not isinstance(query, str) or not 1 <= len(query.strip()) <= 80:
        raise ToolInputError("方法检索关键词须为 1–80 字")
    methods = method_catalog(conn) if catalog is None else catalog
    terms = query.split()
    found = [method for method in methods if any(term in method["method"]["text"] for term in terms)]
    if len(found) > 5 and any("card" in method for method in found):
        def explicit_card(method):
            if "card" not in method:
                return False
            line = re.search(r"^关键词：(.+)$", method["method"]["text"], re.M)
            keywords = {word.strip() for word in line[1].removesuffix("。").split("、")} if line else set()
            return query.strip() == method["title"] or any(term in keywords for term in terms)

        # Stable partition on a new list; Relations links remain ordinary substring hits.
        found = sorted(found, key=lambda method: not explicit_card(method))
    return found[:5]


def _table_headings(text: str) -> list[int]:
    """Locate table starts, keeping numbered row groups with wrapped amounts in the preceding table.
    A repeated column header atop a continuation page inherits its table and unit."""
    def titled(line: str, compact: str) -> bool:
        return (len(compact) <= 30 and bool(TABLE_HEADING.search(compact))
                and not ROW_LABEL.search(line) and not AMOUNT_CELL.search(line))

    lines = list(re.finditer(r"[^\n]*\S[^\n]*", text))
    headings, rows_above = [], False
    for i, match in enumerate(lines):
        line = match[0]
        compact = re.sub(r"\s+", "", line)
        if DECLARED_UNIT.search(line):
            rows_above = False
        numbered = titled(line, compact) and not any(
            AMOUNT_CELL.search(below[0]) for below in lines[i + 1:i + 1 + ROW_LOOKAHEAD_LINES])
        columns = rows_above and bool(COLUMN_HEADER.search(compact)) and not AMOUNT_CELL.search(line)
        if (numbered or columns or PERSONNEL_HEADING.search(compact)) and not CONTINUATION_MARK.search(compact):
            headings.append(match.start())
            rows_above = False
        elif AMOUNT_CELL.search(line):
            rows_above = True
    return headings


def unit_scope(pages: dict[int, str], page: int, end: int) -> dict:
    """Walk consecutive read pages back from page/end to the nearest unit, heading, missing page or limit.
    Return the traversed region, stopping page and declaration (empty units when none was reached)."""
    region, first = [], max(page - UNIT_LOOKBACK_PAGES, 1)
    for number in range(page, first - 1, -1):
        if number != page and number not in pages:
            return {"units": [], "page": number, "stop": "unread", "region": "\n".join(reversed(region))}
        text = pages[number]
        headings = _table_headings(text)
        if number == page:
            # The quoted line itself is a table row, so only lines above it can open a table.
            headings = [h for h in headings if h < text.rfind("\n", 0, end) + 1]
            text = text[:end]
        heading = max(headings, default=None)
        declared = list(DECLARED_UNIT.finditer(text))
        if declared and (heading is None or declared[-1].end() > heading):
            line_start = text.rfind("\n", 0, declared[-1].start()) + 1
            return {"units": [m[1] for m in declared if m.start() >= line_start], "page": number,
                    "stop": "declared", "region": "\n".join([text[line_start:], *reversed(region)])}
        if heading is not None:
            title = text[heading:].partition("\n")[0]
            stop = "non_amount" if PERSONNEL_HEADING.search(re.sub(r"\s+", "", title)) else "heading"
            return {"units": [], "page": number, "stop": stop, "region": "\n".join([text[heading:], *reversed(region)])}
        region.append(text)
    return {"units": [], "page": first, "stop": "limit", "region": "\n".join(reversed(region))}


def _default_declaration(pages: Iterable[tuple[int, str]]) -> tuple[re.Match, int] | None:
    """The last default-unit declaration on the first page that has one; pages come nearest first."""
    for number, text in pages:
        if found := list(DEFAULT_UNIT.finditer(text)):
            return found[-1], number
    return None


def default_unit(pages: dict[int, str], page: int, end: int | None = None) -> tuple[str, int] | None:
    """The document-wide default unit in force at `page`/`end` among read pages, with its page."""
    numbers = sorted((n for n in pages if n <= page), reverse=True)
    found = _default_declaration((n, pages[n][:end] if n == page else pages[n]) for n in numbers)
    return (found[0][1], found[1]) if found else None


def _default_unit_pages(pages: list[str], selected: list[int], existing: dict[int, str]) -> dict[int, str]:
    """Keep the default declaration in force for each hit, skipping pages already held or returned in full."""
    declarations = {}
    for page in selected:
        if found := _default_declaration((n, pages[n - 1]) for n in range(page, 0, -1)):
            match, number = found
            if number not in selected and number not in existing:
                declarations[number] = match[0]
    return declarations


def unit_hints(pages: dict[int, str], selected: list[int]) -> dict:
    """Per returned page: its own declarations, the one carried to its top from earlier read pages,
    and the document-wide default that applies where neither reaches."""
    hints = {}
    for number in selected:
        entry = {}
        if declared := list(dict.fromkeys(DECLARED_UNIT.findall(pages[number]))):
            entry["declared"] = declared
        carried = unit_scope(pages, number, 0)
        if carried["units"]:
            entry |= {"carried": carried["units"], "from_page": carried["page"]}
        if not entry and carried["stop"] != "non_amount" and (default := default_unit(pages, number)):
            entry = {"default": default[0], "default_page": default[1]}
        if entry:
            hints[str(number)] = entry
    return hints


def _column_unit(region: str, rest_of_line: str) -> str | None:
    """Use the row label or its matching column in a header with the same cell count."""
    header, _, prefix = region.rpartition("\n")
    cells = list(re.finditer(r"\S+", prefix + rest_of_line))
    column = next((i for i, cell in enumerate(cells) if cell.start() <= len(prefix) < cell.end()), None)
    if column is None:
        return None

    def declared(cell):
        match = HEADER_UNIT.search(cell)
        return match[1] if match else None

    if column and (unit := declared(cells[0][0])):
        return unit
    for line in reversed(header.splitlines()):
        fields = line.split()
        if any(HEADER_UNIT.search(field) for field in fields) and not AMOUNT_CELL.search(line):
            return declared(fields[column]) if len(fields) == len(cells) and len(cells) > 1 else None
    return None


def _check_unit(unit: str, cite: dict, registry: dict, value: Decimal) -> None:
    """A unit not written beside the number must come from the table the selected figure sits in."""
    source_id = str(cite.get("source") or "D0")
    source = registry[source_id]
    located = evidence.figure_positions(cite | {"source": source_id}, registry, value)
    if not located or not located[1]:
        raise valuations.CalculationError("所引行号范围中无法定位完整原数")
    layer, positions = located
    # Every quoted occurrence must carry the unit: an excerpt joining two tables cannot lend one to the other.
    for page, index, rest in positions:
        text = source[layer][page]
        adjacent = trailing[1] if (trailing := TRAILING_UNIT.match(rest)) else None
        if adjacent is None and (short := BILLION_SUFFIX.match(rest)):
            if short["rmb"] or BILLION_AMOUNT.search(text, 0, index):
                adjacent = "亿元"
        if adjacent is not None:
            if adjacent.replace("％", "%") != unit:
                raise valuations.CalculationError(f"引文中该数值后紧邻单位为 {adjacent}，不能按 {unit} 输入")
            continue
        scope = unit_scope(source["pages"] | {page: text}, page, index)
        column = _column_unit(scope["region"], text[index:].partition("\n")[0])
        if column:
            if column.replace("％", "%") != unit:
                raise valuations.CalculationError(f"所引页面中未见单位 {unit}：该数值所在行或列声明单位为 {column}（遇新表标题即停止）")
            continue
        declared = {u.replace("％", "%") for u in scope["units"]}
        if len(declared) > 1:
            raise valuations.CalculationError(f"{source_id}第{scope['page']}页同一行声明多个单位（{'、'.join(sorted(declared))}），无法确认该数值所属列")
        if declared:
            if unit not in declared:
                raise valuations.CalculationError(f"页面声明单位为 {scope['units'][-1]}（{source_id}第{scope['page']}页，"
                                 f"第{page}页引文上方最近的单位声明），不能按 {unit} 输入")
            continue
        if scope["stop"] == "unread":
            first = max(page - UNIT_LOOKBACK_PAGES, 1)
            raise valuations.CalculationError(
                f"{source_id}第{page}页引文上方未见单位声明，第{scope['page']}页尚未读取"
                f"（回溯范围第{first}–{scope['page']}页），无法确认能否按 {unit} 输入"
            )
        # Only where no table declaration reaches does the document-wide default ("除有特别说明外…") apply.
        if scope["stop"] == "non_amount":
            raise valuations.CalculationError(f"所引页面中未见单位 {unit}：人数、数量或占比表不能沿用全文金额单位")
        if default := default_unit(source["pages"] | {page: text}, page, index):
            if default[0] != unit:
                raise valuations.CalculationError(f"{source_id}第{page}页该数值所在表未声明单位，按第{default[1]}页全文单位声明应为 {default[0]}，"
                                 f"不能按 {unit} 输入")
            continue
        raise valuations.CalculationError(f"所引页面中未见单位 {unit}：{source_id}第{page}页该数值上方及承接的已读页没有“单位：{unit}”声明"
                         f"或（{unit}）、人民币{unit}表头（遇新表标题或回溯超过{UNIT_LOOKBACK_PAGES}页即停止）")


def _operand(side: dict, rows: dict, material) -> dict:
    if not isinstance(side, dict):
        raise valuations.CalculationError("计算输入须为对象")
    clean = {k: v for k, v in side.items() if v is not None and v != ""}
    if "assumption" in side:
        if (set(side) != {"assumption", "value", "unit"}
                or not isinstance(side["assumption"], str) or not 1 <= len(side["assumption"].strip()) <= MAX_ASSUMPTION_CHARS
                or not isinstance(side["unit"], str) or not side["unit"].strip()
                or valuations.finite_number(side["value"]) is None):
            raise valuations.CalculationError("假设输入须有非空说明、有限数值和单位，不能混入事实出处")
        return {"assumption": side["assumption"].strip(), "label": side["assumption"].strip(),
                "value": str(valuations.finite_number(side["value"])), "unit": side["unit"].strip(), "period": "假设"}
    if set(clean) <= {"ref", "period"} and "ref" in clean and not (set(side) - {"ref", "period", "source", "page", "line", "value", "unit", "label"}):
        if clean["ref"] not in rows:
            raise valuations.CalculationError(f"表中没有 {clean['ref']}")
        row = rows[clean["ref"]]
        value_field = "exact_values" if "exact_values" in row else "values"
        period = clean.get("period") or ("result" if set(row.get(value_field, {})) == {"result"} else None)
        if reason := row.get("unavailable", {}).get(period):
            raise valuations.CalculationError(f"{period} 更正版本待核对：{reason}")
        if period not in row.get(value_field, {}):
            # Tell the model what exists so it can retry instead of guessing.
            problem = f"没有期间 {period}" if period else "须指定 period"
            raise valuations.CalculationError(f"{clean['ref']} {problem}；可用期间：{'、'.join(sorted(row.get(value_field, {}))) or '无'}")
        result = {"ref": clean["ref"], "period": period, "label": row["label"],
                  "value": row[value_field][period], "unit": row["unit"], "value_field": value_field}
        if assumptions := row.get("calculation", {}).get("assumptions"):
            result["assumptions"] = deepcopy(assumptions)
        return result
    if {"page", "line", "unit"} <= set(clean) <= {"source", "page", "line", "end_line", "unit", "value", "label", "period"}:
        side = _line_operand(side, material)
        registry = material.source_registry()
        if not evidence.quote_match(side, registry):
            raise valuations.CalculationError(f"{side['source']} 第 {side['page']} 页第 {side['line']} 行无法定位")
        raw = str(side["value"]).replace(",", "").replace("−", "-").strip()
        try:
            num = Decimal(raw)
        except ArithmeticError as exc:
            raise valuations.CalculationError("计算输入必须是有限数字") from exc
        tokens = (evidence.signed_numbers(str(side["quote"]))
                  + evidence.rejoined_numbers(side, registry))
        if not num.is_finite() or not any(num == t and num.as_tuple().exponent == t.as_tuple().exponent for t in tokens):
            raise valuations.CalculationError("计算输入的数值（含正负号与小数位）须与所引原文中的原数完全一致")
        source = str(side.get("source") or "D0")
        page = side["page"]
        unit = str(side["unit"]).strip()
        if not unit:
            raise valuations.CalculationError("计算输入须注明单位")
        unit = "亿元" if unit == "亿" else unit.replace("％", "%")
        _check_unit(unit, side, registry, num)
        loc = f"{source}第{page}页"
        return {"source": source, "page": page, "line": side["line"], "quote": side["quote"],
                **({"end_line": side["end_line"]} if "end_line" in side else {}),
                "period": str(side.get("period") or loc), "label": str(side.get("label") or loc),
                "value": str(num), "unit": unit}
    raise valuations.CalculationError("计算输入须为表格或前序计算行、原文行或显式假设，不能混用不同来源的字段")


def _line_operand(side: dict, material) -> dict:
    """A source-line operand as the quote operand the checks already verify; the host reads the line."""
    source = str(side.get("source") or "D0")
    text = workspace.page_text(material, source, side["page"]) if material is not None else None
    first, last = side["line"], side.get("end_line", side["line"])
    if not first <= last < first + workspace.MAX_LINES:
        raise valuations.CalculationError(f"原文行号范围须按顺序且不超过 {workspace.MAX_LINES} 行")
    quote = evidence.cited_lines(text, first, last) if text is not None else None
    if quote is None:
        raise valuations.CalculationError(f"工作区原文中没有 {source} 第 {side['page']} 页第 {side['line']} 行")
    side = side | {"source": source, "quote": quote}
    if side.get("value") in (None, ""):
        figures = set(evidence.signed_numbers(quote))
        if len(figures) != 1:
            raise valuations.CalculationError(f"{source} 第 {side['page']} 页第 {side['line']} 行有 {len(figures)} 个数字，缺少原数 value")
        side["value"] = str(figures.pop())
    return side


def calculate(table: list[dict], label: str, operation: Operation, left: dict, right: dict, *,
              material=None, holding_years=None, more=None) -> dict:
    if not isinstance(label, str) or not 1 <= len(label) <= MAX_LABEL_CHARS:
        raise valuations.CalculationError(f"计算名称须为 1–{MAX_LABEL_CHARS} 字")
    if more is not None:
        if operation != "sum":
            raise valuations.CalculationError("more 仅用于 sum 合计")
        if not isinstance(more, list) or not 1 <= len(more) <= MAX_MORE_OPERANDS:
            raise valuations.CalculationError(f"more 须为 1–{MAX_MORE_OPERANDS} 项计算输入数组")
    years = valuations.finite_number(holding_years)
    if operation == "annual_return":
        if years is None or not 0 < years <= MAX_HOLDING_YEARS:
            raise valuations.CalculationError(f"annual_return 须传 holding_years：大于0、不超过{MAX_HOLDING_YEARS}年的有限数字")
    elif holding_years is not None:
        raise valuations.CalculationError("holding_years 仅用于 annual_return")
    rows = {r["id"]: r for r in table}
    inputs = [_operand(side, rows, material) for side in (left, right, *(more or []))]
    units = [v["unit"] for v in inputs]
    decimals = [Decimal(v["value"]) for v in inputs]
    if not all(v.is_finite() for v in decimals):
        raise valuations.CalculationError("计算输入必须是有限数字")
    u0, u1 = units[0], units[1]
    if operation == "annual_return" and not (u0 in CURRENCY_UNITS and u1 in CURRENCY_UNITS):
        raise valuations.CalculationError("annual_return 的终值和买入价值须为金额，不能用增长率或百分比代替")
    scaling = (operation == "multiply" and "倍" in (u0, u1)) or (operation == "ratio" and u1 == "倍")
    if scaling:
        unit, norm_values = u1 if operation == "multiply" and u0 == "倍" else u0, decimals
    elif operation == "multiply":
        raise valuations.CalculationError("multiply 至少一项须为无量纲系数（单位倍），不能将两个金额相乘")
    elif len(set(units)) == 1:
        unit, norm_values = u0, decimals
    elif all(u in CURRENCY_UNITS for u in units):
        # Convert all operands deterministically to the largest currency unit (e.g. 元 -> 亿元).
        unit = max(units, key=lambda u: CURRENCY_UNITS[u])
        norm_values = [val * CURRENCY_UNITS[u] / CURRENCY_UNITS[unit] for val, u in zip(decimals, units)]
    else:
        operands = "、".join(f"{item.get('ref', i)}（{item['unit']}）" for i, item in enumerate(inputs, 1))
        verb = "加总" if operation == "sum" else "比较"
        raise valuations.CalculationError(f"计算输入单位不同：{operands}，不能直接{verb}")
    normalized_inputs = [{"value": str(val), "unit": orig if scaling else unit} for val, orig in zip(norm_values, units)]
    a, b = norm_values[0], norm_values[1]
    if operation == "difference":
        name = "差额"
        result, formula = a - b, "left - right"
        unit = "个百分点" if unit == "%" else unit
    elif operation == "sum":
        name = "合计"
        result, formula = (sum(norm_values, Decimal("0")), "sum(inputs)") if more is not None else (a + b, "left + right")
    elif operation == "multiply":
        name = "乘积"
        result, formula = a * b, "left * right"
    elif operation == "annual_return":
        name = "持有期复合年化回报"
        assert years is not None  # validated before resolving the operands
        with localcontext() as context:
            context.prec = 40
            result = valuations.annual_return(a, b, years) * 100
        formula, unit = f"((left / right)^(1 / {years}) - 1) * 100", "%"
    elif operation in ("growth_pct", "change_pct"):
        name = "相对变动率"
        if operation == "growth_pct":
            lp, rp = inputs[0]["period"], inputs[1]["period"]
            if "ref" in inputs[0] and "ref" in inputs[1]:
                same_metric = inputs[0]["ref"] == inputs[1]["ref"]
            else:
                same_metric = (bool(left.get("label") or right.get("label"))
                               and inputs[0]["label"].split("·")[-1] == inputs[1]["label"].split("·")[-1])
            if not same_metric:
                raise valuations.CalculationError("growth_pct 同比须为同一指标：表格两侧取同一 ref，PDF 原数用与披露科目一致的 label")
            dated = re.fullmatch(r"\d{4}-\d{2}-\d{2}", lp)
            if (not dated or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", rp)
                    or lp[4:] != rp[4:] or int(lp[:4]) != int(rp[:4]) + 1):
                hint = f"（对应上年同月日 {int(lp[:4]) - 1:04d}{lp[4:]}）" if dated else ""
                raise valuations.CalculationError(f"growth_pct 收到 left.period={lp}，right.period={rp}；同比要求本期与上年同月日（YYYY-MM-DD）{hint}")
        if b <= 0:
            metric = "同比增速" if operation == "growth_pct" else name
            raise valuations.CalculationError(f"right 基期（{b}）非正数，{metric}不适用")
        result, formula, unit = (a / b - 1) * 100, "(left / right - 1) * 100", "%"
    elif operation in ("ratio", "ratio_pct"):
        name = "比值"
        if b == 0:
            raise valuations.CalculationError("分母为零，不能计算比率")
        result, formula, unit = a / b, "left / right", u0 if scaling else "倍"
        if operation == "ratio_pct":
            name = "比值（百分比）"
            result, formula, unit = result * 100, "left / right * 100", "%"
    else:
        raise valuations.CalculationError("未知计算操作")
    precision = "基于所列输入计算，显示结果四舍五入到两位"
    if any(value.get("value_field") == "values" for value in inputs):
        precision += "；部分输入仅有已保存表值，精度受该表值限制"
    assumptions = []
    for item in inputs:
        for assumption in ([{k: item[k] for k in ("assumption", "value", "unit")}] if "assumption" in item
                           else item.get("assumptions", [])):
            if assumption not in assumptions:
                assumptions.append(deepcopy(assumption))
    if years is not None:
        assumptions.append({"assumption": "指定持有年数；累计现金分红不再投资，非IRR", "value": str(years), "unit": "年"})
    if assumptions:
        precision += "；包含显式假设，不是已披露事实"
    return {"id": f"C.{1 + sum(r['id'].startswith('C.') for r in table)}", "label": name,
            "unit": unit, "values": {"result": str(result.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))},
            "exact_values": {"result": str(result)},
            "calculation": {"operation": operation, "formula": formula, "inputs": inputs, "requested_label": label,
                            "normalized_inputs": normalized_inputs,
                            "precision": precision, **({"assumptions": assumptions} if assumptions else {})}}


def price_changes(table, row):
    """Compute observed-session changes through the same audited calculator as model calls."""
    days = sorted(row["values"])
    changes, gaps = {}, []
    for window in (20, 60, 120):
        if len(days) <= window:
            gaps.append(f"历史不足 {window + 1} 个交易日，无法计算 {window} 日变化")
            continue
        changes[str(window)] = calculate([*table, *changes.values()], label=f"{row['label']}近{window}个交易日变化",
                                          operation="change_pct", left={"ref": row["id"], "period": days[-1]},
                                          right={"ref": row["id"], "period": days[-window - 1]})
    return {"changes": changes, "gaps": gaps}


class ToolInputError(ValueError):
    pass


class ResearchTools:
    def __init__(self, material, conn):
        self.material = material
        self.conn = conn
        self.documents = {"D0": material.doc}
        self.cache = {}
        self.disclosure_cache = {stock_codes.normalize_key(material.code): dict(material.extra.get("catalog", {}))}
        self.financial_cache = {stock_codes.normalize_key(material.code): [r for r in material.table if not r["id"].startswith("C.")]}

    def _register_documents(self, docs: list[sources.Document]) -> dict:
        """Validate a whole search result before adding any document to the held evidence."""
        catalog = self.material.extra["catalog"]
        by_url = {}
        for key, info in catalog.items():
            by_url.setdefault(info["url"], key)
        next_id = max((int(k[1:]) for k in catalog), default=0) + 1
        found, additions = {}, {}
        for doc in docs:
            key = by_url.get(doc.url)
            if key is None:
                key = by_url[doc.url] = f"D{next_id}"
                next_id += 1
                additions[key] = doc
                found[key] = doc.info()
            else:
                previous = found[key] if key in found else catalog[key]
                if field := evidence.identity_conflict(previous, doc.info(), ("code", "period", "url", "sha256"), partial=True):
                    raise evidence.EvidenceError(f"来源 {key} 的 {field} 与既有身份冲突")
                found[key] = previous
        if additions:
            evidence.source_registry(self.material.doc.info(), self.material.pages, self.material.raw_pages,
                                     self.material.extra.get("sources"), catalog | found)
            catalog.update(found)
            self.documents.update(additions)
        return found

    def run(self, name: str, args: dict) -> dict | list:
        if name not in EVIDENCE_TOOLS:
            raise ToolInputError(f"未知工具 {name}")
        try:
            parsed = EVIDENCE_TOOLS[name].model_validate(args)
        except ValidationError as exc:
            error = valuations.CalculationError if name in COMPUTE_TOOLS else ToolInputError
            raise error("$." + validation_message(exc.errors(include_input=False))) from None
        if isinstance(parsed, _ValuationArgs):
            # Frozen rows are the price cache. Check the fiscal years before reusing them.
            return self.valuation(parsed.valuation)
        if "code" in args and name != "commodity":
            try:
                stock_codes.to_tushare_stock_code(args["code"])
            except ValueError as exc:
                raise ToolInputError(str(exc)) from exc
        key = json.dumps([name, args], sort_keys=True, ensure_ascii=False)
        if key not in self.cache:
            # Preserve numeric tokens for exact disclosure checks and Decimal arithmetic.
            self.cache[key] = getattr(self, name)(**args)
        return self.cache[key]

    def _condition_rows(self, rows):
        from a_share_research.industry import validate_rows
        validate_rows(rows, [*self.material.table, *rows])
        existing = {r["id"]: r for r in self.material.table}
        for row in rows:
            if row["id"] in existing:
                old = existing[row["id"]]
                if any(p in old["values"] and old["values"][p] != v for p, v in row["values"].items()):
                    raise sources.SourceError("同一外部序列返回了不同版本，未覆盖已引用数值")
                for field in ("values", "exact_values"):
                    old[field].update(row[field])
            else:
                self.material.table.append(row)
        return rows

    def industry_trend(self, code: str, level: str = TREND_LEVEL):
        from a_share_research.industry import industry_trend
        result = industry_trend(code, level)
        rows = self._condition_rows(result['rows'])
        changes = []
        by_metric = {r['id'].rsplit('.', 1)[-1]: r for r in rows}
        for window in (20, 60, 120):
            # The median is not compared with the cap-weighted index: their style gap can flip the sign.
            for left, right, label in (('weighted', 'benchmark', '行业加权相对中证800差'),
                                       ('weighted_ex', 'benchmark', '同业（剔除本公司）加权相对中证800差'),
                                       ('company', 'median', '本公司相对行业收益中位数差'),
                                       ('company', 'weighted_ex', '本公司相对同业（剔除本公司）加权差')):
                a, b = by_metric.get(f'{left}_{window}'), by_metric.get(f'{right}_{window}')
                if a is None or b is None:  # An industry with no other weighted member has no peer row.
                    continue
                period = next(iter(a['values']))
                changes.append(self.calculate(label=f'{window}交易日{label}', operation='difference',
                                              left={'ref': a['id'], 'period': period}, right={'ref': b['id'], 'period': period}))
        # The full replay inputs stay in material; keep the model-facing response concise.
        result['rows'] = [{**r, 'source': {k: v for k, v in r['source'].items()
                                          if k not in ('dataset', 'eligible', 'sessions', 'members')}} for r in rows]
        return result | {'changes': changes}

    def macro(self, series: str, count: int = conditions.DEFAULT_MACRO_COUNT):
        return self._condition_rows(conditions.macro(series, count))

    def commodities(self, exchange: str = "SHFE"):
        return {"source": "TuShare fut_basic", "retrieved_at": db.now(), "items": conditions.commodities(exchange)}

    def commodity(self, code: str):
        rows = self._condition_rows(conditions.commodity(code))
        row = rows[0]
        result = price_changes(self.material.table, row)
        self.material.table.extend(result["changes"].values())
        return {"rows": rows, **result, "basis": "主力连续收盘（换月未复权），不是现货价格或可实现投资收益"}

    def peers(self, code: str, level: str = PEER_LEVEL):
        result = sources.industry_peers(code, level)
        if len(result["members"]) > 80:
            result |= {"members": result["members"][:80], "truncated": True}
        return result

    def disclosures(self, code: str):
        if code not in self.disclosure_cache:
            self.disclosure_cache[code] = self._register_documents(sources.reports(code))
        return self.disclosure_cache[code]

    def announcements(self, code: str, query: str = "", days: int = sources.DEFAULT_ANNOUNCEMENT_DAYS):
        docs, coverage = sources.announcements(code, query, days)
        found = self._register_documents(docs)
        self.material.extra.setdefault("announcement_searches", []).append({"code": code, **coverage})
        if coverage["truncated"]:
            self.material.extra["gaps"].append(f"{code} 公告检索超过{sources.ANNOUNCEMENT_PAGE_SIZE * sources.ANNOUNCEMENT_MAX_PAGES}条，仅返回部分目录。")
        return {"documents": found, "coverage": coverage}

    def research_methods(self, query: str):
        found = research_methods(self.conn, query, catalog=self.material.extra.get("method_catalog"))
        used = self.material.extra.setdefault("methods_used", [])
        for method in found:
            if method not in used:
                used.append(method)
        return found

    def read_disclosure(self, source: str, query: str = "", page: int = 1, count: int = 3):
        catalog = self.material.extra["catalog"]
        if source not in catalog:
            raise ToolInputError(f"文档 {source} 未列入本次披露目录")
        # Fetch into a candidate: neither a new PDF nor conflicting pages may mutate old evidence.
        doc = deepcopy(self.documents.get(source) or sources.Document(**catalog[source]))
        existing = self.material.source_registry().get(source, {})
        expected = existing.get("document", {})
        if not doc.pages:
            sources.fetch(doc)
        if field := evidence.identity_conflict(expected, doc.info(),
                                               ("code", "period", "url", "sha256", "title", "announced")):
            raise evidence.EvidenceError(f"来源 {source} 的 {field} 与已存证据冲突，未合并新页")
        if expected.get("retrieved_at"):
            doc.retrieved_at = expected["retrieved_at"]
        self.documents[source] = doc
        if page > len(doc.pages):
            raise ToolInputError(f"文档只有 {len(doc.pages)} 页")
        terms = [re.sub(r"\s+", "", t) for t in query.split() if t]
        hits = [i + 1 for i, text in enumerate(doc.pages)
                if terms and (squashed := re.sub(r"\s+", "", text)) and all(t in squashed for t in terms)]
        selected = [p for p in hits if p >= page][:count] if terms else list(range(page, min(page + count, len(doc.pages) + 1)))
        # Persist default-unit pages as evidence but return only their declaration lines.
        defaults = _default_unit_pages(doc.pages, selected, existing.get("pages", {}))
        held = [*selected, *defaults]
        pages = {n: doc.pages[n - 1] for n in held}
        raw_pages = {n: doc.raw_pages[n - 1] for n in held}
        for mode, addition in (("pages", pages), ("raw_pages", raw_pages)):
            old = existing.get(mode, {})
            if any(n in old and evidence.normalize_page(old[n]) != evidence.normalize_page(text)
                   for n, text in addition.items()):
                raise evidence.EvidenceError(f"来源 {source} 的已读页内容冲突，未合并新页")
            # Held pages keep their stored text (cited quotes stay put); only spacing may differ.
            addition.update({n: old[n] for n in addition if n in old})
        # Validate source identity before committing any page or document metadata.
        candidate = deepcopy(self.material.extra["sources"])
        if source != "D0":
            candidate[source] = {"document": doc.info(),
                                 "pages": existing.get("pages", {}) | pages,
                                 "raw_pages": existing.get("raw_pages", {}) | raw_pages}
        evidence.source_registry(doc.info() if source == "D0" else self.material.doc.info(),
                                 self.material.pages, self.material.raw_pages, candidate, catalog)
        self.documents[source] = doc
        if source == "D0":
            self.material.doc = doc
            self.material.pages.update(pages)
            self.material.raw_pages.update(raw_pages)
        else:
            self.material.extra["sources"][source] = candidate[source]
        return {"source": source, "document": doc.info(), "total_pages": len(doc.pages),
                "matched_pages": hits[:60], "pages": {n: pages[n] for n in selected},
                **({"unit_pages": defaults} if defaults else {}),
                "unit_hints": unit_hints(self.material.source_registry()[source]["pages"], selected)}

    def financials(self, code: str):
        if code in self.financial_cache:
            return self.financial_cache[code]
        fin = sources.financials(code)
        if str(fin["income"].sort_values("end_date")["comp_type"].iloc[-1]) != "1":
            raise sources.SourceError("金融公司不适用当前财务口径")
        try:
            dividends = sources.dividends(code)
        except sources.SourceError:
            # The peer table still carries M.dv_ttm; its basis note names the missing dividend records.
            log.warning("peer %s dividends unavailable", code, exc_info=True)
            dividends = None
        table = financial_table(fin, sources.valuation(code), dividends)
        name = sources.company(code)["zwjc"]
        for row in table:
            row["id"] = f"P{code}." + row["id"]
            row["label"] = name + "·" + row["label"]
            row["source"] = {"provider": "TuShare", "code": code, "name": name, "retrieved_at": db.now()}
        self.material.table.extend(table)
        self.financial_cache[code] = table
        return table

    def calculate(self, **args):
        try:
            row = calculate(self.material.table, **args, material=self.material)
        except DecimalException as exc:
            raise valuations.CalculationError("计算超出可表示的数值范围") from exc
        self.material.table.append(row)
        return row

    def valuation(self, valuation: valuations.Priced):
        if errors := valuations.pricing_problems(valuation, self.material.table):
            raise valuations.CalculationError("；".join(errors))
        priced = valuation.model_dump()
        if existing := [r for r in self.material.table
                        if (r.get("calculation") or {}).get("operation") == valuations.PROGRAM_OPERATION
                        and r["calculation"].get("valuation") == priced]:
            return existing
        rows = valuations.program_rows(priced, self.material.table, self.material.market_date)
        self.material.table.extend(rows)
        return rows


def workspace_digest(conn, run_id: int, snapshot: dict) -> str:
    """Bind a restart to this request, run identity and the evidence saved in the same database write."""
    run = conn.execute("SELECT id, company_key, intent, request, started_at, identity FROM runs WHERE id=?",
                       (run_id,)).fetchone()
    return hashlib.sha256(json.dumps([tuple(run), snapshot], ensure_ascii=False).encode()).hexdigest()


class EvidenceSession:
    """Execute research tools and persist their evidence and trace against a single run."""

    def __init__(self, conn, run_id: int, material):
        self.conn, self.run_id, self.material = conn, run_id, material
        material.extra.setdefault("catalog", {"D0": material.doc.info()})
        material.extra.setdefault("sources", {})
        material.extra.setdefault("gaps", [])
        self.traces = material.extra.setdefault("tools", [])
        self.toolkit = ResearchTools(material, conn)
        self.failures = {}
        self._dirty = False
        self.manifest: dict | None = None

    def _state_key(self):
        return (
            tuple(row["id"] for row in self.material.table),
            len(self.material.pages),
            tuple(sorted((k, len(v["pages"])) for k, v in self.material.extra.get("sources", {}).items())),
            len(self.material.extra.get("catalog", {})),
        )

    def _record(self, name, args, stage, result, failed, started):
        self.traces.append({"tool": name, "arguments": args, "result": result, "error": failed,
                            "stage": stage, "seconds": round(time.monotonic() - started, 3)})
        self._dirty = True

    def flush(self, *, manifest: dict | None = None) -> None:
        """Bind the submitted files, remaining budget and evidence in one snapshot."""
        if manifest is not None:
            self.manifest = manifest
        elif not self._dirty:
            return
        snapshot = self.material.snapshot()
        if self.manifest:
            snapshot["workspace"] = self.manifest.copy()
            snapshot["workspace"]["digest"] = workspace_digest(self.conn, self.run_id, snapshot)
        db.save_material(self.conn, self.run_id, snapshot)
        self._dirty = False

    def call(self, name: str, args: dict, stage: str) -> tuple[dict, bool]:
        started = time.monotonic()
        key = (json.dumps([name, args], sort_keys=True, ensure_ascii=False), self._state_key())
        if key in self.failures:
            return {"result": self.failures[key]}, True
        failed = False
        try:
            result = self.toolkit.run(name, args)
        except evidence.EvidenceError as exc:
            self._record(name, args, stage, {"error": str(exc)}, True, started)
            raise
        except (ToolInputError, conditions.CommodityError, sources.SourceError,
                ProviderTransportError, valuations.CalculationError) as exc:
            result, failed = {"error": market.redact_error(exc)}, True
            self.failures[key] = result
            if isinstance(exc, (conditions.CommodityError, ToolInputError)):
                return {"result": result}, True
            if isinstance(exc, (sources.SourceError, ProviderTransportError)) and name not in COMPUTE_TOOLS:
                gap = f"{name}：{result['error']}"
                if gap not in self.material.extra["gaps"]:
                    self.material.extra["gaps"].append(gap)
        self._record(name, args, stage, result, failed, started)
        return {"result": result}, failed
