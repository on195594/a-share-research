"""Read-only discovery and explicit report comparisons; never submits research."""
import json
import logging
import os
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, DecimalException, ROUND_HALF_UP
from pathlib import Path

from a_share_research import report as report_body
from a_share_research import charts, db, research_queries, revisions, stance as stances, valuation
from a_share_research import disclosure_checks
from a_share_research.core import stock_codes
from a_share_research.core.market_data import QUARTER_ENDS
from a_share_research.valuation import finite_number

PAGE_SIZE = 20
RECENT_FAILURE_DAYS = 30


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


def method_card(slug: str) -> dict | None:
    """The owner can open a reviewed card, not an arbitrary file or a draft."""
    root = Path(os.environ.get("METHOD_CARDS_DIR") or Path(__file__).resolve().parent.parent / "method-cards")
    path = next((p for p in root.glob("*.md") if p.stem == slug), None)
    if path is None:
        return None
    page = re.fullmatch(r"---\n(.*?)\n---\n(.*)", path.read_text(encoding="utf-8"), re.S)
    if not page or (meta := _frontmatter(page[1])).get("status") != "stable" or not meta.get("title"):
        logging.getLogger(__name__).warning("方法卡未载入（需 frontmatter 含 title 且 status: stable）：%s", path.name)
        return None
    return {"title": meta["title"], "text": page[2].strip(),
            "source_urls": re.findall(r"https?://[^\s,\]]+", meta.get("sources", ""))}


def stance_decision(stance: report_body.Stance | None, stance_calc: report_body.StanceCalc | None,
                    valuation_calc: report_body.ValuationCalc | None) -> dict | None:
    """Display the saved stance, its valid price barrier and the valuation boundary."""
    if not stance:
        return None
    action = stance["action"]
    out = dict(action=action, text=stance["text"], cites=stance["cites"],
               has_prices=False, close=None, hurdle=None, valid_until=None, annual_return=None)
    for key, applicable in (("add_trigger", "现在分批"), ("trigger", "等证据")):
        out[key] = stance.get(key) if action == applicable else None

    close = valuation_calc.get("close") if valuation_calc else None
    v2 = valuation_calc.get("v2") if valuation_calc else None
    hurdle = stance_calc.get("price") if stance_calc else None
    if hurdle is None and v2:
        hurdle = v2["support_below"]
    if close is not None and close > 0 and hurdle is not None and hurdle > 0:
        out.update(has_prices=True, close=round(float(close), 2), hurdle=round(float(hurdle), 2))
    if action == "等价格" and stance_calc:
        out["valid_until"] = stance_calc.get("valid_until")
    if v2:
        out["annual_return"] = round(float(v2["annual_return"]) * 100, 1)
    out["zone"] = (v2 and v2["zone"]) or (valuation_calc.get("zone") if valuation_calc else None)
    out["boundary"] = stances.on_boundary(valuation_calc) is True
    out["flip_distance"] = stances.flip_distance(valuation_calc)
    return out


