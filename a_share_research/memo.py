"""Turn a research memo and its decision values into the canonical report that checking already verifies.

The memo is free prose with five required level-2 headings. Citations are short markers the host resolves
against the frozen material: [D1 p3 L5-7] becomes a quote of exactly those stored lines, [T.revenue 2026-09-30]
and [C.4] become table citations, and [假设] marks a stated assumption. The resulting entries go through
checking.check unchanged, so numbers must sit in the cited lines, rows or calculations.
"""
import re
from dataclasses import dataclass, field

from a_share_research import evidence
from a_share_research.checking import ASSUMPTION_MARK
from a_share_research.material import Material
from a_share_research.workspace import cited_lines, page_text

REQUIRED = ("结论", "立场", "估值", "风险", "检查点")
ANSWER = "回答"
BRACKET = re.compile(r"\[([^\[\]\n]{1,300})\]")
LINE_CITE = re.compile(r"(D\d+)\s*p(\d+)\s*L(\d+)(?:\s*[-–~]\s*L?(\d+))?")
REF_CITE = re.compile(r"((?:[TMCX]|P\d{6})\.[^\s;；,，]+)(?:\s+([^\s;；,，]+))?")
ASSUMED = "假设"
HEADING = re.compile(r"^##\s+(.+?)\s*$", re.M)
LIST_ITEM = re.compile(r"^\s*(?:[-*•]|\d{1,2}[.、)])\s+")
SENTENCE = re.compile(r"[^。！？!?\n]+[。！？!?]*")
# A comparison or derived figure is not a direct reading of one line; the classifier is unreliable there.
COMPARISON = re.compile(r"高于|低于|超过|超出|不及|快于|慢于|大于|小于|多于|少于|领先|落后|优于|弱于|强于|相当于|占比|倍于|降幅小|降幅大|增幅小|增幅大")
MAX_LINES = 20


@dataclass
class Entry:
    where: str
    text: str  # markers removed
    raw: str
    cites: list[dict]
    assumed: bool = False


@dataclass
class Parsed:
    draft: dict
    entries: list[Entry] = field(default_factory=list)
    uncited: list[Entry] = field(default_factory=list)
    problems: list[dict] = field(default_factory=list)


def parse_marks(raw: str, material: Material) -> tuple[str, list[dict], bool, list[str]]:
    """(text without markers, resolved citations, has [假设], errors)."""
    cites, errors, assumed = [], [], False

    def replace(match: re.Match) -> str:
        nonlocal assumed
        parts = [p.strip() for p in re.split(r"[;；]", match[1]) if p.strip()]
        if not parts or not _is_marker(parts[0]):
            return match[0]
        for part in parts:
            if part == ASSUMED:
                assumed = True
            elif m := LINE_CITE.fullmatch(part):
                cite, error = _line_cite(m, material)
                if error:
                    errors.append(error)
                else:
                    cites.append(cite)
            elif m := REF_CITE.fullmatch(part):
                cites.append({"ref": m[1]} | ({"period": m[2]} if m[2] else {}))
            else:
                errors.append(f"引用标记「[{match[1]}]」中的「{part}」格式无效；用 [D1 p3 L5-7]、[T.revenue 2026-09-30]、[C.4] 或 [假设]")
        return ""

    text = BRACKET.sub(replace, raw)
    return re.sub(r"[ \t]{2,}", " ", text).strip(), cites, assumed, errors


def _is_marker(part: str) -> bool:
    return part == ASSUMED or bool(LINE_CITE.fullmatch(part) or REF_CITE.fullmatch(part))


