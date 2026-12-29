"""Turn a research memo and its decision values into the canonical report that checking already verifies.

The memo is free prose with five required level-2 headings. Citations are short markers the host resolves
against the frozen material: [D1 p3 L5-7] becomes a quote of exactly those stored lines, [T.revenue 2026-09-30]
and [C.4] become table citations. The resulting entries go through checking.check unchanged, so numbers must sit in the cited
lines, rows or calculations, or restate the report's own decision values.
"""
import re
from dataclasses import dataclass, field

from a_share_research import evidence
from a_share_research.core.market_data import QUARTER_ENDS
from a_share_research.material import METRICS, Material
from a_share_research.report import VERDICTS
from a_share_research.workspace import MAX_LINES, page_text

HEADINGS = {"summary": "结论", "stance": "立场", "valuation": "估值", "risks": "风险",
            "checkpoints": "检查点", "answer": "回答"}
BRACKET = re.compile(r"\[([^\[\]\n]{1,300})\]")
LINE_CITE = re.compile(r"(D\d+)\s*p(\d+)\s*L(\d+)(?:\s*[-–~]\s*L?(\d+))?")
REF_CITE = re.compile(r"((?:[TMCX]|P\d{6})\.[^\s;；,，]+)(?:\s+([^\s;；,，]+))?")
HEADING = re.compile(r"^##\s+(.+?)\s*$", re.M)
LIST_ITEM = re.compile(r"^\s*(?:[-*•]|\d{1,2}[.、)])\s+")
SENTENCE = re.compile(r"[^。！？!?\n]+[。！？!?]*")
STATEMENT_REF = re.compile(r"(?:P\d{6}\.)?T\.([a-z_]+?)(_q)?")
BALANCES = {key for key, _, _, statement, *_ in METRICS if statement == "balance"} | {
    "bps", "debt_ratio", "minority_equity", "invested_capital"}
FLOWS = {key for key, *_ in METRICS} - BALANCES | {"ebit", "roic"}
CUMULATIVE = ("一季度", "上半年", "前三季度", "全年")
# A calculation operand cites one table line; its column periods and units stand in the lines above it.
HEADER_LINES = 8


@dataclass
class Entry:
    where: str
    text: str  # markers removed
    raw: str
    cites: list[dict]


@dataclass
class Parsed:
    draft: dict
    entries: list[Entry] = field(default_factory=list)
    uncited: list[Entry] = field(default_factory=list)
    problems: list[dict] = field(default_factory=list)


def parse_marks(raw: str, material: Material) -> tuple[str, list[dict], list[str]]:
    """(text without markers, resolved citations, errors)."""
    cites, errors = [], []

    def replace(match: re.Match) -> str:
        parts = [p.strip() for p in re.split(r"[;；]", match[1]) if p.strip()]
        if not any(re.match(r"D\d+|(?:[TMCX]|P\d{6})\.", part) for part in parts):
            return match[0]
        for part in parts:
            if m := LINE_CITE.fullmatch(part):
                cite, error = _line_cite(m, material)
                if error:
                    errors.append(error)
                else:
                    cites.append(cite)
            elif m := REF_CITE.fullmatch(part):
                cites.append({"ref": m[1]} | ({"period": m[2]} if m[2] else {}))
            else:
                errors.append(f"引用标记「[{match[1]}]」中的「{part}」格式无效；用 [D1 p3 L5-7]、[T.revenue 2026-09-30] 或 [C.4]")
        return ""

    text = BRACKET.sub(replace, raw)
    return re.sub(r"[ \t]{2,}", " ", text).strip(), cites, errors


def _line_cite(m: re.Match, material: Material) -> tuple[dict | None, str | None]:
    source, page, first = m[1], int(m[2]), int(m[3])
    last = int(m[4] or first)
    label = f"[{m[0]}]"
    text = page_text(material, source, page)
    if text is None:
        return None, f"{label}：{source} 第 {page} 页不在工作区原文中"
    if last - first + 1 > MAX_LINES:
        return None, f"{label}：一次最多引 {MAX_LINES} 行"
    quote = evidence.cited_lines(text, first, last)
    if quote is None:
        return None, f"{label}：{source} 第 {page} 页没有第 {first}–{last} 行"
    if len(re.sub(r"\s+", "", quote)) < evidence.MIN_QUOTE:
        return None, f"{label}：所引行不足 {evidence.MIN_QUOTE} 字"
    return {"source": source, "page": page, "first": first, "last": last, "quote": quote}, None