def peer_snapshots(body: report_body.Report) -> list[dict]:
    """Project saved cumulative peer data. Only the two known T.* definitions and C.* ratios on those exact operands qualify."""
    metrics = (('net_profit', '归母净利润'), ('op_cash', '经营活动现金流净额'))
    table = body['table']
    indexed = {}
    for row in table:
        indexed.setdefault(row['id'], []).append(row)

    def code(value):
        match = stock_codes.CODE_RE.fullmatch(str(value))
        return match[1] if match else None

    def period_conflict(*records):
        # Old T.* rows inherit the generator's cumulative/consolidated contract.
        # Explicit contrary (or unrecognised) metadata must never be overridden by a date.
        for metadata in records:
            kind, report_type = metadata.get('period_type'), metadata.get('report_type')
            if kind is not None and kind != 'cumulative':
                return True
            if report_type is not None and (type(report_type) not in (str, int) or str(report_type) != '1'):
                return True
        return False

    def periods(prefix):
        result = set()
        for key, _ in metrics:
            for row in indexed.get(prefix + 'T.' + key, []):
                for period in row['values'].keys() | row.get('unavailable', {}).keys():
                    if len(period) == 10 and period[5:] in QUARTER_ENDS:
                        try:
                            result.add(date.fromisoformat(period).isoformat())
                        except ValueError:
                            pass  # An unknown period cannot become a comparison date.
        return result

    def cell(prefix, company, key, label, period):
        ref = prefix + 'T.' + key
        candidates = indexed.get(ref, [])
        result = {'ref': ref, 'value': None, 'reason': '未记录该指标'}
        if len(candidates) != 1:
            return result | {'reason': '记录标识重复，无法确定口径' if candidates else result['reason']}
        row = candidates[0]
        row_label = row['label']
        known_label = row_label == label if not prefix else row_label.endswith('·' + label) and row_label != '·' + label
        if not known_label or row['unit'] != '亿元':
            return result | {'reason': '指标定义或单位不一致'}
        source = row.get('source')
        if not source or source.get('provider') != 'TuShare' or code(source.get('code')) != company:
            return result | {'reason': '来源或公司标识不完整/不一致'}
        if period_conflict(row, source):
            return result | {'reason': '显式期间或报表类型与累计合并口径不一致或无法识别'}
        unavailable = row.get('unavailable', {})
        if period in unavailable:
            reason = unavailable[period]
            return result | {'reason': reason if reason and reason.strip()
                             else '该期间已标记不可用，原因未记录'}
        value = row['values'].get(period)
        if finite_number(value) is None:
            return result | {'reason': '该共同期间未记录有效数值'}
        period_note = ('原行明确记录累计期间类型；本页未重新核对原始资料。'
                       if row.get('period_type') == 'cumulative' or source.get('period_type') == 'cumulative'
                       else '累计口径沿用生成时契约，原行未保存独立期间类型。')
        return result | {'value': value, 'reason': '', 'source': source, 'label': row_label, 'period_note': period_note}

    def ratio(cells, period):
        result = {'value': None, 'reason': '未记录可确切映射的同期间程序计算'}
        profit, cash = cells
        if profit['value'] is not None and finite_number(profit['value']) <= 0:
            return result | {'reason': '归母净利润为零，比率不适用' if finite_number(profit['value']) == 0
                             else '归母净利润为负，比率不适用；保留原金额供核对'}
        if any(c['value'] is None for c in cells):
            return result | {'reason': '计算所需的同口径原值不完整'}
        matches = []
        for row in table:
            calculation = row.get('calculation')
            if not row['id'].startswith('C.') or len(indexed[row['id']]) != 1 or calculation is None:
                continue
            operands = calculation['inputs']
            if (calculation['operation'] != 'ratio' or calculation['formula'] != 'left / right'
                    or row['unit'] != '倍' or len(operands) != 2):
                continue
            if any(v.get('ref') != c['ref'] or v.get('period') != period
                   or v['unit'] != '亿元' or v.get('value_field', 'values') not in ('values', 'exact_values')
                   for v, c in zip(operands, (cash, profit))):
                continue
            expected_inputs = [finite_number(indexed[c['ref']][0].get(v.get('value_field', 'values'), {}).get(period))
                               for v, c in zip(operands, (cash, profit))]
            if any(expected is None or finite_number(v['value']) != expected
                   for v, expected in zip(operands, expected_inputs)):
                continue
            if period_conflict(row, row.get('source', {}), calculation, *operands):
                continue
            normalized = calculation.get('normalized_inputs')
            if normalized is not None and (len(normalized) != 2 or
                    any(v['unit'] != '亿元' or finite_number(v['value']) != expected
                        for v, expected in zip(normalized, expected_inputs))):
                continue
            if normalized is not None and period_conflict(*normalized):
                continue
            value = row['values'].get('result')
            try:
                expected = (expected_inputs[0] / expected_inputs[1]).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
            except DecimalException:
                continue
            if finite_number(value) == expected:
                matches.append(result | {'value': value, 'reason': '', 'ref': row['id'],
                                         'calculation': calculation})
        return matches[0] if len(matches) == 1 else result | {
            'reason': '存在多条匹配计算，未自动选择' if matches else result['reason']}

    subject = code(body.get('code'))
    if not subject:
        return []
    peers = list(dict.fromkeys(m[1] for ref in indexed if (m := re.fullmatch(r'P(\d{6})\.T\..+', ref)) and m[1] != subject))
    snapshots = []
    for peer in peers:
        prefix = f'P{peer}.'
        peer_rows = [(r, label) for key, label in metrics for r in indexed.get(prefix + 'T.' + key, [])]
        names = {name for r, _ in peer_rows if (name := r.get('source', {}).get('name'))}
        if not names:
            names = {r['label'].rsplit('·', 1)[0] for r, label in peer_rows
                     if r['label'].endswith('·' + label)}
        name = next(iter(names)) if len(names) == 1 else peer
        item = {'name': name, 'code': peer, 'subject_name': body.get('name') or subject, 'subject_code': subject}
        common = periods('') & periods(prefix)
        if not common:
            snapshots.append(item | {'reason': '未记录可对齐的共同累计期间。', 'rows': []})
            continue
        period = max(common)
        rows = [{'label': label, 'unit': '亿元', 'cells': [cell('', subject, key, label, period),
                                                        cell(prefix, peer, key, label, period)]}
                for key, label in metrics]
        comparable = any(all(c['value'] is not None for c in row['cells']) for row in rows)
        # A lone company value is not a comparison. Keep the reasons, not an empty numeric table.
        if not comparable:
            reasons = list(dict.fromkeys(c['reason'] for row in rows for c in row['cells'] if c['reason']))
            snapshots.append(item | {'period': period, 'reason': '；'.join(reasons), 'rows': []})
            continue
        calculations = [ratio([r['cells'][i] for r in rows], period) for i in (0, 1)]
        if any(c['value'] is not None for c in calculations):
            rows.append({'label': '合并经营现金流 / 归母净利润', 'unit': '倍', 'calculated': True, 'cells': calculations})
        entry = item | {'period': period, 'rows': rows, 'ratio_missing': not any(c['value'] is not None for c in calculations),
                        'ratio_reasons': calculations}
        snapshots.append(entry | {'chart': charts.peer_bars(entry)})
    return snapshots


def evidence_context(body: report_body.Report, coverage: str | None) -> dict:
    """Keep report dates separate. A partial source set is never an evidence cutoff."""
    documents = [body.get('document')] + [s['document'] for k, s in body['sources'].items() if k != 'D0']
    dates = set()
    missing = 0
    for document in documents:
        raw = document.get('announced') if document else None
        try:
            parsed = date.fromisoformat(raw) if raw and len(raw) == 10 else None
        except ValueError:
            parsed = None
        if parsed:
            dates.add(parsed.isoformat())
        else:
            missing += 1
    return {'coverage': coverage, 'announced': sorted(dates), 'missing_dates': missing,
            'gaps': list(dict.fromkeys(body.get('gaps', [])))}


def _company_key(code):
    try:
        return stock_codes.normalize_key(code)
    except ValueError:
        return None


