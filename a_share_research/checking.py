"""Mechanical report checks: structure, citations and figures against the material."""

import re
from datetime import date
from decimal import Decimal

from pydantic import TypeAdapter, ValidationError

from a_share_research import agenda, evidence, forecasts, stance as stances, valuation
from a_share_research.core import stock_codes
from a_share_research.core.json_schema import validation_message
from a_share_research.evidence import (
    CheckedFigure, SupportCandidate, checked_numbers as _checked_numbers,
    normalize_currency_unit as _normalize_currency_unit, supported as _supported,
    supported_figure as _supported_figure,
)
from a_share_research.material import Material
from a_share_research.report import SourceDoc, VERDICTS, citing_items

SECTIONS = {"risks": "主要风险与反证", "business": "业务", "financial": "财务"}
REF_IN_TEXT = re.compile(r"(?<![A-Za-z])(?:[TM]\.[a-z_]+|C\.\d+|P\d{6}\.[TM]\.[a-z_]+|X\.(?:forecast|express)\.\d{6})")


def _without_codes(text: str, material: Material) -> str:
    """Stock codes are identifiers, not figures: drop them rather than accept them as supported values."""
    codes = {stock_codes.normalize_key(material.code)} | {r["id"][1:7] for r in material.table if re.match(r"^P\d{6}\.", r["id"])}
    codes = sorted(c for c in codes if c.isdigit())
    return re.sub(r"(?<!\d)(?:" + "|".join(codes) + r")(?!\d)", " ", text) if codes else text


WINDOW_LIST = re.compile(r"(?<![\d.])(\d+(?:\s*[、,，/和及]\s*\d+)*)\s*个?交易日")
INDEX_NAME = re.compile(r"(?:中证|沪深|上证|深证|国证|创业板|科创)\d+")
REPORT_ID = re.compile(r"(?:报告|report)\s*#?\s*\d+", re.I)
# Page references ("第11—12页") and product/project codes ("HDM1002", "GLP-1") are identifiers, not figures.
# Currency prefixes stay figures so "RMB100亿" still needs a source.
PAGE_REF = re.compile(r"第\s*\d+(?:\s*[、,，和及至~—–-]+\s*\d+)*\s*页")
# A code has at least two letters, is not a currency or ratio label, and is not followed by a unit.
CODE_TOKEN = re.compile(
    r"(?<![A-Za-z0-9.])(?!(?:RMB|CNY|USD|US|HKD|HK|EUR|JPY|GBP|ROE|ROA|ROIC|PE|PB|PS|EPS|BPS|DPS|TTM)-?\d)"
    r"[A-Za-z]{2,}-?\d[A-Za-z0-9-]*(?![.\d]|\s*(?:%|％|倍|(?:万亿|亿|万)?元|个百分点|美元|港元))", re.I)
_VALUE = r"(?P<value>[-−+]?\d[\d,]*(?:\.\d+)?)(?![\d.,])\s*"
_UNIT = r"(?P<unit>(?:万亿|亿|万)?元|个百分点|[%％]|倍|天|(?!\s*[\w%％]))"
QUESTION_THRESHOLD = re.compile(
    r"(?:阈值|门槛|低于|高于|不低于|不高于|小于|大于|不小于|不大于|超过|跌破|突破|[<>≤≥]=?)\s*" + _VALUE + _UNIT)
# The same threshold written with a trailing comparative: "保持在150亿元以上".
TRAILING_THRESHOLD = re.compile(_VALUE + r"(?P<unit>(?:万亿|亿|万)?元|个百分点|[%％]|倍|天)?\s*(?:以上|以下|之上|之下)")


def _threshold_key(match: re.Match) -> tuple[Decimal, str]:
    # Preserve sign and unit; no rounding tolerance or unit conversion grants an exemption.
    return (Decimal(match["value"].replace(",", "").replace("−", "-")),
            (match["unit"] or "").replace("％", "%"))


def _cited_rows(cites, rows):
    """Follow the stored inputs of each cited calculation once, including shared or cyclic chains."""
    pending = [c["ref"] for c in cites if isinstance(c.get("ref"), str)]
    seen = set()
    while pending:
        ref = pending.pop()
        if ref in seen or ref not in rows:
            continue
        seen.add(ref)
        row = rows[ref]
        calc = row.get("calculation") or {}
        yield ref, row
        pending.extend(i["ref"] for i in calc.get("inputs", []) if "ref" in i)