def _line_cite(m: re.Match, material: Material) -> tuple[dict | None, str | None]:
    source, page, first = m[1], int(m[2]), int(m[3])
    last = int(m[4] or first)
    label = f"[{m[0]}]"
    text = page_text(material, source, page)
    if text is None:
        return None, f"{label}：{source} 第 {page} 页不在工作区原文中"
    if last - first + 1 > MAX_LINES:
        return None, f"{label}：一次最多引 {MAX_LINES} 行，请只引支撑该句的行"
    quote = cited_lines(text, first, last)
    if quote is None:
        return None, f"{label}：{source} 第 {page} 页没有第 {first}–{last} 行"
    if len(re.sub(r"\s+", "", quote)) < evidence.MIN_QUOTE:
        return None, f"{label}：所引行不足 {evidence.MIN_QUOTE} 字，请连同写明指标名称的行一起引用"
    return {"source": source, "page": page, "quote": quote}, None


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
    def __init__(self, material: Material, decision: dict):
        self.material = material
        self.machine_values = _machine_values(decision)
        self.entries: list[Entry] = []
        self.uncited: list[Entry] = []
        self.problems: list[dict] = []

    def entry(self, where: str, raw: str) -> Entry | None:
        """A checked sentence; prose with neither a marker nor a figure only goes to the needs-a-source question."""
        text, cites, assumed, errors = parse_marks(raw, self.material)
        self.problems += [{"where": where, "problem": e, "excerpt": raw[:120]} for e in errors]
        item = Entry(where, text, raw, cites, assumed)
        if assumed and not cites:
            # A stated assumption carries no evidence; figures in it come from calculate's assumption inputs.
            if not ASSUMPTION_MARK.search(text):
                self.problems.append({"where": where, "excerpt": raw[:120],
                                      "problem": "标 [假设] 的句子须在句中写明假设或测算条件（如“假设……”“若……”）"})
            elif any(evidence.figure_support(f, self.machine_values) is None for f in evidence.checked_numbers(text)):
                self.problems.append({"where": where, "excerpt": raw[:120], "problem": (
                    "假设句中不在 decision.json 里的数字须用 calculate 的 assumption 输入测算后引用其 C.n（可与 [假设] 并列）")})
            return None
        if not cites and not evidence.checked_numbers(text):
            self.uncited.append(item)
            return None
        self.entries.append(item)
        return item

    def item(self, where: str, raw: str) -> Entry:
        """A list item or section published as one entry, checked and classified sentence by sentence:
        a fact and the forecast or condition after it in the same item are judged separately."""
        for sentence in _sentences(raw):
            self.entry(where, sentence)
        text, cites, assumed, _ = parse_marks(raw, self.material)
        return Entry(where, text, raw, cites, assumed)

    def claims(self, section: str, raws: list[str], *, items: bool = False) -> list[dict]:
        """Checked entries of one section; `where` is the entry's index in the published list."""
        out = []
        for raw in raws:
            where = f"{section}[{len(out)}]"
            if entry := (self.item(where, raw) if items else self.entry(where, raw)):
                out.append({"text": entry.text, "cites": entry.cites})
        return out


def _machine_values(decision: dict) -> list[evidence.SupportCandidate]:
    """Figures the host already validates in decision.json; prose may restate them as assumptions."""
    valuation = decision.get("valuation") or {}
    values = [valuation.get("payout_pct")]
    for scenario in (valuation.get("scenarios") or {}).values():
        values += [*scenario.get("profit", []), scenario.get("exit_pe"), scenario.get("probability")]
    for forecast in decision.get("forecasts") or []:
        values += [forecast.get("low"), forecast.get("high"), forecast.get("confidence")]
    values.append(((decision.get("stance") or {}).get("add_trigger") or {}).get("value"))
    return [evidence.SupportCandidate(float(v)) for v in values
            if isinstance(v, (int, float)) and not isinstance(v, bool)]