def latest_reports(conn, *, query: str = "", codes: list[str] | None = None,
                   passed: bool = False, since: str | None = None, code_prefix: str | None = None,
                   limit: int = -1, offset: int = 0) -> list:
    """Select the latest eligible non-replay blind report per company after date/pass filters.
    Match historical names and codes literally and count only eligible source reports."""
    where, params = [research_queries.RESEARCH_BLIND], []
    if codes is not None:
        keys = [key for code in codes if (key := _company_key(code)) is not None]
        if not keys:
            return []
        where.append(f"p.company_key IN ({','.join('?' for _ in keys)})")
        params.extend(keys)
    if passed:
        where.append("p.passed = 1")
    if since is not None:
        where.append("p.created_at >= ?")
        params.append(since)
    if code_prefix is not None:
        key = _company_key(code_prefix)
        if key is None:
            return []
        where.append("p.company_key = ?")
        params.append(key)
    return conn.execute(f"""
        WITH latest AS (
            SELECT p.code, MAX(p.id) AS id, SUM(u.batch_id IS NULL) AS own
            FROM reports p JOIN runs u ON u.id = p.run_id WHERE {" AND ".join(where)}
            GROUP BY p.company_key HAVING MAX(instr(lower(COALESCE(p.name, '')), lower(?)) > 0 OR instr(lower(p.code), lower(?)) > 0)
        ), selected AS (SELECT * FROM latest ORDER BY id DESC LIMIT ? OFFSET ?)
        SELECT r.id, r.code, r.name, r.passed, r.verdict, r.created_at, s.own, u.batch_id IS NOT NULL AS from_batch, r.coverage
        FROM selected s JOIN reports r ON r.id = s.id JOIN runs u ON u.id = r.run_id ORDER BY r.id DESC
    """, (*params, query, query, limit, offset)).fetchall()


def search_reports(conn, query: str, page: int = 1, *, page_size: int = PAGE_SIZE) -> tuple[list, bool]:
    rows = latest_reports(conn, query=query, limit=page_size + 1, offset=(page - 1) * page_size)
    return rows[:page_size], len(rows) > page_size


SEARCH_SECTIONS = {'memo': '研究备忘录', 'risks': '风险与反证', 'checkpoints': '下期检查点', 'answer': '问题回答', 'business': '业务',
                   'financial': '财务', 'stance': '研究立场', 'prior_status': '旧议程状态'}
SEARCH_MAX_TERMS = 5
SEARCH_MAX_LENGTH = 100
SEARCH_REPORT_BATCH_SIZE = 8


def _search_entries(body: report_body.Report, section: str | None):
    if "evidence_index" in body:
        for i, paragraph in enumerate(body["evidence_index"]):
            if section in (None, "memo", paragraph["section"]):
                yield f"memo[{i}]", (paragraph.get("heading", "") + "\n" + paragraph["text"]).strip()
        names = ("prior_status",)
    else:
        names = tuple(name for name in SEARCH_SECTIONS if name != "memo")
    for name in names:
        value = body.get(name)
        if not value or section not in (None, name):
            continue
        if name == "stance":
            yield name, value["text"]
        else:
            for i, item in enumerate(value):
                yield f"{name}[{i}]", item["text"]


def search_items(conn, query: str, *, code: str | None = None, section: str | None = None, history: bool = False,
                 page: int = 1, page_size: int = PAGE_SIZE) -> tuple[list[dict], bool]:
    """Literal AND search of saved items, newest first. Unless history is requested, select each company's
    current card before matching. Revisit indexing if measured production P95 exceeds one second."""
    query = query.strip()
    terms = [term.casefold() for term in query.split()]
    if not terms or len(query) > SEARCH_MAX_LENGTH or len(terms) > SEARCH_MAX_TERMS:
        raise research_queries.RequestError(f"查询须为 1–{SEARCH_MAX_LENGTH} 字、最多 {SEARCH_MAX_TERMS} 个词")
    if code is not None:
        try:
            code = stock_codes.normalize_key(code)
        except ValueError as exc:
            raise research_queries.RequestError("公司代码必须为六位数字") from exc
    if section is not None and section not in SEARCH_SECTIONS:
        raise research_queries.RequestError("章节仅限：" + "、".join(SEARCH_SECTIONS))
    # Select lightweight metadata first: extracting JSON before sorting/fetchall would parse every
    # candidate even when the first few reports already fill the requested page.
    fields = ('evidence_index', *(key for key in SEARCH_SECTIONS if key != 'memo'))
    rows = conn.execute(f"""
        SELECT id, code, name, created_at, coverage FROM (
            SELECT r.id, r.code, r.name, r.created_at, r.coverage,
                   ROW_NUMBER() OVER (PARTITION BY r.company_key ORDER BY r.created_at DESC, r.id DESC) AS position
            FROM reports r JOIN runs u ON u.id = r.run_id WHERE {research_queries.BLIND_FORMAL_REPORT}
              AND (? IS NULL OR r.company_key = ?))
        WHERE (? OR position = 1) ORDER BY created_at DESC, id DESC
    """, (code, code, int(history))).fetchall()
    start, matched = (page - 1) * page_size, []
    for offset in range(0, len(rows), SEARCH_REPORT_BATCH_SIZE):
        batch = rows[offset:offset + SEARCH_REPORT_BATCH_SIZE]
        bodies = _report_fields(conn, [row['id'] for row in batch], fields)
        # Keep metadata order and tolerate maintenance deletions between reads.
        for row in batch:
            body = bodies.get(row['id'])
            if body is None:
                continue
            for location, text in _search_entries(body, section):
                if all(term in text.casefold() for term in terms):
                    matched.append({'report_id': row['id'], 'code': row['code'], 'name': row['name'],
                                    'created_at': row['created_at'], 'period': row['coverage'],
                                    'location': location, 'text': text})
            if len(matched) > start + page_size:
                return matched[start:start + page_size], True
    return matched[start:], False


def item_link(report_id: int, location: str) -> str:
    """Where a search hit sits on the report page; ?claim= opens its fold and its sources."""
    match = re.fullmatch(r"([a-z_]+)\[(\d+)\]", location)
    if not match:
        return f"/reports/{report_id}#{location}"
    return f"/reports/{report_id}?claim={match[1]}:{match[2]}#claim-{match[1]}-{match[2]}"