def _scrub_text(text: str, material: Material, cites=()) -> str:
    """Only the explicit threshold occurrence is a question term; equal factual amounts still need sources."""
    # Session counts are measurement windows, not financial values. Derive them from
    # the cited calculation's actual stored daily series; never whitelist the numeral.
    rows = {r["id"]: r for r in material.table}
    windows, names = set(), set()
    for _, row in _cited_rows(cites, rows):
        calc = row.get("calculation", {})
        names.update(INDEX_NAME.findall(str(row.get("label", ""))))
        source = row.get("source", {})
        if source.get("api") == "industry_constituents" and source.get("window"):
            sessions = source.get("sessions", [])
            if (len(sessions) == source["window"] + 1 and sessions[0] == source["start"]
                    and sessions[-1] == source["end"]):
                windows.add(source["window"])
        inputs = calc.get("inputs", [])
        if calc.get("operation") != "change_pct" or len(inputs) != 2:
            continue
        left, right = inputs
        row = rows.get(left.get("ref"), {})
        if left.get("ref") != right.get("ref") or row.get("source", {}).get("api") != "fut_daily":
            continue
        days = sorted(row.get("values", {}))
        if left.get("period") in days and right.get("period") in days:
            windows.add(days.index(left["period"]) - days.index(right["period"]))
    # A list such as "近20、60、120个交易日" names several windows at once; drop only listed numerals
    # that are windows of the cited rows, so a stray figure in the list still needs a source.
    def drop_windows(match: re.Match) -> str:
        rest = [n for n in re.findall(r"\d+", match[1]) if int(n) not in windows]
        return " " + "、".join(rest) + "个交易日" if rest else " "

    text = WINDOW_LIST.sub(drop_windows, text)
    # Index names ("中证800") are identifiers when a cited row in the chain is measured against that index.
    if names:
        text = re.sub("(?:" + "|".join(map(re.escape, sorted(names, key=len, reverse=True))) + r")(?![\d.])", " ", text)
    question = str(material.extra.get("question") or "")
    terms = {_threshold_key(m) for pattern in (QUESTION_THRESHOLD, TRAILING_THRESHOLD) for m in pattern.finditer(question)}
    for pattern in (QUESTION_THRESHOLD, TRAILING_THRESHOLD):
        text = pattern.sub(lambda m: " " if _threshold_key(m) in terms else m[0], text)
    text = CODE_TOKEN.sub(" ", PAGE_REF.sub(" ", REPORT_ID.sub(" ", text)))
    return _without_codes(text, material)


def _extract_figures(text: str, material: Material, cites=()) -> list[CheckedFigure]:
    return _checked_numbers(_scrub_text(text, material, cites))


def _checked_figures(text: str, material: Material, cites=()) -> list[tuple[float, int]]:
    return [(f.value, f.decimals) for f in _extract_figures(text, material, cites)]


def _assumed(row: dict) -> bool:
    return bool((row.get("calculation") or {}).get("assumptions"))


def _candidate_entries(cites: list[dict], material: Material, *, facts_only=False) -> list[SupportCandidate]:
    """Values the cites can support; `facts_only` drops results and operands that rest on explicit assumptions."""
    rows = {r["id"]: r for r in material.table}
    registry = None
    values: list[SupportCandidate] = []
    for cite in cites:
        if "ref" in cite and cite["ref"] in rows:
            row = rows[cite["ref"]]
            row_unit = _normalize_currency_unit(row.get("unit"))
            calc = row.get("calculation") or {}
            if not (facts_only and _assumed(row)):
                for fld in ("values", "exact_values"):
                    cited = row.get(fld, {})
                    values += [SupportCandidate(float(v), row_unit) for p, v in cited.items()
                               if not cite.get("period") or cite["period"] == p or row["id"].startswith("C.")]
            inputs = calc.get("inputs", [])
            normalized = calc.get("normalized_inputs") or [{} for _ in inputs]
            for raw, norm in zip(inputs, normalized):
                if facts_only and ("assumption" in raw or raw.get("assumptions")):
                    continue
                values += [SupportCandidate(float(i["value"]), _normalize_currency_unit(i.get("unit")))
                           for i in (raw, norm) if "value" in i]
            if not facts_only:
                values += [SupportCandidate(float(i["value"]), _normalize_currency_unit(i.get("unit")))
                           for i in calc.get("assumptions", []) if "value" in i]
        elif "quote" in cite:
            values += evidence.quote_candidates(cite["quote"])
            registry = registry or material.source_registry()
            values += [SupportCandidate(float(v)) for v in evidence.rejoined_numbers(cite, registry)]
    return values