def parse(memo: str, decision: dict, material: Material) -> Parsed:
    """Canonical report for checking.check, plus the entries to classify. Structural gaps are problems."""
    parser = MemoParser(material, decision)
    question = bool(material.extra.get("question"))
    names = REQUIRED + ((ANSWER,) if question else ())
    head, sections = _sections(memo)
    found: dict[str, str] = {}
    body_raw = [head] if head.strip() else []
    for title, text in sections:
        name = _required_name(title, names)
        if name and name not in found:
            found[name] = text
        else:
            body_raw.append(text)
    missing = [n for n in names if n not in found]
    if missing:
        parser.problems.append({"where": "memo", "problem": f"report.md 缺少二级标题：{'、'.join('## ' + n for n in missing)}"})
    conclusion = _paragraphs(found.get("结论", ""))
    summary_text = parse_marks(conclusion[0], material)[0] if conclusion else ""
    body = parser.claims("body", [s for p in (conclusion + body_raw) for s in _sentences(p)])
    risks = parser.claims("risks", _items(found.get("风险", "")), items=True)
    checkpoints = []
    for i, raw in enumerate(_items(found.get("检查点", ""))):
        entry = parser.item(f"checkpoints[{i}]", raw)
        checkpoints.append({"text": entry.text, "cites": entry.cites})
    for forecast in decision.get("forecasts") or []:
        index = forecast["checkpoint"] - 1
        if not 0 <= index < len(checkpoints):
            parser.problems.append({"where": "decision.forecasts", "problem": f"forecasts 指向第 {forecast['checkpoint']} 条检查点，但 ## 检查点 只有 {len(checkpoints)} 条"})
            continue
        checkpoints[index]["forecast"] = {k: v for k, v in forecast.items() if k != "checkpoint"}
    draft: dict = {"verdict": decision["verdict"], "summary": summary_text, "gaps": decision.get("gaps") or [],
                   "risks": risks, "body": body, "checkpoints": checkpoints}
    valuation_text = found.get("估值", "")
    priced = decision["valuation"]
    if "not_priced" in priced:
        entry = parser.item("valuation", valuation_text.strip())
        draft["valuation"] = {"not_priced": {"text": entry.text, "cites": entry.cites}, "next_evidence": priced["next_evidence"]}
    else:
        draft["valuation"] = priced | {"rationale": parser.claims("valuation.rationale", _sentences(valuation_text))}
    stance_raw = found.get("立场", "").strip()
    entry = parser.item("stance", stance_raw)
    draft["stance"] = {"action": decision["stance"]["action"], "text": entry.text, "cites": entry.cites}
    if "add_trigger" in decision["stance"]:
        draft["stance"]["add_trigger"] = decision["stance"]["add_trigger"]
    if question:
        draft["answer"] = parser.claims("answer", _sentences(found.get(ANSWER, "")))
    if "prior_status" in decision:
        draft["prior_status"] = []
        for i, item in enumerate(decision["prior_status"]):
            text, cites, _, errors = parse_marks(item["text"], material)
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


def is_direct(entry: Entry) -> bool:
    """A single-reading fact: no calculation, assumption, condition or comparison involved."""
    return not entry.assumed and not ASSUMPTION_MARK.search(entry.text) and not COMPARISON.search(entry.text) and not any(
        str(c.get("ref", "")).startswith("C.") for c in entry.cites)


def evidence_text(cites: list[dict], material: Material) -> str:
    """What the classifier reads as support: cited lines, the cited table periods, calculation results."""
    rows = {r["id"]: r for r in material.table}
    parts = []
    for cite in cites:
        if "quote" in cite:
            parts.append(f"{cite['source']}第{cite['page']}页原文：{cite['quote']}")
            continue
        row = rows.get(cite["ref"])
        if row is None:
            continue
        values = row.get("values", {})
        if cite.get("period") in values:
            values = {cite["period"]: values[cite["period"]]}
        shown = "；".join(f"{k} {v}" for k, v in values.items())
        calc = row.get("calculation")
        detail = f"（计算：{calc.get('formula', '')}；输入：" + "；".join(
            f"{i.get('label', '')} {i.get('value', '')}{i.get('unit', '')}" for i in calc.get("inputs", [])) + "）" if calc else ""
        parts.append(f"[{cite['ref']}] {row.get('label', '')}（{row.get('unit', '')}）：{shown}{detail}")
    return "\n".join(parts)