def _memo_links(report_id: int, body: report_body.Report) -> dict[str, str]:
    links = {}
    for i, paragraph in enumerate(body.get('evidence_index', [])):
        name = paragraph['section']
        link = item_link(report_id, f'memo[{i}]')
        links.setdefault(name, link)
        if "ordinal" in paragraph:
            links[f'{name}[{paragraph["ordinal"]}]'] = link
    return links


def search_scope(conn, query: str) -> tuple | None:
    """Resolve one named company and the remaining search terms. Single characters and partial codes stay content terms."""
    terms = query.split()
    if len(query) > SEARCH_MAX_LENGTH or not 2 <= len(terms) <= SEARCH_MAX_TERMS:
        return None
    named, rest = {}, []
    for term in terms:
        rows = [] if len(term) < 2 or (term.isdigit() and len(term) != 6) else latest_reports(
            conn, query=term, limit=2)
        if len(rows) == 1:
            named[stock_codes.normalize_key(rows[0]["code"])] = rows[0]
        else:
            rest.append(term)
    return (next(iter(named.values())), rest) if len(named) == 1 and rest else None


def library_results(conn, query: str, *, history: bool = False, whole_library: bool = False, page: int = 1) -> dict:
    """One research-library query: the companies it names and the report items containing it, paged together."""
    companies, more = search_reports(conn, query, page)
    results = {"companies": companies, "hits": [], "more": more, "scope_company": None, "error": ""}
    if not query:
        return results
    scope = None if companies or whole_library else search_scope(conn, query)
    if scope:
        results["scope_company"] = scope[0]
        results["companies"] = [scope[0]] if page == 1 else []
    try:
        hits, hits_more = search_items(conn, " ".join(scope[1]) if scope else query,
                                       code=stock_codes.normalize_key(scope[0]["code"]) if scope else None, history=history, page=page)
    except research_queries.RequestError as exc:
        return results | {"error": str(exc)}
    if hits:
        codes = sorted({stock_codes.normalize_key(hit["code"]) for hit in hits})
        latest = {stock_codes.normalize_key(row["code"]): dict(row)
                  for row in latest_reports(conn, codes=codes)}
        results["hits"] = [hit | {"latest": latest.get(stock_codes.normalize_key(hit["code"])), "label": SEARCH_SECTIONS[hit["location"].split("[")[0]],
                                  "url": item_link(hit["report_id"], hit["location"])} for hit in hits]
    return results | {"more": more or hits_more}


def prior_agenda(conn, body: report_body.Report) -> list[dict]:
    """prior_status with each old item's wording, resolved against the immutable prior report."""
    entries = body['prior_status']
    if not entries:
        return []
    report_id = body['prior']['report_id'] if body['prior'] else None
    previous = _report_fields(conn, [report_id], ('risks', 'checkpoints', 'evidence_index')).get(report_id)
    links = _memo_links(report_id, previous) if previous else {}
    resolved = []
    for entry in entries:
        name, index = entry['ref'][:-1].split('[')
        items = previous[name] if previous else []
        found = items[int(index)] if int(index) < len(items) else None
        resolved.append(entry | {'previous': found['text'] if found else None,
                                 'previous_label': f"{'旧风险' if name == 'risks' else '旧检查点'}第 {int(index) + 1} 条",
                                 'previous_url': links.get(entry['ref']) or item_link(report_id, entry['ref'])})
    return resolved


def assumption_revisions(conn, body: report_body.Report) -> dict | None:
    """What this report changed in its assumptions since the report it follows, both read as frozen."""
    if not body['prior']:
        return None
    report_id = body['prior']['report_id']
    previous = _report_fields(conn, [report_id], ('valuation', 'valuation_calc', 'checkpoints')).get(report_id)
    if previous is None:
        return None
    return {'report_id': report_id, **revisions.compare(revisions.terms(previous), revisions.terms(body), body['table'])}


def recent_report(conn, code: str):
    rows = latest_reports(conn, code_prefix=code, passed=True,
                          since=datetime.now(db.SHANGHAI).date().isoformat(), limit=1)
    return report(conn, rows[0]["id"]) if rows else None


def _report_fields(conn, ids, fields: tuple[str, ...]) -> dict[int, report_body.Report]:
    """Project only named paths from a batch of report bodies, keeping their schema order."""
    projection = research_queries.report_fields_sql(fields, column='body')
    marks = ','.join('?' for _ in ids)
    rows = conn.execute(f"SELECT id, {projection} AS fields FROM reports WHERE id IN ({marks})", ids)
    return {r['id']: report_body.load_report_body(r['fields'], fields=fields) for r in rows}


def comparison(conn, report) -> dict:
    body = report_body.load_report_body(report['body'], conn)
    run = conn.execute('SELECT request, status FROM runs WHERE id = ?', (report['run_id'],)).fetchone()
    return compare_with_parent(conn, report, body, run)