def _candidates(cites: list[dict], material: Material, *, facts_only=False) -> list[float]:
    return [c.value for c in _candidate_entries(cites, material, facts_only=facts_only)]


def _table_candidates(table: list[dict], *, facts_only: bool = False) -> list[SupportCandidate]:
    return [
        SupportCandidate(float(v), _normalize_currency_unit(r.get("unit")))
        for r in table if not (facts_only and _assumed(r))
        for fld in ("values", "exact_values")
        for v in r.get(fld, {}).values()
    ]


def _format_figure(fig: CheckedFigure) -> str:
    return f"-{fig.value:g}" if fig.sign == -1 and fig.value else f"{fig.value:g}"


def _stale_valuation(cites: list[dict], material: Material, value) -> list[str]:
    """Program valuation rows (directly or through a calculation) must price this draft's scenarios."""
    rows = {r["id"]: r for r in material.table}
    current = valuation.pricing_inputs(value)
    return sorted(ref for ref, row in _cited_rows(cites, rows) if (calc := row.get("calculation"))
                  and calc.get("operation") == valuation.PROGRAM_OPERATION and calc.get("valuation") != current)


_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _valid_iso_date(value) -> str | None:
    if not isinstance(value, str) or not _ISO_DATE.fullmatch(value):
        return None
    try:
        date.fromisoformat(value)
    except ValueError:
        return None
    return value


def _cite_doc(src: str, material: Material) -> dict | None:
    if src == "D0":
        return material.doc.info()
    entry = (material.extra.get("sources") or {}).get(src)
    return entry.get("document") if isinstance(entry, dict) and isinstance(entry.get("document"), dict) else None


def _estimate_announced(ref: str, rows: dict[str, dict]) -> str | None:
    """Extract disclosure date from X.forecast/X.express row metadata or id (`X.<kind>.<code>.<period>.<announced>.<col>`)."""
    row = rows.get(ref) or {}
    if date_str := _valid_iso_date((row.get("source") or {}).get("announced")):
        return date_str
    parts = ref.split(".")
    return _valid_iso_date(parts[4]) if len(parts) >= 5 else None


def _has_revaluation_evidence(cites: list[dict], material: Material, anchor: dict) -> bool:
    """True when cites reference post-prior disclosures/estimates (or unread sources on custom questions)."""
    rows = {r["id"]: r for r in material.table}
    researched = _valid_iso_date(anchor.get("researched"))
    allow_unread = material.intent != "continuation"
    prior_urls = set(material.extra.get("prior_source_urls") or [])

    def doc_qualifies(src: str) -> bool:
        doc = _cite_doc(src, material)
        if not doc:
            return False
        announced = _valid_iso_date(doc.get("announced"))
        # Strict `>`: same-day chained runs must not treat same-day already-available disclosures as new.
        if announced and researched and announced > researched:
            return True
        if allow_unread:
            url = doc.get("url")
            if isinstance(url, str) and url and url not in prior_urls:
                return True
        return False

    pending = [c.get("ref") for c in cites if isinstance(c.get("ref"), str)]
    seen = set()
    while pending:
        ref = pending.pop()
        if ref in seen or ref not in rows:
            continue
        seen.add(ref)
        if ref.startswith(("X.forecast.", "X.express.")):
            est_date = _estimate_announced(ref, rows)
            if est_date and researched and est_date > researched:
                return True
        calc = rows[ref].get("calculation") or {}
        for inp in calc.get("inputs", []):
            if isinstance(inp, dict):
                if isinstance(inp.get("ref"), str):
                    pending.append(inp["ref"])
                elif "quote" in inp and doc_qualifies(str(inp.get("source") or "D0")):
                    return True

    return any("quote" in cite and doc_qualifies(str(cite.get("source") or "D0")) for cite in cites)


