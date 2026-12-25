"""Mechanical report checks: structure, citations and figures against the material."""

import re

from pydantic import TypeAdapter, ValidationError

from a_share_research import agenda, evidence, forecasts, stance as stances, valuation
from a_share_research.core import stock_codes
from a_share_research.core.json_schema import validation_message
from a_share_research.evidence import CheckedFigure, SupportCandidate, normalize_currency_unit
from a_share_research.material import Material
from a_share_research.report import SourceDoc, citing_items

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


def _scrub_text(text: str, material: Material, linked: dict[str, dict]) -> str:
    """Exclude identifiers and evidenced time windows, never amounts found in task wording."""
    # Session counts are measurement windows, not financial values. Derive them from
    # the cited calculation's actual stored daily series; never whitelist the numeral.
    windows, names = set(), set()
    for row in linked.values():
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
        row = linked.get(left.get("ref"), {})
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
    text = CODE_TOKEN.sub(" ", PAGE_REF.sub(" ", REPORT_ID.sub(" ", text)))
    return _without_codes(text, material)


def _row_values(row: dict, period: str | None = None) -> list[SupportCandidate]:
    unit = normalize_currency_unit(row.get("unit"))
    assumed = bool((row.get("calculation") or {}).get("assumptions"))
    return [SupportCandidate(float(value), unit, assumed)
            for field in ("values", "exact_values") for key, value in row.get(field, {}).items()
            if not period or period == key or row["id"].startswith("C.")]


def _own_values(report: dict) -> dict[str, list[SupportCandidate]]:
    """The report's own structured decision values (scenarios, payout, forecast bounds, add trigger), which
    their own validators check. Valuation, stance and checkpoint prose may restate them without another source;
    elsewhere a bare 30 or 25 would match too many unrelated figures."""
    pricing = valuation.pricing_inputs(report.get("valuation")) or {}
    numbers = [(pricing.get("payout_pct"), None)]
    for scenario in (pricing.get("scenarios") or {}).values():
        if isinstance(scenario, dict):
            numbers += [(p, "亿元") for p in scenario.get("profit") or [] if isinstance(scenario.get("profit"), list)]
            numbers += [(scenario.get(k), None) for k in ("exit_pe", "probability")]
    for item in report.get("checkpoints") or []:
        forecast = item.get("forecast") if isinstance(item, dict) else None
        if isinstance(forecast, dict):
            numbers += [(forecast.get(k), None) for k in ("low", "high", "confidence")]
    trigger = (report.get("stance") or {}).get("add_trigger") if isinstance(report.get("stance"), dict) else None
    if isinstance(trigger, dict):
        numbers.append((trigger.get("value"), None))
    values = [SupportCandidate(float(n), unit and normalize_currency_unit(unit), False) for n, unit in numbers
              if isinstance(n, (int, float)) and not isinstance(n, bool)]
    return dict.fromkeys(("valuation", "stance", "checkpoints"), values)


def _candidate_entries(cites: list[dict], rows: dict[str, dict], registry: dict) -> list[SupportCandidate]:
    values: list[SupportCandidate] = []
    for cite in cites:
        if "ref" in cite:
            row = rows[cite["ref"]]
            values += _row_values(row, cite.get("period"))
            calc = row.get("calculation") or {}
            inputs = calc.get("inputs", [])
            normalized = calc.get("normalized_inputs") or [{} for _ in inputs]
            for raw, norm in zip(inputs, normalized):
                # A factual operand remains factual even when the result depends on an assumption.
                assumed = "assumption" in raw or bool(raw.get("assumptions"))
                values += [SupportCandidate(float(i["value"]), normalize_currency_unit(i.get("unit")), assumed)
                           for i in (raw, norm) if "value" in i]
            values += [SupportCandidate(float(i["value"]), normalize_currency_unit(i.get("unit")), assumed=True)
                       for i in calc.get("assumptions", []) if "value" in i]
        else:
            values += evidence.quote_candidates(cite["quote"])
            values += [SupportCandidate(float(v)) for v in evidence.rejoined_numbers(cite, registry)]
    return values


def _format_figure(fig: CheckedFigure) -> str:
    return f"-{fig.value:g}" if fig.sign == -1 and fig.value else f"{fig.value:g}"


def _stale_valuation(linked: dict[str, dict], current: dict | None) -> list[str]:
    """Program valuation rows (directly or through a calculation) must price this draft's scenarios."""
    return sorted(ref for ref, row in linked.items() if (calc := row.get("calculation"))
                  and calc.get("operation") == valuation.PROGRAM_OPERATION and calc.get("valuation") != current)