def compare_with_parent(conn, report, body: report_body.Report, run) -> dict:
    """Resolve only saved parent/prior identities, never chronological neighbours."""
    request = (json.loads(run['request'] or '{}') or {}) if run else {}
    requested = request.get('parent_report_id')
    parent = body['parent_report_id']
    if not isinstance(requested, int):
        requested = None
    if parent is not None and requested is not None and requested != parent:
        return {'parent_report_id': None, 'baseline_status': 'conflict',
                'reason': '关联原报告记录不一致，无法可靠对照。'}
    parent = parent or requested
    if not parent and body['prior']:
        parent = body['prior']['report_id']
    if parent is None or parent == report['id']:
        return {'parent_report_id': None, 'baseline_status': 'not_linked',
                'reason': '未记录明确关联的原报告，不能按研究时间自动配对。'}
    old = conn.execute('SELECT r.id, r.run_id, r.code, r.name, r.period, r.passed, r.verdict, r.created_at,'
                       f' r.coverage, r.body, u.request, u.status, ({research_queries.BLIND_FORMAL_REPORT}) AS blind_formal'
                       ' FROM reports r JOIN runs u ON u.id = r.run_id'
                       ' WHERE r.id = ?', (parent,)).fetchone()
    if old is None or old['code'] != report['code']:
        return {'parent_report_id': parent, 'baseline_status': 'missing' if old is None else 'not_same_code',
                'reason': '关联原报告不存在或不属于同一家公司，无法对照。'}
    before = report_body.load_report_body(old['body'], conn)
    previous_request = json.loads(old['request'] or '{}') or {}
    baseline_status = ('ready' if old['status'] == 'done' and old['passed']
                       else 'failed' if old['status'] == 'failed' and not old['passed'] else 'not_ready')
    result = {'parent_report_id': parent, 'baseline_status': baseline_status,
              'old': dict(old) | {'body': before}, 'new': dict(report) | {'body': body},
              'old_question': previous_request.get('question') or before.get('question'),
              'new_question': request.get('question') or body.get('question'),
              'old_document': before.get('document'), 'new_document': body.get('document'),
              'old_ready': research_queries.ready(old['status'], old['passed']),
              'new_ready': bool(run and research_queries.ready(run['status'], report['passed']))}
    old_rows, new_rows = before['table'], body['table']
    if not result['new_ready'] or not result['old_ready']:
        result['reason'] = '至少一份报告尚未就绪，暂不能对照。'
    elif not old_rows or not new_rows:
        result['reason'] = '至少一份报告未记录财务表，无法计算指标变化。'
    else:
        result.update(table_comparison(old_rows, new_rows))
    return result


def table_comparison(old_rows: list[report_body.TableRow], new_rows: list[report_body.TableRow]) -> dict:
    """Compare same-definition statement and valuation rows, collecting dropped periods and excluded metrics.
    Peer rows and per-report C.* ids are outside this comparison. Unknown identities are reported as exclusions."""
    def compared(row):
        return row['id'].startswith('T.') or row['id'] in VALUATION
    old_rows = [r for r in old_rows if compared(r)]
    new_rows = [r for r in new_rows if compared(r)]
    # K2's deterministic comparison assumes identical row semantics. Exclude mismatched
    # units/labels and incomplete legacy rows instead of comparing unlike quantities.
    def valid(row):
        return row['id'] and row['label'] and row['unit']
    old_map = {r['id']: r for r in old_rows if valid(r)}
    new_map = {r['id']: r for r in new_rows if valid(r)}
    incompatible = {key for key in old_map.keys() & new_map.keys()
                    if any(old_map[key][k] != new_map[key][k] for k in ('unit', 'label'))}
    excluded = sorted({r['label'] or r['id'] or '未知指标' for r in old_rows + new_rows
                       if not valid(r) or r['id'] in incompatible})
    old_table = [r for key, r in old_map.items() if key not in incompatible]
    new_table = [r for key, r in new_map.items() if key not in incompatible]
    if not old_table or not new_table:
        return {'reason': '缺少口径完整且可比较的指标，不能计算变化。', 'excluded': excluded}
    diff = since_prior(old_table, new_table)
    # Empty market snapshots are missing observations, not comparable values.
    diff['valuation'] = [v for v in diff['valuation'] if v['before'] and v['after']]
    # Valuation rows are keyed by market date, so a later snapshot never "drops" the older date.
    missing = sorted({r['label'] for r in old_table if r['id'] not in new_map})
    dropped = sorted({p for r in old_table if r['id'].startswith('T.') and r['id'] in new_map
                      for p in set(r['values']) - set(new_map[r['id']]['values'])})
    return {'diff': diff, 'excluded': excluded, 'missing': missing, 'dropped': dropped}


# Card check-up: saved financial-table rows grouped by what they tell a reader. No scores, no
# derived numbers: each metric is the saved latest value beside the saved value a year earlier.
CARD_DIMENSIONS = (
    ('成长', (('T.revenue', '营业总收入'), ('T.revenue_yoy', '营收同比'), ('T.core_profit_yoy', '扣非同比'))),
    ('盈利', (('T.core_profit', '扣非净利润'), ('T.gross_margin', '毛利率'), ('T.roe', '加权ROE'))),
    ('现金', (('T.net_profit', '归母净利润'), ('T.op_cash', '经营现金流'), ('T.fcf', '经营现金流减购建长期资产'))),
    ('健康', (('T.debt_ratio', '资产负债率'), ('T.cash', '货币资金'), ('T.interest_debt', '四项债务'))),
)
# Saved closing-day valuation, never refreshed.
CARD_MARKET = (('M.pe_ttm', '市盈率'), ('M.pb', '市净率'), ('M.dv_ttm', '股息率'))


def report_judgment(report, body: report_body.Report) -> dict:
    """Use the same frozen judgment in the report and its company card."""
    passed = bool(report['passed'])
    verdict = report['verdict'] if passed and report['verdict'] in report_body.VERDICTS else None
    calc = body['valuation_calc']
    decision = stance_decision(body['stance'], body['stance_calc'], calc) if passed else None
    if decision:
        capped = (valuation.at(calc, calc['close'], calc['as_of']).get('no_rerating_return')
                  if decision['annual_return'] is not None else None)
        decision['no_rerating_return'] = None if capped is None else round(capped * 100, 1)
    return dict(passed=passed, verdict=verdict, summary=(body.get('summary') or '') if passed else '', stance=decision)