def _prior_valuation_drift(report: dict, material: Material) -> list[dict]:
    """Reject unanchored same-period valuation drift unless post-prior disclosure evidence is cited."""
    prior = material.extra.get("prior")
    if not isinstance(prior, dict):
        return []
    anchor = prior.get("valuation_anchor")
    if not isinstance(anchor, dict) or anchor.get("same_period_no_events") is not True:
        return []
    value = report.get("valuation")
    if not isinstance(value, dict):
        return []
    if "not_priced" in value:
        not_priced_cites = [c for c in ((value.get("not_priced") or {}).get("cites") or []) if isinstance(c, dict)]
        if _has_revaluation_evidence(not_priced_cites, material, anchor):
            return []
        researched = anchor.get("researched") or "上次研究日"
        evidence_hint = (
            f"在 valuation.not_priced 引用公告日（announced）晚于 {researched} 的新披露或研究日后预告快报行"
            if material.intent == "continuation"
            else f"在 valuation.not_priced 引用公告日（announced）晚于 {researched} 的新披露、研究日后预告快报行，或基线报告未读过的原始出处"
        )
        return [{
            "where": "valuation.not_priced",
            "problem": (
                f"前次研究（{prior.get('period')}）已给出有效估值锚点（门槛价 {anchor.get('hurdle_price')} 元），"
                f"本期财务覆盖期未变且无新事件，{evidence_hint}，否则不可在无新依据的情况下改判为无法定价（not_priced）。"
            ),
        }]
    if value.get("years") != anchor.get("years"):
        return []

    drifted = []
    old_basis, new_basis = anchor.get("basis"), value.get("basis")
    if old_basis and new_basis != old_basis:
        drifted.append(f"basis 由 {old_basis} 改为 {new_basis}")

    def neutral_inputs(pricing):
        scenario = (pricing.get("scenarios") or {}).get("中性") or {}
        profits = scenario.get("profit")
        year_three = profits[2] if isinstance(profits, list) and len(profits) == 3 else None
        return [valuation.finite_number(v) for v in (year_three, scenario.get("exit_pe"))]

    for (label, unit), old, new in zip((("Y3 利润", "亿元"), ("exit_pe ", "倍")), neutral_inputs(anchor), neutral_inputs(value)):
        if old is not None and old > 0 and new is not None:
            pct = (new - old) / old
            if abs(pct) > Decimal("0.08"):
                drifted.append(f"中性情景 {label}由 {float(old):g} {unit}变为 {float(new):g} {unit}（{float(pct):+.1%}，超出 ±8%）")

    old_h = valuation.finite_number(anchor.get("hurdle_price"))
    if old_h is not None and old_h > 0:
        try:
            calc = valuation.compute(value, material.table, material.market_date)
            new_h = valuation.finite_number((calc.get("v2") or {}).get("support_below"))
        except ValueError:
            new_h = None
        if new_h is not None:
            pct = (new_h - old_h) / old_h
            if abs(pct) > Decimal("0.05"):
                drifted.append(f"期望回报门槛价由 {float(old_h):g} 元变为 {round(float(new_h), 4):g} 元（{float(pct):+.1%}，超出 ±5%）")

    if not drifted:
        return []

    rationale_cites = [
        c for item in (value.get("rationale") or [])
        if isinstance(item, dict) and isinstance(item.get("cites"), list)
        for c in item["cites"] if isinstance(c, dict)
    ]
    if _has_revaluation_evidence(rationale_cites, material, anchor):
        return []

    researched = anchor.get("researched") or "上次研究日"
    evidence_hint = (
        f"在 valuation.rationale 引用公告日（announced）晚于 {researched} 的新披露或新财报期/预告快报行"
        if material.intent == "continuation"
        else f"在 valuation.rationale 引用公告日（announced）晚于 {researched} 的新披露、新财报期/预告快报行，或基线报告未读过的原始出处"
    )
    return [{
        "where": "valuation.rationale",
        "problem": (
            f"本期财务覆盖期仍为 {prior.get('period')} 且无新事件，valuation.rationale 未引用 {researched} 之后的新披露证据，"
            f"但估值相对 prior.valuation_anchor 发生偏离：{'；'.join(drifted)}。"
            f"请保持与 prior.valuation_anchor 一致（相同 basis、中性情景 Y3 利润与 exit_pe 在 ±8% 内、期望回报门槛价在 ±5% 内），"
            f"并按最终情景重新调用 valuation 工具；或{evidence_hint}说明重估依据。"
        ),
    }]


_SOURCE_DOCS = TypeAdapter(list[SourceDoc])