def _sections(memo: str) -> tuple[str, list[tuple[str, str]]]:
    """(text before the first heading, [(heading, body)])."""
    marks = list(HEADING.finditer(memo))
    head = memo[:marks[0].start()] if marks else memo
    return head, [(m[1], memo[m.end():marks[i + 1].start() if i + 1 < len(marks) else len(memo)])
                  for i, m in enumerate(marks)]


def _required_name(title: str, names: tuple[str, ...]) -> str | None:
    return next((name for name in names if title.startswith(name)), None)


def _paragraphs(body: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]


def _items(body: str) -> list[str]:
    """List items (with their continuation lines); prose outside a list is one item per paragraph."""
    items: list[str] = []
    current: list[str] | None = None
    for line in body.splitlines():
        if LIST_ITEM.match(line):
            if current:
                items.append("\n".join(current))
            current = [LIST_ITEM.sub("", line, count=1)]
        elif not line.strip():
            if current:
                items.append("\n".join(current))
            current = None
        elif current is not None:
            current.append(line.strip())
        else:
            current = [line.strip()]
    if current:
        items.append("\n".join(current))
    return [i.strip() for i in items if i.strip()]


LEADING_MARKS = re.compile(r"^(?:\s*\[[^\[\]\n]{1,300}\])+[\s。；！？!?，,]*")


def _sentences(body: str) -> list[str]:
    """Sentences; markers written after a sentence's stop belong to that sentence, not the next one."""
    out: list[str] = []
    for paragraph in _paragraphs(body):
        for line in paragraph.splitlines():
            line = LIST_ITEM.sub("", line, count=1)
            for piece in SENTENCE.findall(line):
                if out and (lead := LEADING_MARKS.match(piece)):
                    out[-1] += lead.group(0).rstrip()
                    piece = piece[lead.end():]
                if piece.strip():
                    out.append(piece.strip())
    return out


class MemoParser:
    def __init__(self, material: Material):
        self.material = material
        self.entries: list[Entry] = []
        self.uncited: list[Entry] = []
        self.problems: list[dict] = []

    def entry(self, where: str, raw: str) -> Entry | None:
        """A checked sentence; one without a marker goes to the needs-a-source question."""
        text, cites, errors = parse_marks(raw, self.material)
        self.problems += [{"where": where, "problem": e, "excerpt": raw[:120]} for e in errors]
        item = Entry(where, text, raw, cites)
        (self.entries if cites else self.uncited).append(item)
        return item if cites or evidence.checked_numbers(text) else None

    def item(self, where: str, raw: str) -> Entry:
        """A list item or section published as one entry, checked and classified sentence by sentence:
        a fact and the forecast or condition after it in the same item are judged separately."""
        for sentence in _sentences(raw):
            self.entry(where, sentence)
        text, cites, _ = parse_marks(raw, self.material)
        return Entry(where, text, raw, cites)