def card(report, body: report_body.Report, last_passed=None, *, checks: list[dict] | None = None) -> dict:
    """Project the saved investment card. A failed review hides conclusions and figures and dates any prior pass separately."""
    report = dict(report)  # sqlite3.Row has no .get
    judgment = report_judgment(report, body)
    passed = judgment['passed']

    def texts(key):
        return [i['text'] for i in body[key] if i['text'].strip()] if passed else []

    table = {r['id']: r for r in body['table']}
    items = {item['ref']: item for item in disclosure_checks.items(body)}
    check_views = {}
    for check in checks or []:
        if not passed or check['ref'] not in items:
            continue
        item = items[check['ref']]
        row = table.get(check['metric'], {})
        check_views[check['ref']] = check | {
            'unit': row.get('unit', ''), 'label': row.get('label', check['metric']),
            'condition': (f"{item['op'].replace('>=', '≥').replace('<=', '≤')} {item['value']:g}"
                          if item['kind'] != 'forecast' else None)}
    periods = {p for k, r in table.items() if k.startswith('T.') for p in r['values']}
    latest = max(periods) if periods else None
    prior = (f"{int(latest[:4]) - 1}{latest[4:]}"
             if latest and len(latest) >= 4 and latest[:4].isdigit() else None)
    day = body.get('market_date')
    metrics = {}
    for key, label in [m for _, group in CARD_DIMENSIONS for m in group] + list(CARD_MARKET):
        row = table.get(key)
        at, before = (day, None) if key.startswith('M.') else (latest, prior)
        if not (passed and row and at):
            continue
        values = row['values']
        metrics[key] = {'label': label, 'unit': row['unit'], 'value': values.get(at), 'signed': key.endswith('_yoy'),
                        'unavailable': at in row.get('unavailable', {}),
                        'prior': values.get(before) if before else None}
    dims = [{'label': label, 'metrics': [metrics[k] for k, _ in group if k in metrics]}
            for label, group in CARD_DIMENSIONS]
    dims.append({'label': '估值', 'metrics': [metrics[k] for k, _ in CARD_MARKET if k in metrics]})
    dims = [d for d in dims if any(m['value'] is not None or m['unavailable'] for m in d['metrics'])]
    created_at = report.get('created_at') or ''
    coverage = report.get('coverage') or (latest or report.get('period'))
    calc = body['valuation_calc'] if passed else None
    period_label = (f"{latest[2:4]}年{charts.CUMULATIVE.get(latest[5:], latest[5:])}"
                    if latest and len(latest) >= 7 and latest[:4].isdigit() else (latest or None))
    links = _memo_links(report['id'], body) if passed else {}
    prior = body['prior'] if passed else None
    prior_url = None
    if prior:
        if body['prior_status']:
            prior_url = item_link(report['id'], 'prior-status')
        elif body.get('evidence_index'):
            prior_url = links.get('answer')
        elif body.get('answer'):
            prior_url = item_link(report['id'], 'answer')
    return {'id': report['id'], 'code': report['code'], 'name': report['name'], **judgment,
            'consensus': calc.get('consensus') if calc else None,
            'risks': texts('risks'), 'checkpoints': texts('checkpoints'), 'dims': dims,
            'checks': check_views, 'links': links,
            'open_questions': body['open_questions'] if passed else [],
            'boundary': stances.on_boundary(calc) if passed else None,
            'flip_distance': stances.flip_distance(calc) if passed else None,
            'stance_market_date': day if passed else None,
            'period': period_label, 'created_at': created_at, 'coverage': coverage,
            'market_date': day, 'last_passed': dict(last_passed) if last_passed else None,
            'prior': prior, 'prior_url': prior_url}


def decision_change(conn, head, card, comparison) -> dict | None:
    """Compare saved decision fields, not neighbouring reports or today's price."""
    if not card['passed'] or head['replay_of'] or head['intent'] == 'feedback':
        return None
    independent = head['intent'] == 'blind_second_check'
    if independent:
        from a_share_research import ready_set
        evidence = ready_set.period_evidence(conn, {'code': stock_codes.normalize_key(head['code']), 'report_id': head['id']},
                                             date.fromisoformat(head['created_at'][:10]))
        if evidence.status != '已独立二检':
            return None
        baseline = evidence.cards[1]['report_id']
        fields = ('stance', 'stance_calc', 'valuation_calc')
        old = conn.execute(f"""SELECT r.id,r.verdict,r.coverage,r.period,{research_queries.report_fields_sql(fields)} AS fields
            FROM reports r JOIN runs u ON u.id=r.run_id WHERE r.id=? AND r.company_key=? AND {research_queries.BLIND_FORMAL_REPORT}""",
            (baseline, stock_codes.normalize_key(head['code']))).fetchone()
        if not old:
            return None
        body = report_body.load_report_body(old['fields'], fields=fields)
    elif comparison and comparison.get('new_ready') and comparison['old']['blind_formal']:
        old = comparison['old']
        body = old['body']
    else:
        return None
    previous = stance_decision(body['stance'], body['stance_calc'], body['valuation_calc']) or {}
    current = card['stance'] or {}
    changes = []
    for label, before, after in [('覆盖期', old['coverage'] or old['period'], head['coverage'] or head['period']),
                                 ('判断', old['verdict'], card['verdict']),
                                 ('立场', previous.get('action'), current.get('action')),
                                 ('门槛', previous.get('hurdle'), current.get('hurdle'))]:
        if before == after:
            continue
        if label == '门槛':
            before, after = (f'{v:.2f} 元' if v is not None else '未记录' for v in (before, after))
        changes.append(f"{label} {before or '未记录'} → {after or '未记录'}")
    return dict(id=old['id'], independent=independent, changes=changes)


VALUATION = ("M.pe_ttm", "M.pb", "M.dv_ttm")