def _disposition_problems(report: dict, events: list[dict], registry: dict) -> list[dict]:
    try:
        sources = _SOURCE_DOCS.validate_python(report.get("sources", []), strict=True)
    except ValidationError as exc:
        return [{"where": "sources", "problem": f"sources 须为包含非空 id、url 和合法 disposition 的来源列表：{validation_message(exc.errors())}"}]

    required = {event["url"]: event.get("source") for event in events}
    seen_ids, seen_urls = set(), set()
    problems = []
    for index, source in enumerate(sources):
        where = f"sources[{index}]"
        if source.id in seen_ids or source.url in seen_urls:
            problems.append({"where": where, "problem": f"来源编号或 URL 重复：{source.id} {source.url}"})
        seen_ids.add(source.id)
        seen_urls.add(source.url)
        if (source.id not in registry or registry[source.id]["document"]["url"] != source.url
                or required.get(source.url) not in (None, source.id)):
            problems.append({"where": where, "problem": f"来源 {source.id} 与证据目录中的编号、URL 不匹配"})
            continue
        if source.url in required:
            del required[source.url]
            if source.disposition is None:
                problems.append({"where": where, "problem": f"待核公告 {source.id} 必须填写 disposition"})
        if source.disposition == "included" and not citing_items(report, {source.id}, explicit=True):
            problems.append({"where": where, "problem": f"included 必须在正文引用公告 {source.id} 的原文"})
        if source.disposition == "immaterial" and not registry[source.id]["read_pages"]:
            problems.append({"where": where, "problem": f"immaterial 必须先读取公告 {source.id} 的原文页"})
    for url in required:
        problems.append({"where": "sources", "problem": f"缺少待核公告 {url} 的来源及 disposition"})
    return problems