def parse(memo: str, decision: dict, material: Material) -> Parsed:
    """Resolve the frozen text in document order. Each paragraph has one stable memo[n] location."""
    parser = MemoParser(material)
    names = {title: key for key, title in HEADINGS.items() if key != "answer" or material.question}
    head, sections = _sections(memo)
    index: list[dict] = []
    claims: dict[str, list[dict]] = {"body": [], "answer": []}
    groups: dict[str, list[dict]] = {}
    for title, text in [("", head), *sections]:
        name = _required_name(title, tuple(names))
        section = names[name] if name and names[name] not in groups else "body"
        group = groups.setdefault(section, [])
        paragraphs = _items(text) if section in ("risks", "checkpoints") else _paragraphs(text)
        for i, raw in enumerate(paragraphs):
            if section in ("body", "summary", "answer"):
                # Keep prose in the paragraph index. Each factual sentence must stand on its own evidence.
                key = "answer" if section == "answer" else "body"
                for sentence in _sentences(raw):
                    if entry := parser.entry(f"{key}[{len(claims[key])}]", sentence):
                        claims[key].append({"text": entry.text, "cites": entry.cites})
                clean, cites, _ = parse_marks(raw, material)
            else:
                where = section if section in ("stance", "valuation") else f"{section}[{i}]"
                entry = parser.item(where, raw)
                clean, cites = entry.text, entry.cites
            item = {"text": clean, "cites": cites}
            group.append(item)
            paragraph = {"section": section, **item}
            if title and not i:
                paragraph["heading"] = title
            if section in ("risks", "checkpoints"):
                paragraph["ordinal"] = i
            index.append(paragraph)
    missing = [name for name, key in names.items() if key not in groups]
    if missing:
        parser.problems.append({"where": "memo", "problem": f"report.md 缺少二级标题：{'、'.join('## ' + n for n in missing)}"})

    def whole(section: str) -> dict:
        items = groups.get(section, [])
        return {"text": "\n\n".join(item["text"] for item in items), "cites": [c for item in items for c in item["cites"]]}

    checkpoints = groups.get("checkpoints", [])
    for forecast in decision.get("forecasts") or []:
        target = forecast["checkpoint"] - 1
        if not 0 <= target < len(checkpoints):
            parser.problems.append({"where": "decision.forecasts", "problem": f"forecasts 指向第 {forecast['checkpoint']} 条检查点，但 ## {HEADINGS['checkpoints']} 只有 {len(checkpoints)} 条"})
            continue
        if "forecast" in checkpoints[target]:
            parser.problems.append({"where": "decision.forecasts", "problem": f"第 {target + 1} 条检查点的预测重复"})
            continue
        checkpoints[target]["forecast"] = {k: v for k, v in forecast.items() if k != "checkpoint"}
    conclusion = groups.get("summary")
    summary = conclusion[0]["text"] if conclusion else ""
    if conclusion is not None and not summary.strip():
        parser.problems.append({"where": "summary", "problem": "结论首段缺少理由"})
    # An explicit rating label duplicates a decision field, irrespective of the chosen rating.
    elif re.split("[:：]", summary, maxsplit=1)[0].strip() in VERDICTS:
        parser.problems.append({"where": "summary", "problem": "结论首段重复了 decision.verdict 的评级标签"})
    draft: dict = {"verdict": decision["verdict"], "summary": summary,
                   "memo": memo, "evidence_index": index, "gaps": decision.get("gaps", []),
                   "risks": groups.get("risks", []), "body": claims["body"], "checkpoints": checkpoints,
                   "stance": decision["stance"] | whole("stance")}
    priced = decision["valuation"]
    if "not_priced" in priced:
        draft["valuation"] = priced | {"not_priced": whole("valuation")}
    else:
        draft["valuation"] = priced | {"rationale": groups.get("valuation", [])}
    if "answer" in groups:
        draft["answer"] = claims["answer"]
    if "prior_status" in decision:
        draft["prior_status"] = []
        for i, item in enumerate(decision["prior_status"]):
            text, cites, errors = parse_marks(item["text"], material)
            parser.problems += [{"where": f"prior_status[{i}]", "problem": e} for e in errors]
            status = {"ref": item["ref"], "status": item["status"], "text": text}
            if cites:
                status["cites"] = cites
                parser.entries.append(Entry(f"prior_status[{i}]", text, item["text"], cites))
            draft["prior_status"].append(status)
    if "sources" in decision:
        registry = material.source_registry()
        draft["sources"] = [{"id": s["id"], "url": (registry.get(s["id"]) or {}).get("document", {}).get("url", ""),
                             "disposition": s["disposition"]} for s in decision["sources"]]
    return Parsed(draft, parser.entries, parser.uncited, parser.problems)