def since_prior(old: list[dict], new: list[dict]) -> dict:
    """Reader-only diff of saved rows at matching periods. Report previously uncollected observations separately."""
    before = {r["id"]: r["values"] for r in old}
    rows = [r for r in new if r["id"].startswith("T.")]
    seen = {p for r in old if r["id"].startswith("T.") for p in r["values"]}
    added = sorted({p for r in rows for p in r["values"]} - seen)
    newest = max(seen, default="")
    return {
        "disclosed": [p for p in added if p > newest],
        "backfilled": [p for p in added if p <= newest],  # comparison periods, not new disclosures
        "revised": [{"label": r["label"], "unit": r["unit"], "period": p, "before": before[r["id"]][p], "after": v}
                    for r in rows if r["id"] in before for p, v in r["values"].items()
                    if p in before[r["id"]] and before[r["id"]][p] != v],
        # Rows usually stay in the table with an empty value, so absence is per row and period.
        "uncollected": [r["label"] for r in new
                        if (r["id"].startswith("T.") and any(p in seen and p not in before.get(r["id"], {}) for p in r["values"]))
                        or (r["id"] in VALUATION and r["values"] and r["id"] not in before)],
        "valuation": [{"label": r["label"], "unit": r["unit"], "before": next(iter(before[r["id"]].items()), None),
                       "after": next(iter(r["values"].items()), None), "unchanged": before[r["id"]] == r["values"]}
                      for r in new if r["id"] in VALUATION and r["id"] in before],
    }


def existing_run_ids(conn, run_ids: list[int]) -> set[int]:
    marks = ",".join("?" * len(run_ids))
    return {r[0] for r in conn.execute(f"SELECT id FROM runs WHERE id IN ({marks})", run_ids)} if run_ids else set()


def active_runs(conn) -> list:
    """Queued and running tasks, plus recent failures nobody has retried or asked again."""
    since = (datetime.now(db.SHANGHAI) - timedelta(days=RECENT_FAILURE_DAYS)).isoformat(timespec="seconds")
    return conn.execute("""
        SELECT id, code, name, status, step FROM runs u WHERE kind = 'research' AND
          (status IN ('queued', 'running') OR (status = 'failed' AND replay_of IS NULL AND created_at >= ? AND batch_id IS NULL
           AND NOT EXISTS (SELECT 1 FROM reports r WHERE r.run_id = u.id)
           AND NOT EXISTS (SELECT 1 FROM runs newer WHERE newer.request_id = 'web-retry:' || u.id
               OR (newer.id > u.id AND newer.kind = u.kind AND newer.company_key = u.company_key
                   AND json_remove(newer.request,'$.company_query') IS json_remove(u.request,'$.company_query')))))
        ORDER BY status = 'failed', id DESC LIMIT 30
    """, (since,)).fetchall()


def run(conn, run_id: int):
    return conn.execute("""
        SELECT u.id, u.kind, u.intent, u.code, u.name, u.status, u.step, u.error, u.started_at, u.finished_at,
               u.request, u.replay_of, u.batch_id, r.id AS report_id
        FROM runs u LEFT JOIN reports r ON r.run_id=u.id WHERE u.id=?
    """, (run_id,)).fetchone()


def queue_status(conn, run_id: int) -> tuple[int, dict[str, int]]:
    """Running work precedes every queued run. Rank the rest exactly as the worker claims them."""
    ahead, scans, batches = conn.execute(f"""
        WITH queue AS (
            SELECT id, row_number() OVER (ORDER BY status='running' DESC, {db.QUEUE_ORDER}) - 1 AS ahead
            FROM runs WHERE {db.WORKER_RUN} AND status IN ('running', 'queued')
        )
        SELECT (SELECT ahead FROM queue WHERE id=?),
               (SELECT count(*) FROM scans WHERE status='running'),
               (SELECT count(*) FROM batches WHERE status='screening')
    """, (run_id,)).fetchone()
    return ahead or 0, {"scan": scans, "batch": batches}


def report(conn, report_id: int):
    return conn.execute("SELECT id, run_id, code, name, period, passed, verdict, created_at,"
                        " coverage, body FROM reports WHERE id = ?", (report_id,)).fetchone()


def last_passed_report(conn, code: str):
    return conn.execute(f"SELECT id, created_at FROM reports WHERE id = ({research_queries.LATEST_FORMAL_REPORT_ID})",
                        (stock_codes.normalize_key(code),)).fetchone()


def report_run(conn, run_id: int):
    return conn.execute("SELECT kind, intent, status, request, replay_of, material, batch_id "
                        "FROM runs WHERE id = ?", (run_id,)).fetchone()


_HISTORY_FIELDS = ('question', 'prior', 'parent_report_id')


def _history_columns(fields):
    return f"""NULLIF(json_extract(u.request, '$.question'), '') AS question,
               json_extract(u.request, '$.feedback.text') AS feedback_text,
               {research_queries.report_fields_sql(fields)} AS fields"""


def _history(conn, rows, fields):
    result = []
    for row in rows:
        item = dict(row)
        raw = item.pop('fields')
        body = report_body.load_report_body(raw, conn, fields=fields) if raw else None
        item['question'] = item['question'] or (body.get('question') if body else None)
        item['prior_report_id'] = body['prior']['report_id'] if body and body['prior'] else None
        if body and 'series' in fields:
            item['operating_series'] = body.get('series')
            if item['parent_report_id'] is None:
                item['parent_report_id'] = body['parent_report_id']
        result.append(item)
    return result


def followups(conn, code: str, report_id: int):
    key = _company_key(code)
    if key is None:
        return []
    return _history(conn, conn.execute(f"""
        SELECT u.id, u.status, u.intent, {_history_columns(_HISTORY_FIELDS)}
        FROM runs u LEFT JOIN reports r ON r.run_id = u.id
        WHERE u.kind = 'research' AND u.company_key = ?1 AND (u.parent_report_id = ?2 OR
              (r.company_key = ?1 AND (json_extract(r.body, '$.parent_report_id') = ?2 OR json_extract(r.body, '$.prior.report_id') = ?2)))
        ORDER BY u.id DESC
    """, (key, report_id)), _HISTORY_FIELDS)