def check(report: dict, material: Material) -> list[dict]:
    """Structural, citation and number checks; returns problems as {where, problem}."""
    try:
        registry = material.source_registry()
    except evidence.EvidenceError as exc:
        return [{"where": "sources", "problem": str(exc), "type": "source_input"}]
    # An included disclosure needs a citation that will survive publication.
    disposition_body = report if material.extra.get("feedback") else report | {"methods": None}
    problems = _disposition_problems(disposition_body, material.extra.get("events") or [], registry)
    if not isinstance(report.get("gaps", []), list) or not all(isinstance(g, str) for g in report.get("gaps", [])):
        problems.append({"where": "gaps", "problem": "gaps 必须是字符串数组"})
    if report.get("verdict") not in VERDICTS:
        problems.append({"where": "verdict", "problem": f"verdict 必须是 {VERDICTS} 之一"})
    summary = str(report.get("summary", ""))
    if not summary.startswith(tuple(VERDICTS)):
        problems.append({"where": "summary", "problem": "summary 必须以结论词开头"})
    if REF_IN_TEXT.search(summary):
        problems.append({"where": "summary", "problem": "summary 中不要写出处编号"})
    all_cites = []
    sections = [*SECTIONS]
    if material.extra.get("question") or report.get("answer"):
        sections.append("answer")
    if material.extra.get("feedback") or "methods" in report:
        sections.append("methods")
    if not material.extra.get("feedback") or "checkpoints" in report:
        sections.append("checkpoints")
    if not material.extra.get("feedback") and (problem := forecasts.count_problem(report.get("checkpoints"))):
        problems.append({"where": "checkpoints", "problem": problem})
    item_sections = [(section, report.get(section)) for section in sections]
    prior_status = report.get("prior_status")
    if prior := material.extra.get("prior"):
        problems += agenda.problems(prior_status, prior)
        # An empty agenda legitimately yields []; structure was just checked above.
        if isinstance(prior_status, list) and prior_status:
            item_sections.append(("prior_status", prior_status))
    elif "prior_status" in report:
        problems.append({"where": "prior_status", "problem": "本次没有旧议程（无 prior），不应输出 prior_status"})
    value = report.get("valuation")
    val_problems = ([{"where": "valuation", "problem": p} for p in valuation.problems(value, material.table)]
                    if not material.extra.get("feedback") or value is not None else [])
    problems += val_problems
    if not val_problems:
        problems += _prior_valuation_drift(report, material)
    if isinstance(value, dict):
        if "not_priced" in value:
            item_sections.append(("valuation.not_priced", [value["not_priced"]]))
        else:
            item_sections.append(("valuation.rationale", value.get("rationale")))
    stance = report.get("stance")
    if not material.extra.get("feedback") or stance is not None:
        problems += [{"where": "stance", "problem": p}
                     for p in stances.problems(stance, material.table, value, material.market_date)]
    if isinstance(stance, dict):
        item_sections.append(("stance.text", [stance]))
    for section, items in item_sections:
        whole = section.split(".")[0] if "." in section else None  # one-object fields: valuation, stance
        if not isinstance(items, list) or (not items and section != "methods"):
            problems.append({"where": whole or section, "problem": f"{section} 该段缺失或为空"})
            continue
        for i, item in enumerate(items):
            where = whole or f"{section}[{i}]"
            if (not isinstance(item, dict) or not isinstance(item.get("text"), str)
                    or whole and not item["text"].strip()):
                problems.append({"where": where, "problem": "条目必须包含 text 和 cites"})
                continue
            cites = item.get("cites") or []
            if not isinstance(cites, list) or not all(isinstance(c, dict) for c in cites):
                problems.append({"where": where, "problem": "cites 必须是出处对象数组"})
                continue
            if REF_IN_TEXT.search(str(item.get("text", ""))):
                problems.append({"where": where, "problem": "text 中不要写出处编号"})
            status = item.get("status")
            if not cites and not (section == "prior_status" and isinstance(status, str) and status in agenda.NO_EVIDENCE):
                problems.append({"where": where, "problem": "没有出处"})
            if section == "checkpoints" and "forecast" in item:
                problems += [{"where": where, "problem": p} for p in forecasts.problems(item["forecast"], material.table)]
            errors = evidence.citation_errors(cites, registry, material.table)
            problems += [{"where": where, "problem": error, "type": "citation_calculation"} for error in errors]
            if errors:
                continue
            if stale := _stale_valuation(cites, material, report.get("valuation")):
                problems.append({"where": where, "type": "citation_calculation", "problem":
                                 f"{'、'.join(stale)} 按另一组估值情景测算，与本稿 valuation 的 basis/years/scenarios/payout_pct 不一致；"
                                 "请按最终 valuation 重新调用 valuation 工具并引用新行"})
                continue
            text = str(item.get("text", ""))
            candidates = _candidate_entries(cites, material)
            scrubbed = _scrub_text(text, material, cites)
            figures = _checked_numbers(scrubbed)
            for figure in figures:
                if not _supported_figure(figure, candidates):
                    problems.append({"where": where, "problem": f"数字 {_format_figure(figure)} 在所引出处中找不到"})
            # A checkpoint line is the author's own forward-looking threshold, never read as a disclosed fact.
            if section != "checkpoints":
                problems += [{"where": where, "problem": p}
                             for p in _unmarked_assumptions(text, material, cites, candidates,
                                                            _candidate_entries(cites, material, facts_only=True),
                                                            scrubbed=scrubbed, figures=figures)]
            all_cites += cites
    # A full rewrite is raw model output, so the key may be echoed back in any shape.
    for i, note in enumerate(report.get("repair_rebuttals") or []):
        errors = evidence.citation_errors(note.get("evidence") if isinstance(note, dict) else None,
                                          registry, material.table)
        problems += [{"where": f"repair_rebuttals[{i}]", "problem": error, "type": "citation_calculation"}
                     for error in errors]
    candidates = _candidate_entries(all_cites, material) + _table_candidates(material.table)
    scrubbed_summary = _scrub_text(summary, material, all_cites)
    summary_figures = _checked_numbers(scrubbed_summary)
    for figure in summary_figures:
        if not _supported_figure(figure, candidates):
            problems.append({"where": "summary", "problem": f"数字 {_format_figure(figure)} 在报告出处与表中找不到"})
    facts = _candidate_entries(all_cites, material, facts_only=True) + _table_candidates(material.table, facts_only=True)
    problems += [{"where": "summary", "problem": p}
                 for p in _unmarked_assumptions(summary, material, all_cites, candidates, facts,
                                                scrubbed=scrubbed_summary, figures=summary_figures)]
    return problems


ASSUMPTION_MARK = re.compile(r"假设|假定|测算|情景|压力|若|如果|倘若")


def _unmarked_assumptions(text: str, material: Material, cites: list[dict],
                          candidates: list[SupportCandidate], facts: list[SupportCandidate],
                          *, scrubbed: str | None = None, figures: list[CheckedFigure] | None = None) -> list[str]:
    """A figure only an explicit-assumption calculation supports must be stated as conditional in its sentence."""
    if scrubbed is None:
        scrubbed = _scrub_text(text, material, cites)
    if figures is None:
        figures = _checked_numbers(scrubbed)
    out = []
    for sentence in re.finditer(r"[^。；;！？!?\n]+[。；;！？!?\n]?", scrubbed):
        if ASSUMPTION_MARK.search(sentence[0]):
            continue
        start, end = sentence.span()
        for figure in figures:
            if start <= figure.start < end and _supported_figure(figure, candidates) and not _supported_figure(figure, facts):
                out.append(f"数字 {_format_figure(figure)} 只来自显式假设的测算；请在同一句写明假设或测算条件（如“假设……测算为”），"
                           "不要写成已披露事实")
    return out