def issue_locations(index: list[dict], cites: list[dict]) -> list[int]:
    """Locate review evidence by overlapping lines or a shared row and period, never by prose."""
    def overlaps(left: dict, right: dict) -> bool:
        if "ref" in left or "ref" in right:
            return left.get("ref") == right.get("ref") and (
                not left.get("period") or not right.get("period") or left["period"] == right["period"])
        return (left["source"] == right["source"] and left["page"] == right["page"]
                and left["first"] <= right["last"] and right["first"] <= left["last"])

    return [i for i, item in enumerate(index) if any(overlaps(c, r) for c in item["cites"] for r in cites)]


def _period(ref: str, period: str) -> str:
    """Name what a statement date covers: the same date ends a cumulative flow, a single quarter or a balance."""
    metric = STATEMENT_REF.fullmatch(ref)
    if period[5:] not in QUARTER_ENDS:
        return period
    year, quarter = period[:4], QUARTER_ENDS.index(period[5:])
    if metric and metric[2]:
        return f"{year}年第{'一二三四'[quarter]}季度单季（{period}）"
    if metric and metric[1] in BALANCES:
        return f"{period} 期末"
    if metric and metric[1] in FLOWS or ref.startswith(("X.forecast.", "X.express.")):
        return f"{year}年{CUMULATIVE[quarter]}累计（{period}）"
    return period


def _subject(ref: str, material: Material) -> str:
    """Peer and industry labels already carry their name; the company's own rows do not."""
    return f"{material.name}·" if ref.startswith(("T.", "M.")) else ""


def _operand_text(item: dict, titles: dict[str, str], material: Material) -> str:
    """One input of a calculation with its own source. The author's label and period are claims, not evidence."""
    value = f"{item.get('value', '')}{item.get('unit', '')}"
    if "assumption" in item:
        return f"{value}，作者假设「{item['assumption']}」"
    if "quote" not in item:
        ref, period = item.get("ref", ""), item.get("period", "")
        return f"{value}，[{ref}] {_subject(ref, material)}{item.get('label', '')}" + (f"，{_period(ref, period)}" if period != "result" else "")
    source, page, line = item["source"], item["page"], item.get("line", 1)
    above = evidence.cited_lines(page_text(material, source, page) or "", max(1, line - HEADER_LINES), line - 1)
    return (f"{value}，作者标注「{item.get('label', '')}，{item.get('period', '')}」，"
            f"{source}《{titles.get(source, '')}》第{page}页原文：{item['quote']}" + (f"\n  上文：{above}" if above else ""))


def evidence_text(cites: list[dict], material: Material) -> str:
    """What the classifier reads as support: cited lines, the cited table periods, and calculations down to
    the source of every input, so it can judge what a figure measures without redoing the arithmetic."""
    rows = {r["id"]: r for r in material.table}
    titles: dict[str, str] = {}
    for key, source in material.source_registry().items():
        doc = source["document"]
        titles[key] = " ".join(filter(None, (doc.get("name"), doc.get("title"))))
    parts, shown = [], set()
    pending = list(cites)
    for cite in pending:  # grows with the calculations that a cited one builds on
        if "quote" in cite:
            parts.append(f"{cite['source']}《{titles.get(cite['source'], '')}》第{cite['page']}页原文：{cite['quote']}")
            continue
        ref, row = cite["ref"], rows.get(cite["ref"])
        values = (row or {}).get("values", {})
        period = cite.get("period") if cite.get("period") in values else None
        if row is None or (ref, period) in shown:
            continue
        shown.add((ref, period))
        text = "；".join(str(v) if k == "result" else f"{_period(ref, k)} {v}"
                        for k, v in values.items() if period in (None, k))
        parts.append(f"[{ref}] {_subject(ref, material)}{row.get('label', '')}（{row.get('unit', '')}）：{text}")
        if calc := row.get("calculation"):
            formula, inputs = calc.get("formula", ""), calc.get("inputs", [])
            names = ["left", "right"] if "left" in formula else []
            parts[-1] += f"（程序已验算：{formula}）"
            for i, item in enumerate(inputs):
                name = names[i] if i < len(names) else f"输入{i + 1}"
                parts.append(f"  {name}：{_operand_text(item, titles, material)}")
            pending += [{"ref": i["ref"]} for i in inputs if i.get("ref", "").startswith("C.")]
    return "\n".join(parts)
