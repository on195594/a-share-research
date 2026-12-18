"""Pure source projections over saved evidence; no fetching and no snapshot mutation."""
import re
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from urllib.parse import urldefrag, urlparse


class EvidenceError(ValueError):
    pass


IDENTITY = ("code", "name", "title", "period", "announced", "url", "sha256", "retrieved_at")


def identity_conflict(expected, actual, fields=IDENTITY, *, partial=False):
    """First conflicting known field; partial metadata may omit fields, fetched identities may not."""
    return next((field for field in fields if expected.get(field)
                 and (not partial or actual.get(field)) and expected[field] != actual.get(field)), None)


def normalize_page(text):
    """Whitespace-collapsed page text; gathered D0 pages are stored in this form, tool reads are not."""
    lines = (re.sub(r"[ \t　]+", " ", line).strip() for line in text.splitlines())
    return "\n".join(line for line in lines if line)


def safe_url(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = urlparse(value)
    except ValueError:
        return None
    return value if parsed.scheme in ("https", "http") and parsed.hostname and not parsed.username and not parsed.password else None


def _pages(value):
    if value is None:
        return {}, []
    if not isinstance(value, (dict, list, tuple)):
        raise EvidenceError("原文页码记录格式无效")
    texts, known = {}, []
    for key in value:
        if isinstance(key, bool) or not str(key).isdigit() or int(key) < 1:
            raise EvidenceError("原文页码必须为正整数")
        page = int(key)
        known.append(page)
        if isinstance(value, dict):
            text = value[key]
            if not isinstance(text, str) or (page in texts and texts[page] != text):
                raise EvidenceError("同页原文冲突或格式无效")
            texts[page] = text
    return texts, sorted(set(known))


def source_registry(document=None, pages=None, raw_pages=None, sources=None, catalog=None):
    """D0 and supplementary sources share one identity. A catalog entry alone is never read."""
    if any(v is not None and not isinstance(v, dict) for v in (document, sources, catalog)):
        raise EvidenceError("来源身份、补充来源和目录必须是对象")
    entries = {}
    for key, doc in (catalog or {}).items():
        if not isinstance(doc, dict):
            raise EvidenceError("来源目录身份格式无效")
        entries[key] = {"document": doc, "pages": {}, "raw_pages": {}}
    acquired = {"D0": {"document": document or {}, "pages": pages, "raw_pages": raw_pages}}
    for key, value in (sources or {}).items():
        if key == "D0":
            raise EvidenceError("补充来源不得覆盖基础来源 D0")
        acquired[key] = value
    for key, value in acquired.items():
        if not isinstance(value, dict):
            raise EvidenceError("来源记录格式无效")
        if value.get("document") is not None and not isinstance(value["document"], dict):
            raise EvidenceError("来源记录身份格式无效")
        if key in entries:
            listed, read = entries[key]["document"] or {}, value.get("document") or {}
            if field := identity_conflict(listed, read, partial=True):
                raise EvidenceError(f"来源 {key} 的 {field} 与目录冲突")
            value = value | {"document": listed | {k: v for k, v in read.items() if v}}
        entries[key] = value
    result = {}
    for key, value in entries.items():
        if not isinstance(key, str) or not re.fullmatch(r"D\d+", key):
            raise EvidenceError("来源 ID 格式无效")
        doc = value.get("document") or {}
        doc = {k: doc.get(k, "") for k in IDENTITY}
        if any(not isinstance(v, str) for v in doc.values()):
            raise EvidenceError(f"来源 {key} 的文档身份字段必须为文字")
        if doc["url"] and not safe_url(doc["url"]):
            raise EvidenceError(f"来源 {key} 的链接无效")
        texts, known = _pages(value.get("pages"))
        raw, raw_known = _pages(value.get("raw_pages"))
        result[key] = {"document": doc, "pages": texts, "raw_pages": raw,
                       "read_pages": sorted(set(known + raw_known)),
                       "state": "read" if known or raw_known else "listed" if key in (catalog or {}) else "unrecorded",
                       "href": safe_url(doc["url"])}
    return result


def cited_pages(index):
    """Direct disclosure citations only. A table reference cannot settle a disclosure."""
    pages = {}
    for item in index:
        for cite in item["cites"]:
            if "source" in cite:
                if not (isinstance(cite["source"], str) and type(cite.get("page")) is int and cite["page"] > 0
                        and isinstance(cite.get("quote"), str) and cite["quote"].strip()):
                    raise EvidenceError("正文引文缺少来源、页码或原文")
                pages.setdefault(cite["source"], set()).add(cite["page"])
    return {key: sorted(numbers) for key, numbers in pages.items()}


def report_sources(body, material=None):
    """Read both old report-only manifests and full exported material without inventing page text."""
    data = material or {}
    extra = data.get("extra") or {}
    saved_sources = body.get("sources")
    if isinstance(saved_sources, dict) and "D0" in saved_sources:
        main = saved_sources["D0"]
        if (not isinstance(main, dict) or main.get("document") != body.get("document")
                or main.get("pages") != body.get("pages")):
            raise EvidenceError("报告 D0 的文档身份或已读页与基础来源冲突")
        saved_sources = {key: value for key, value in saved_sources.items() if key != "D0"}
    registry = source_registry(data.get("doc", body.get("document")), data.get("pages", body.get("pages")),
                               data.get("raw_pages"), extra.get("sources", saved_sources), extra.get("catalog"))
    saved = source_registry(body.get("document"), body.get("pages"), sources=saved_sources)
    for key, fallback in saved.items():
        if key not in registry:
            registry[key] = fallback
            continue
        current_source = registry[key]
        for field in IDENTITY:
            old, current = fallback["document"][field], current_source["document"][field]
            if old and current and old != current:
                raise EvidenceError(f"来源 {key} 的 {field} 在报告与材料间冲突")
            if not current:
                current_source["document"][field] = old
        for field in ("pages", "raw_pages"):
            for page, text in fallback[field].items():
                if page in current_source[field] and text != current_source[field][page]:
                    raise EvidenceError(f"来源 {key} 的同页原文在报告与材料间冲突")
                current_source[field][page] = text
        # A legacy list records read coverage, not page text. Never turn it into quote evidence.
        current_source["read_pages"] = sorted(set(current_source["read_pages"] + fallback["read_pages"]))
        if current_source["read_pages"]:
            current_source["state"] = "read"
        current_source["href"] = safe_url(current_source["document"]["url"])
    if body.get("schema_version") == 3:
        cited = cited_pages(body.get("evidence_index", []))
        if not cited.keys() <= registry.keys():
            raise EvidenceError("报告引文缺少来源")
        for key, src in registry.items():
            available = src["read_pages"]
            read = body.get("sources", {}).get(key, {}).get("read_pages", [])
            used = cited.get(key, [])
            if not set(read + used).issubset(available):
                raise EvidenceError("已读或引用的页码不在来源中")
            src.update(pages_available=available, read_pages=read, cited_pages=used)
            if available:
                src["state"] = "cited" if used else "read" if read else "downloaded"
    return registry


def projection(registry, *, raw=False, compact=False):
    """Share disclosure coverage across full and compact views. Old manifests only recorded reads."""
    result = {}
    for key, source in registry.items():
        view = {"document": source["document"], "state": source["state"]}
        if compact:
            view["pages_available"] = source.get("pages_available", source["read_pages"])
        else:
            view["pages"] = source["pages"]
            if raw:
                view["raw_pages"] = source["raw_pages"]
        if "cited_pages" in source:
            view.update({k: source[k] for k in ("read_pages", "pages_available", "cited_pages")})
        elif not compact:
            view["read_pages"] = source["read_pages"]
        result[key] = view
    return result


ELISION = re.compile(r"…+|\.{3,}")
WHITESPACE = re.compile(r"\s+")
MIN_QUOTE, MIN_SEGMENT = 8, 4


@lru_cache(maxsize=1024)
def _compact_page(text: str) -> str:
    return WHITESPACE.sub("", text)


def _find(window, quote):
    """(end, [(excerpt, start)]) of the verbatim quote, else of its elided segments found in order."""
    whole = WHITESPACE.sub("", quote)
    start = window.find(whole)
    if start >= 0:
        return start + len(whole), [(quote, start)]
    # Excerpts joined with an ellipsis are ordinary citation. Each segment must be real text, in
    # order; short segments are refused so a number or a word can't be picked from elsewhere.
    excerpts = [part for part in ELISION.split(quote) if WHITESPACE.sub("", part)]
    segments = [WHITESPACE.sub("", part) for part in excerpts]
    if len(segments) < 2 or any(len(s) < MIN_SEGMENT for s in segments):
        return None
    position, found = window.find(segments[0]), []
    for excerpt, segment in zip(excerpts, segments):
        position = window.find(segment, position)
        if position < 0:
            return None
        found.append((excerpt, position))
        position += len(segment)
    return position, found


def _numbered_lines(text, first, last):
    lines = text.split("\n")
    if type(first) is int and type(last) is int and 1 <= first <= last <= len(lines):
        return "\n".join(lines[first - 1:last]), len(_compact_page("\n".join(lines[:first - 1])))
    return None, 0


def cited_lines(text: str, first: int, last: int) -> str | None:
    """The exact 1-based inclusive range used for both prose and calculation operands."""
    return _numbered_lines(text, first, last)[0]


def _locate(cite, registry):
    """(text layer, matching pages, page spans, excerpts) in the non-space character window around the page."""
    quote = str(cite.get("quote", ""))
    page = cite.get("page")
    source_id = cite.get("source", "D0")
    source = registry.get(source_id) if isinstance(source_id, str) else None
    if type(page) is not int or page < 1 or not source:
        return None
    if "first" in cite or "line" in cite:
        # A host-extracted whole line has an exact location, even when a wrapped amount is short.
        # Searching for its text could pick the same number in another table or on a neighboring page.
        first = cite.get("first", cite.get("line"))
        last = cite.get("last", cite.get("end_line", first))
        layer = "pages" if source["pages"].get(page) else "raw_pages"
        text = source[layer].get(page, "")
        value, offset = _numbered_lines(text, first, last)
        if not quote.strip() or value != quote:
            return None
        return layer, [page], [(page, 0, len(_compact_page(text)))], [(quote, offset)]
    if len(ELISION.sub("", WHITESPACE.sub("", quote))) < MIN_QUOTE:
        return None
    for field in ("pages", "raw_pages"):
        parts, spans, offset = [], [], 0
        for n in (page - 1, page, page + 1):
            text = _compact_page(source[field].get(n, ""))
            parts.append(text)
            if text:
                spans.append((n, offset, offset + len(text)))
            offset += len(text)
        if found := _find("".join(parts), quote):
            end, excerpts = found
            matched = [n for n, lo, hi in spans if lo < end and hi > excerpts[0][1]]
            if matched == list(range(matched[0], matched[-1] + 1)):
                return field, matched, spans, excerpts
    return None


def quote_match(cite, registry):
    """Return actual matching pages, including a genuine page-spanning match; never guess a PDF anchor."""
    found = _locate(cite, registry)
    return found[1] if found else None


FIGURE = re.compile(r"(?<![\d.,])\d[\d,]*(?:\.\d*)?")


def figure_positions(cite, registry, number: Decimal):
    """(text layer, [(page, character index in that page's text, source text after the figure)]) per quoted occurrence.

    A figure split across lines resolves to the quoted head of the rejoined amount.
    """
    found = _locate(cite, registry)
    if not found:
        return None
    layer, _, spans, excerpts = found
    target = f"{abs(number):f}"
    tokens = [(excerpt, start, m, m[0].replace(",", "")) for excerpt, start in excerpts for m in FIGURE.finditer(excerpt)]
    chosen = [t for t in tokens if t[3].rstrip(".") == target]
    split = not chosen
    if split:
        heads = {head.replace(",", "").lstrip("-−") for amount, head in _rejoined_parts(cite, registry)
                 if amount.as_tuple() == number.as_tuple()}
        chosen = [t for t in tokens if t[3] in heads or t[3].rstrip(".") in heads]
    positions = []
    for excerpt, start, token, _ in chosen:
        at = start + len(WHITESPACE.sub("", excerpt[:token.start()]))
        page, lo, hi = next(span for span in spans if span[1] <= at < span[2])
        offset = at - lo
        text = registry[cite.get("source", "D0")][layer][page]
        indices = [m.start() for m in re.finditer(r"\S", text)]
        end = at + len(token[0])
        begin = indices[offset]
        tail = text[indices[end - lo - 1] + 1:] if end <= hi else ""
        before = text[:begin].rstrip(" \t")
        parenthesized = ((before.endswith("(") and tail.lstrip().startswith(")"))
                         or (before.endswith("（") and tail.lstrip().startswith("）")))
        # A hyphen joining range endpoints does not negate the second endpoint.
        minus = re.search(r"[-−]$", before)
        negative = bool(minus and not re.search(r"\d[-−]$", before)) or parenthesized
        if negative == (number < 0):
            positions.append((page, begin, "" if split else tail))
    return layer, positions


# pdftotext breaks table amounts across lines. At the decimal point the fraction length is free
# ("24,213,317." / "52", "5,145,019,390" / ".17") and either layer may carry the break.
SPLIT_AT_POINT = re.compile(r"(?<![\d.,])([-−]?)(\d[\d,]*)(?:\.[ \t]*\n\s*(\d+)|[ \t]*\n\s*\.(\d+))(?![\d.,])")
# Anywhere else ("2,682,208,99" / "1.65") only a grouped two-decimal amount counts, read from the raw
# layer where the halves are adjacent. A head without a comma is too often a note number or table
# index sitting above a complete amount ("5" / "2,376,681.61").
AMOUNT = re.compile(r"\d{1,3}(?:,\d{3})+\.\d{2}")
SPLIT_HEAD = re.compile(r"(?:^|(?<=\s))([-−]?)(\d[\d.]*,[\d,.]*)$")
SPLIT_TAIL = re.compile(r"^\d[\d,.]*(?=\s|$)")


def _signed_amount(sign: str, digits: str) -> Decimal:
    return Decimal(("-" if sign else "") + digits.replace(",", ""))


def _rejoined_parts(cite: dict, registry: dict) -> list[tuple[Decimal, str]]:
    """Exact amounts split across lines on the matched pages, only when the quote holds both halves."""
    pages = quote_match(cite, registry)
    if not pages:
        return []
    source, quote = registry[cite.get("source", "D0")], str(cite["quote"])
    values = []
    for page in pages:
        for field in ("raw_pages", "pages"):
            for m in SPLIT_AT_POINT.finditer(source[field].get(page, "")):
                whole, fraction = m[2], m[3] or m[4]
                if (re.search(rf"(?<![\d,]){re.escape(whole)}(?![\d,])", quote)
                        and re.search(rf"(?<![\d,]){fraction}(?!\d)", quote)):
                    values.append((_signed_amount(m[1], f"{whole}.{fraction}"), whole))
        lines = [line.strip() for line in source["raw_pages"].get(page, "").splitlines()]
        for above, below in zip(lines, lines[1:]):
            head, tail = SPLIT_HEAD.search(above), SPLIT_TAIL.match(below)
            if not head or not tail or AMOUNT.fullmatch(head[2]) or not AMOUNT.fullmatch(head[2] + tail[0]):
                continue
            if all(re.search(rf"(?<![\d.,+−-]){re.escape(half)}(?![\d.,])", quote)
                   for half in (head[1] + head[2], tail[0])):
                values.append((_signed_amount(head[1], head[2] + tail[0]), head[2]))
    return values


def rejoined_numbers(cite: dict, registry: dict) -> list[Decimal]:
    return [amount for amount, _ in _rejoined_parts(cite, registry)]


def _quote_error(cite, source):
    """Say which part of an unmatched quote citation to fix, as tool errors do."""
    source_id, page, quote = cite.get("source", "D0"), cite.get("page"), cite.get("quote")
    if not source or source["state"] == "listed":
        return f"来源 {source_id} 未读取（仅目录或不存在），不能引证；请引用已读来源"
    if type(page) is not int or page < 1 or not isinstance(quote, str) or len(re.sub(r"\s+", "", quote)) < MIN_QUOTE:
        return f"{source_id} 原文出处须含整数 page 和至少 {MIN_QUOTE} 字的 quote 原文摘录"
    return (f"{source_id} 第 {page} 页及相邻页找不到引文「{quote[:30]}」；请逐字摘录已读原文，"
            f"不连续处用……分隔且每段至少 {MIN_SEGMENT} 字，不要拼接表格单元或改写")


def check_citations(cites, registry, table) -> tuple[list[str], dict[str, dict]]:
    """Return errors and the cited calculation chain; invalid citations grant no rows."""
    if not isinstance(cites, list) or not all(isinstance(c, dict) for c in cites):
        return ["出处必须是对象数组"], {}
    errors = []
    rows = {r["id"]: r for r in table}
    # Follow stored inputs once per row, including shared and cyclic chains.
    pending = [c["ref"] for c in cites if isinstance(c.get("ref"), str)]
    linked = {}
    while pending:
        ref = pending.pop()
        if ref in linked or ref not in rows:
            continue
        linked[ref] = rows[ref]
        pending.extend(i["ref"] for i in rows[ref].get("calculation", {}).get("inputs", []) if "ref" in i)
    from a_share_research.industry import validate_rows
    try:
        validate_rows(list(linked.values()), table)
    except ValueError as exc:
        errors.append(str(exc))
    for cite in cites:
        if "ref" in cite:
            if any(k in cite for k in ("source", "page", "quote")) or (cite.get("period") is not None and not isinstance(cite["period"], str)):
                errors.append("表格出处与原文出处不能混用，期间须为文字键")
                continue
            row = rows.get(cite["ref"]) if isinstance(cite["ref"], str) else None
            periods = set((row or {}).get("values", {}))
            if str(cite["ref"]).startswith("C."):
                periods.update(i.get("period") for i in ((row or {}).get("calculation") or {}).get("inputs", []))
            if row is None or (cite.get("period") and cite["period"] not in periods):
                errors.append(f"所引数据行或期间不存在：{cite.get('ref')}；请使用已存行及其实际期间")
        else:
            source_id = cite.get("source", "D0")
            source = registry.get(source_id) if isinstance(source_id, str) else None
            if not source or not quote_match(cite, registry):
                errors.append(_quote_error(cite, source))
                continue
            # These optional fields describe document identity, not the period/subject of every claim.
            for field in ("code", "period"):
                if cite.get("source_" + field) and cite["source_" + field] != source["document"][field]:
                    errors.append("所声明的原文主体或报告期与来源不符")
    return errors, {} if errors else linked


def citation_errors(cites, registry, table):
    errors, _ = check_citations(cites, registry, table)
    return errors


def citation_link(cite, registry):
    source_id = cite.get("source", "D0")
    source = registry.get(source_id, {}) if isinstance(source_id, str) else {}
    url = safe_url(source.get("document", {}).get("url"))
    matched = quote_match(cite, registry)
    # Report-only legacy manifests have page numbers but no page texts: give the PDF, not false precision.
    return {"url": urldefrag(url)[0] + f"#page={matched[0]}" if url and matched else url,
            "pages": matched or [], "page_basis": "matched" if matched else "unverified"}


def report_source_view(body, material=None):
    """Fail visibly on conflicting old metadata; never silently pick a source identity."""
    try:
        return {"sources": report_sources(body, material), "error": None}
    except EvidenceError:
        return {"sources": {}, "error": "已存来源身份或页码存在冲突，暂不提供原文链接；需核对原始材料记录。"}


NUMBER = re.compile(r"[-−－+]?\d[\d,]*(?:\.\d+)?(?![\d.])(?!\s*[年月日])")
ISO_DATE = re.compile(r"(?<!\d)(?:19|20)\d{2}[-/](?:0?[1-9]|1[0-2])[-/](?:0?[1-9]|[12]\d|3[01])(?!\d)")
SCALES = (1, 1e-2, 1e-3, 1e-4, 1e-6, 1e-8, 1e2, 1e4)
CURRENCY_FACTORS = {
    "元": 1.0, "千元": 1e3, "万元": 1e4, "百万元": 1e6, "亿元": 1e8, "万亿元": 1e12,
}
_CURRENCY_UNIT_RE = re.compile(r"\s*(万亿元|亿元|百万元|万元|千元|元)(?!\s*[/／每])")
_RANGE_PREFIX_RE = re.compile(r"(?:\d|[%％倍元万亿股天点])$")
_ANAPHORA_RE = re.compile(r"^\s*(?:若|如果|倘若|如|其|该|此|上述)")
_CLAUSE_END_RE = re.compile(r"[，,。；;！？!?\n]")
_NEGATIVE_CUE_RE = re.compile(
    r"减少|下降|下滑|下跌|回落|降低|缩减|收缩|萎缩|亏损|净流出|流出|负增长|负值|负数|"
    r"降幅|跌幅|折价|跑输|低于|弱于|落后|少于|差额|缺口|减值|计提|冲减|扣减|拖累|"
    r"倒挂|收窄|缩水|赤字|减记|少增|多亏|转亏|下调|下修|压降|压缩|偏低|低估|"
    r"支出|支付|净偿还|偿还|开支|回购|分红|派息|减持|净卖出|损失|坏账|减亏|"
    r"下行|走弱|恶化|承压|回撤|负|亏|降|跌|少|低|占用|占款|消耗|经营性应收(?:项目)?增加"
)


@dataclass(frozen=True)
class CheckedFigure:
    value: float
    decimals: int
    sign: int | None = None
    allows_negative: bool = False
    unit: str | None = None
    start: int = 0


@dataclass(frozen=True)
class SupportCandidate:
    value: float
    unit: str | None = None
    assumed: bool = False


def normalize_currency_unit(unit: str | None) -> str | None:
    if not isinstance(unit, str):
        return None
    cleaned = unit.strip().removeprefix("人民币").strip()
    return cleaned if cleaned in CURRENCY_FACTORS else None


def _blank_iso_dates(text: str) -> str:
    return ISO_DATE.sub(lambda m: " " * len(m[0]), text)


def _normalize_number_token(token: str) -> str:
    return token.replace(",", "").replace("−", "-").replace("－", "-")


def _is_range_hyphen(token: str, before: str) -> bool:
    return token[:1] in ("-", "−", "－") and bool(_RANGE_PREFIX_RE.search(before))


def _trailing_negative_cue(after: str) -> bool:
    """A direction word following the figure in the same clause, e.g. "1.57亿元的经营现金净流出"."""
    end = _CLAUSE_END_RE.search(after)
    return bool(_NEGATIVE_CUE_RE.search(after[: end.start() if end else None][:16]))


def _number_tokens(cleaned: str):
    for match in NUMBER.finditer(cleaned):
        clean = _normalize_number_token(match[0])
        decimals = len(clean.partition(".")[2])
        raw = float(clean)
        if decimals == 0 and (abs(raw) <= 12 or 1900 <= abs(raw) <= 2100):
            continue  # ordinals, months, years
        yield match, raw, decimals


def checked_numbers(text: str) -> list[CheckedFigure]:
    cleaned = _blank_iso_dates(text)
    out = []
    for match, raw, decimals in _number_tokens(cleaned):
        token = match[0]
        value = abs(raw)
        before = cleaned[:match.start()]
        if token.startswith("+"):
            sign: int | None = 1
        elif token[:1] in ("-", "−", "－"):
            sign = None if _is_range_hyphen(token, before) else -1
        else:
            sign = None
        boundary = max((cleaned.rfind(sep, 0, match.start()) for sep in ("。", "！", "？", "!", "?", "\n")), default=-1)
        clause = cleaned[boundary + 1 : match.start()]
        window = cleaned[max(0, match.start() - 40) : match.start()] if (boundary >= 0 and _ANAPHORA_RE.match(clause)) else clause[-40:]
        allows_negative = (sign == -1) or (sign is None and (bool(_NEGATIVE_CUE_RE.search(window))
                                                            or _trailing_negative_cue(cleaned[match.end():])))
        unit_match = _CURRENCY_UNIT_RE.match(cleaned[match.end():])
        out.append(CheckedFigure(value=value, decimals=decimals, sign=sign,
                                 allows_negative=allows_negative,
                                 unit=unit_match[1] if unit_match else None,
                                 start=match.start()))
    return out


def quote_candidates(text: str) -> list[SupportCandidate]:
    cleaned = _blank_iso_dates(text)
    out = []
    for match, val, _ in _number_tokens(cleaned):
        token = match[0]
        raw_before = cleaned[:match.start()]
        before, after = raw_before.rstrip(), cleaned[match.end():].lstrip()
        if _is_range_hyphen(token, raw_before):
            val = abs(val)
        if val >= 0 and any(before.endswith(left) and after.startswith(right)
                            for left, right in (("(", ")"), ("（", "）"))):
            if re.search(r"[,.]", token):
                out.append(SupportCandidate(-val))
            else:
                out.extend((SupportCandidate(val), SupportCandidate(-val)))
        elif val > 0 and (_NEGATIVE_CUE_RE.search(raw_before[-8:]) or _trailing_negative_cue(cleaned[match.end():])):
            out.extend((SupportCandidate(val), SupportCandidate(-val)))
        else:
            out.append(SupportCandidate(val))
    return out


def figure_support(figure: CheckedFigure, candidates: list[SupportCandidate]) -> SupportCandidate | None:
    """A disclosed match takes precedence over a matching assumption, regardless of citation order."""
    assumed = None
    tolerance = 0.5 * 10 ** -figure.decimals + 1e-9
    for cand in candidates:
        if figure.value > tolerance:
            if figure.sign == -1 and cand.value > 0:
                continue
            if (figure.sign == 1 or (figure.sign is None and not figure.allows_negative)) and cand.value < 0:
                continue
        if figure.unit is not None and cand.unit is not None:
            scales = (CURRENCY_FACTORS[cand.unit] / CURRENCY_FACTORS[figure.unit],)
        else:
            scales = SCALES
        if any(abs(abs(cand.value) * s - figure.value) <= tolerance for s in scales):
            if not cand.assumed:
                return cand
            assumed = cand
    return assumed


def signed_numbers(text: str) -> list:
    """Every figure in `text` as an exact Decimal, reading accounting parentheses as negative.

    "(18,271,433,398.44)" is only the negative amount; a bare integer such as the note number in
    "附注七(12)" is ambiguous, so it stays available with either sign.
    """
    out = []
    for match in NUMBER.finditer(text):
        token = Decimal(_normalize_number_token(match[0]))
        before, after = text[:match.start()].rstrip(), text[match.end():].lstrip()
        if token >= 0 and any(before.endswith(left) and after.startswith(right) for left, right in (("(", ")"), ("（", "）"))):
            out += [-token] if re.search(r"[,.]", match[0]) else [token, -token]
        else:
            out.append(token)
    return out