_SOURCE_DOCS = TypeAdapter(list[SourceDoc])


def _disposition_problems(report: dict, events: list[dict], registry: dict, reads: dict) -> list[dict]:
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
        if source.disposition == "immaterial" and not reads.get(source.id):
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
    problems = _disposition_problems(report, material.extra.get("events", []), registry,
                                     material.extra.get("read_pages", {}))
    summary = report.get("summary", "")
    if REF_IN_TEXT.search(summary):
        problems.append({"where": "summary", "problem": "summary 含出处编号"})
    summary_rows = {}
    summary_candidates = []
    sections = ["risks", "checkpoints", "body"]
    if "answer" in report:
        sections.append("answer")
    if problem := forecasts.count_problem(report.get("checkpoints")):
        problems.append({"where": "checkpoints", "problem": problem})
    item_sections = [(section, report.get(section, [])) for section in sections]
    prior_status = report.get("prior_status")
    if prior := material.extra.get("prior"):
        problems += agenda.problems(prior_status, prior)
        # An empty agenda legitimately yields []; structure was just checked above.
        if prior_status:
            item_sections.append(("prior_status", prior_status))
    elif "prior_status" in report:
        problems.append({"where": "prior_status", "problem": "本次没有旧议程（无 prior），不应输出 prior_status"})
    value = report.get("valuation")
    val_problems = [{"where": "valuation", "problem": p} for p in valuation.problems(value, material.table)]
    problems += val_problems
    if isinstance(value, dict):
        if "not_priced" in value:
            item_sections.append(("valuation.not_priced", [value["not_priced"]]))
        else:
            item_sections.append(("valuation.rationale", value.get("rationale") or []))
    stance = report.get("stance")
    problems += [{"where": "stance", "problem": p}
                 for p in stances.problems(stance, material.table, None if val_problems else value, material.market_date)]
    if isinstance(stance, dict):
        item_sections.append(("stance.text", [stance]))
        if stance.get("action") == "等证据" and not any(gap.strip() for gap in report.get("gaps") or []):
            problems.append({"where": "gaps", "problem": "等证据须列出影响决定的证据缺口"})
    pricing = valuation.pricing_inputs(value)
    own_values = _own_values(report)
    for section, items in item_sections:
        own = own_values.get(section.partition(".")[0], [])
        whole = section.split(".")[0] if section in ("valuation.not_priced", "stance.text") else None  # one-object fields
        if not items and section != "body":
            problems.append({"where": whole or section, "problem": f"{section} 该段缺失或为空"})
            continue
        for i, item in enumerate(items):
            where = whole or f"{section}[{i}]"
            if whole and not item["text"].strip():
                problems.append({"where": where, "problem": "条目必须包含 text 和 cites"})
                continue
            cites = item.get("cites") or []
            if REF_IN_TEXT.search(item["text"]):
                problems.append({"where": where, "problem": "text 含出处编号"})
            status = item.get("status")
            figures = evidence.checked_numbers(item["text"])
            restates_own = bool(figures) and all(evidence.figure_support(f, own) for f in figures)
            if not cites and not restates_own and not (
                    section == "prior_status" and isinstance(status, str) and status in agenda.NO_EVIDENCE):
                problems.append({"where": where, "problem": "没有出处"})
            if section == "checkpoints" and "forecast" in item:
                problems += [{"where": where, "problem": p} for p in forecasts.problems(item["forecast"], material.table)]
            errors, linked = evidence.check_citations(cites, registry, material.table)
            problems += [{"where": where, "problem": error, "type": "citation_calculation"} for error in errors]
            if errors:
                continue
            if stale := _stale_valuation(linked, pricing):
                problems.append({"where": where, "type": "citation_calculation", "problem":
                                 f"{'、'.join(stale)} 按另一组估值情景测算，与本稿 valuation 的 basis/years/scenarios/payout_pct 不一致"})
                continue
            candidates = _candidate_entries(cites, linked, registry) + own
            scrubbed = _scrub_text(item["text"], material, linked)
            problems += _figure_problems(scrubbed, candidates, where)
            summary_rows.update(linked)
            summary_candidates += candidates
    for row in material.table:
        summary_candidates += _row_values(row)
    problems += _figure_problems(_scrub_text(summary, material, summary_rows), summary_candidates, "summary")
    return problems


def _figure_problems(text: str, candidates: list[SupportCandidate], where: str) -> list[dict]:
    missing = "报告出处与表" if where == "summary" else "所引出处"
    return [{"where": where, "problem": f"数字 {_format_figure(figure)} 在{missing}中找不到"}
            for figure in evidence.checked_numbers(text) if evidence.figure_support(figure, candidates) is None]