def stock_reports(conn, code: str):
    key = _company_key(code)
    if key is None:
        return []
    # History needs metadata and saved series, not every report's full evidence body.
    fields = _HISTORY_FIELDS + ('series',)
    return _history(conn, conn.execute(f"""
        SELECT r.id,r.run_id,r.code,r.name,r.created_at,r.period,r.passed,r.verdict,r.coverage,
               u.intent, u.replay_of, {research_queries.INPUT_MODE} AS input_mode, u.parent_report_id,
               {_history_columns(fields)} FROM reports r JOIN runs u ON u.id = r.run_id
        WHERE r.company_key = ? AND u.kind = 'research' ORDER BY r.id DESC
    """, (key,)), fields)


def batch_list(conn):
    return conn.execute("SELECT id, status, error, created_at, as_of, rule, groups, h1_meta, frozen_at FROM batches ORDER BY id DESC").fetchall()


def batch(conn, batch_id: int):
    return conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()


# The runner records pi's usage per model request: input excludes cache reads, and cost.total stays 0
# when the active profile prices nothing, in which case the pages show tokens and time only.
_USAGE_SUMS = """count(*) AS calls, coalesce(sum(seconds), 0.0) AS seconds,
       coalesce(sum(usage ->> '$.input'), 0) AS input, coalesce(sum(usage ->> '$.output'), 0) AS output,
       coalesce(sum(usage ->> '$.cacheRead'), 0) AS cache_read, coalesce(sum(usage ->> '$.cost.total'), 0.0) AS cost"""

# Matches the scans_label_calls index, so counting requests never parses the summaries.
SCAN_LABEL_CALLS = "CAST(json_extract(summary, '$.label_calls') AS TEXT)"


def run_usage(conn, run_id: int) -> dict:
    """Model requests one research run made, including failed and retried ones."""
    return dict(conn.execute(f"SELECT {_USAGE_SUMS} FROM calls WHERE run_id=?", (run_id,)).fetchone())


def model_usage(conn, months: int = 6) -> dict:
    """Monthly model requests by purpose, newest month first, in Shanghai calendar months."""
    rows = conn.execute(f"""
        WITH research AS (
            SELECT coalesce(strftime('%Y-%m', CASE WHEN json_valid(c.identity)
                                    THEN c.identity ->> '$.request_started_at' END, '+8 hours'),
                            substr(c.created_at, 1, 7)) AS month,
                   CASE WHEN r.intent IN ('batch_screen', 'discovery_screen') THEN 'screen' ELSE 'research' END AS purpose,
                   c.run_id, c.seconds, c.usage
            FROM calls c JOIN runs r ON r.id = c.run_id),
        fast AS (
            SELECT coalesce(strftime('%Y-%m', call.value ->> '$.identity.request_started_at', '+8 hours'),
                            substr(t.created_at, 1, 7)) AS month, t.purpose, t.id AS run_id,
                   call.value ->> '$.seconds' AS seconds, call.value -> '$.usage' AS usage
            FROM (SELECT created_at,'capital' AS purpose,id,calls FROM capital_decision_tasks
                  UNION ALL SELECT created_at,'portfolio',id,calls FROM portfolio_analysis_tasks) t,
                 json_each(t.calls) AS call),
        labels AS (
            SELECT coalesce(strftime('%Y-%m', call.value ->> '$.identity.request_started_at', '+8 hours'),
                            strftime('%Y-%m', call.value ->> '$.created_at', '+8 hours'),
                            substr(coalesce(s.started_at, s.finished_at, s.requested_at), 1, 7)) AS month,
                   'announcement_label' AS purpose, s.id AS run_id,
                   call.value ->> '$.seconds' AS seconds, call.value -> '$.usage' AS usage
            FROM scans s, json_each({SCAN_LABEL_CALLS}) AS call
            WHERE typeof(call.key) = 'integer' AND call.type = 'object'
              AND call.value ->> '$.step' = 'announcement_label'),
        all_calls AS (
            SELECT * FROM research
            UNION ALL SELECT * FROM fast
            UNION ALL SELECT * FROM labels),
        recent AS (SELECT DISTINCT month FROM all_calls WHERE month IS NOT NULL ORDER BY month DESC LIMIT ?)
        SELECT month, purpose, count(DISTINCT run_id) AS runs, {_USAGE_SUMS}
        FROM all_calls
        WHERE month IN (SELECT month FROM recent)
        GROUP BY month, purpose ORDER BY month DESC, purpose
    """, (months,)).fetchall()
    by_month: dict[str, dict] = {}
    for row in rows:
        month = by_month.setdefault(row['month'], {'month': row['month'], 'purposes': {}})
        month['purposes'][row['purpose']] = {k: row[k] for k in row.keys() if k not in ('month', 'purpose')}
    for month in by_month.values():
        month['total'] = {key: sum(p[key] for p in month['purposes'].values())
                          for key in ('runs', 'calls', 'seconds', 'input', 'output', 'cache_read', 'cost')}
    reports = dict(conn.execute("""
        SELECT substr(r.created_at, 1, 7), count(*)
        FROM reports r JOIN runs u ON u.id = r.run_id
        WHERE r.passed = 1 AND u.status = 'done' AND u.replay_of IS NULL
        GROUP BY 1""").fetchall())
    for month in by_month.values():
        month['reports'] = reports.get(month['month'], 0)
    return {'months': list(by_month.values()), 'priced': any(m['total']['cost'] for m in by_month.values())}
