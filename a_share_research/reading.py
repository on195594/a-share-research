"""Read-only discovery and explicit report comparisons; never submits research."""
import json
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, DecimalException, ROUND_HALF_UP

from a_share_research import report as report_body
from a_share_research import charts, db, research_queries, stance as stances
from a_share_research import disclosure_checks
from a_share_research.core import stock_codes

PAGE_SIZE = 20
RECENT_FAILURE_DAYS = 30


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

    def number(value):
        if value is None:
            return None
        try:
            parsed = Decimal(value)
            return parsed if parsed.is_finite() else None
        except DecimalException:
            return None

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
                    if len(period) == 10 and period[5:] in ('03-31', '06-30', '09-30', '12-31'):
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
        if number(value) is None:
            return result | {'reason': '该共同期间未记录有效数值'}
        period_note = ('原行明确记录累计期间类型；本页未重新核对原始资料。'
                       if row.get('period_type') == 'cumulative' or source.get('period_type') == 'cumulative'
                       else '累计口径沿用生成时契约，原行未保存独立期间类型。')
        return result | {'value': value, 'reason': '', 'source': source, 'label': row_label, 'period_note': period_note}

    def ratio(cells, period):
        result = {'value': None, 'reason': '未记录可确切映射的同期间程序计算'}
        profit, cash = cells
        if profit['value'] is not None and number(profit['value']) <= 0:
            return result | {'reason': '归母净利润为零，比率不适用' if number(profit['value']) == 0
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
            expected_inputs = [number(indexed[c['ref']][0].get(v.get('value_field', 'values'), {}).get(period))
                               for v, c in zip(operands, (cash, profit))]
            if any(expected is None or number(v['value']) != expected
                   for v, expected in zip(operands, expected_inputs)):
                continue
            if period_conflict(row, row.get('source', {}), calculation, *operands):
                continue
            normalized = calculation.get('normalized_inputs')
            if normalized is not None and (len(normalized) != 2 or
                    any(v['unit'] != '亿元' or number(v['value']) != expected
                        for v, expected in zip(normalized, expected_inputs))):
                continue
            if normalized is not None and period_conflict(*normalized):
                continue
            value = row['values'].get('result')
            try:
                expected = (expected_inputs[0] / expected_inputs[1]).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
            except DecimalException:
                continue
            if number(value) == expected:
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


def pending_reviews(conn, limit: int = PAGE_SIZE) -> tuple[list, bool]:
    """The latest retry supersedes earlier requests for exactly the same parent, location and question."""
    rows = conn.execute("""
        WITH requests AS (
            SELECT u.id, u.status, p.id AS parent_id, p.code, p.name, json_extract(u.request, '$.feedback.text') AS question,
                   json_extract(u.request, '$.feedback.location') AS location, f.id AS result_id, f.passed,
                   ROW_NUMBER() OVER (PARTITION BY p.id, json_extract(u.request, '$.feedback.location'),
                                      json_extract(u.request, '$.feedback.text') ORDER BY u.id DESC) AS attempt
            FROM runs u JOIN reports p ON p.id = u.parent_report_id JOIN runs original ON original.id = p.run_id
            LEFT JOIN reports f ON f.run_id = u.id AND f.company_key = p.company_key
            WHERE u.kind = 'research' AND u.company_key = p.company_key AND u.replay_of IS NULL
              AND json_type(u.request, '$.feedback') = 'object' AND length(trim(question)) > 0 AND length(trim(location)) > 0
              AND ((original.status = 'done' AND p.passed = 1) OR (original.status = 'failed' AND p.passed = 0)))
        SELECT * FROM requests WHERE attempt = 1 AND NOT (status = 'done' AND COALESCE(passed, 0) = 1)
        ORDER BY id DESC LIMIT ?
    """, (limit + 1,)).fetchall()
    labels = {'queued': '核查排队中', 'running': '核查进行中', 'failed': '核查未完成'}
    anchors = {'risks': '#risks', 'answer': '#answer', 'business': '#business',
               'financial': '#financial', 'checkpoints': '#checkpoints', 'prior_status': '#prior-status'}
    return [dict(r) | {'label': ('核查未通过' if r['status'] == 'failed' and r['passed'] == 0
                               else labels.get(r['status'], '核查结果未就绪')),
                      'anchor': anchors.get(r['location'].split('[')[0], '')}
            for r in rows[:limit]], len(rows) > limit


def evidence_context(body: report_body.Report, coverage: str | None) -> dict:
    """Keep report dates separate. A partial source set is never an evidence cutoff."""
    documents = [body.get('document')] + [s['document'] for s in body['sources'].values()]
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


SEARCH_SECTIONS = {'risks': '风险与反证', 'checkpoints': '下期检查点', 'answer': '问题回答', 'business': '业务',
                   'financial': '财务', 'stance': '研究立场', 'prior_status': '旧议程状态'}
SEARCH_MAX_TERMS = 5
SEARCH_MAX_LENGTH = 100
SEARCH_REPORT_BATCH_SIZE = 8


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
    fields = tuple(SEARCH_SECTIONS)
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
            for name in fields:
                value = body.get(name)
                if not value or section not in (None, name):
                    continue
                entries = [(name, value['text'])] if name == 'stance' else [(f"{name}[{i}]", item['text']) for i, item in enumerate(value)]
                for location, text in entries:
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
    previous = _report_fields(conn, [report_id], ('risks', 'checkpoints')).get(report_id)
    resolved = []
    for entry in entries:
        name, index = entry['ref'][:-1].split('[')
        items = previous[name] if previous else []
        found = items[int(index)] if int(index) < len(items) else None
        resolved.append(entry | {'previous': found['text'] if found else None,
                                 'previous_label': f"{'旧风险' if name == 'risks' else '旧检查点'}第 {int(index) + 1} 条",
                                 'previous_url': item_link(report_id, entry['ref'])})
    return resolved


def recent_report(conn, code: str):
    rows = latest_reports(conn, code_prefix=code, passed=True,
                          since=datetime.now(db.SHANGHAI).date().isoformat(), limit=1)
    return report(conn, rows[0]["id"]) if rows else None


CARD_BODY_FIELDS = (
    'summary', 'risks', 'checkpoints', 'table', 'market_date', 'valuation_calc',
    'open_questions', 'stance', 'stance_calc', 'prior', 'prior_status',
)


def _report_fields(conn, ids, fields: tuple[str, ...]) -> dict[int, report_body.Report]:
    """Project only named paths from a batch of report bodies, keeping their schema order."""
    projection = research_queries.report_fields_sql(fields, column='body')
    marks = ','.join('?' for _ in ids)
    rows = conn.execute(f"SELECT id, {projection} AS fields FROM reports WHERE id IN ({marks})", ids)
    return {r['id']: report_body.load_report_body(r['fields'], fields=fields) for r in rows}


def report_cards(conn, reports: list) -> list[dict]:
    """Compact home-page cards."""
    if not reports:
        return []
    bodies = _report_fields(conn, [report['id'] for report in reports], CARD_BODY_FIELDS)
    checks = research_queries.ScanHistory(conn, fields=('check_failures', 'checks_succeeded')).checks
    return [card(r, bodies[r['id']])
            | {'from_batch': r['from_batch'],
               'check_failure': checks.get((stock_codes.normalize_key(r['code']), r['id']))}
            for r in reports]


def comparison(conn, report) -> dict:
    body = report_body.load_report_body(report['body'])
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
                       ' r.coverage, r.body, u.request, u.status'
                       ' FROM reports r JOIN runs u ON u.id = r.run_id'
                       ' WHERE r.id = ?', (parent,)).fetchone()
    if old is None or old['code'] != report['code']:
        return {'parent_report_id': parent, 'baseline_status': 'missing' if old is None else 'not_same_code',
                'reason': '关联原报告不存在或不属于同一家公司，无法对照。'}
    before = report_body.load_report_body(old['body'])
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
CARD_KEYS = ('T.revenue_yoy', 'T.core_profit_yoy', 'M.pe_ttm', 'M.dv_ttm')


def without_verdict(summary: str, verdict: str | None) -> str:
    """Summaries often open with the verdict that the page already shows on its scale or badge."""
    summary = summary.strip()
    if verdict and summary[len(verdict):len(verdict) + 1] in ('：', ':', '，') and summary.startswith(verdict):
        return summary[len(verdict) + 1:].lstrip()
    return summary


def card(report, body: report_body.Report, last_passed=None, *, checks: list[dict] | None = None) -> dict:
    """Project the saved investment card. A failed review hides conclusions and figures and dates any prior pass separately."""
    report = dict(report)  # sqlite3.Row has no .get
    passed = bool(report['passed'])
    verdict = report['verdict'] if passed and report['verdict'] in report_body.VERDICTS else None
    summary = without_verdict(body.get('summary') or '', verdict) if passed else ''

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
    bucket = verdict or '复核未通过'
    created_at = report.get('created_at') or ''
    coverage = report.get('coverage') or (latest or report.get('period'))
    calc = body['valuation_calc'] if passed else None
    period_label = (f"{latest[2:4]}年{charts.CUMULATIVE.get(latest[5:], latest[5:])}"
                    if latest and len(latest) >= 7 and latest[:4].isdigit() else (latest or None))
    return {'id': report['id'], 'code': report['code'], 'name': report['name'], 'passed': passed,
            'verdict': verdict, 'bucket': bucket, 'summary': summary,
            'consensus': calc.get('consensus') if calc else None,
            'risks': texts('risks'), 'checkpoints': texts('checkpoints'), 'dims': dims,
            'checks': check_views,
            'open_questions': body['open_questions'] if passed else [],
            'boundary': stances.on_boundary(calc) if passed else None,
            'flip_distance': stances.flip_distance(calc) if passed else None,
            'stance': stance_decision(body['stance'], body['stance_calc'], calc) if passed else None,
            'stance_market_date': day if passed else None,
            'figures': [metrics[k] for k in CARD_KEYS if k in metrics],
            'period': period_label, 'created_at': created_at, 'coverage': coverage,
            'market_date': day, 'last_passed': dict(last_passed) if last_passed else None,
            # A continuation restates the prior report's risks and checkpoints with sources:
            # item by item in prior_status, or at the end of the answer in reports before that field.
            'prior': body['prior'] if passed else None,
            'prior_status': passed and bool(body['prior_status'])}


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
    elif comparison and comparison.get('old_ready') and comparison.get('new_ready'):
        baseline = comparison['parent_report_id']
    else:
        return None
    old = conn.execute(f"""SELECT r.id,r.verdict,r.coverage,r.period,{research_queries.report_fields_sql(('stance', 'stance_calc', 'valuation_calc'))} AS fields
        FROM reports r JOIN runs u ON u.id=r.run_id WHERE r.id=? AND r.company_key=? AND {research_queries.BLIND_FORMAL_REPORT}""",
        (baseline, stock_codes.normalize_key(head['code']))).fetchone()
    if not old:
        return None
    body = report_body.load_report_body(old['fields'], fields=('stance', 'stance_calc', 'valuation_calc'))
    previous = stance_decision(body['stance'], body['stance_calc'], body['valuation_calc']) or {}
    current = card['stance'] or {}
    changes = []
    for label, before, after in [('覆盖期', old['coverage'] or old['period'], card['coverage'] or head['period']),
                                 ('判断', old['verdict'], card['verdict']),
                                 ('立场', previous.get('action'), current.get('action')),
                                 ('门槛', previous.get('hurdle'), current.get('hurdle'))]:
        if before == after:
            continue
        if label == '门槛':
            before, after = (f'{v:.2f} 元' if v is not None else '未记录' for v in (before, after))
        changes.append(f"{label} {before or '未记录'} → {after or '未记录'}")
    return dict(id=baseline, independent=independent, changes=changes)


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
        SELECT id, code, name, status, step FROM runs u WHERE kind IN ('research', 'price') AND
          (status IN ('queued', 'running') OR (status = 'failed' AND replay_of IS NULL AND created_at >= ? AND batch_id IS NULL
           AND NOT EXISTS (SELECT 1 FROM reports r WHERE r.run_id = u.id)
           AND NOT EXISTS (SELECT 1 FROM runs newer WHERE newer.request_id = 'web-retry:' || u.id
               OR (newer.id > u.id AND newer.kind = u.kind AND newer.company_key = u.company_key
                   AND json_remove(newer.request,'$.company_query') IS json_remove(u.request,'$.company_query')))))
        ORDER BY status = 'failed', id DESC LIMIT 30
    """, (since,)).fetchall()


def latest_price(conn, code: str) -> dict | None:
    key = _company_key(code)
    if key is None:
        return None
    row = conn.execute("SELECT body FROM prices WHERE company_key = ? ORDER BY id DESC LIMIT 1", (key,)).fetchone()
    if row is None:
        return None
    body = json.loads(row["body"])  # a price reference from `prices`, not a research report body
    # Levels are only shown while valid; afterwards the reference is history, not an action line.
    body["expired"] = datetime.now(db.SHANGHAI).date().isoformat() > body["expires"]
    body["ladder"] = charts.price_ladder(body["levels"])
    return body


def run(conn, run_id: int):
    return conn.execute("SELECT id, kind, code, name, status, step, error, started_at, finished_at, request, "
                        "request_id, replay_of, batch_id FROM runs WHERE id = ?", (run_id,)).fetchone()


def report_for_run(conn, run_id: int):
    return conn.execute("SELECT id FROM reports WHERE run_id = ?", (run_id,)).fetchone()


def queue_ahead(conn, run_id: int):
    return conn.execute("""
        SELECT COUNT(*) FROM runs me JOIN runs u ON (
            (me.kind = 'price' AND u.kind = 'price') OR
            (me.kind IN ('research', 'diagnostic') AND u.kind IN ('research', 'diagnostic'))
        )
        WHERE me.id = ? AND u.id != me.id AND u.request_id IS NOT NULL AND (
            u.status = 'running' OR
            (u.status = 'queued' AND (u.kind = 'diagnostic', u.id) < (me.kind = 'diagnostic', me.id))
        )
    """, (run_id,)).fetchone()


def queue_blockers(conn, kind: str) -> dict[str, int]:
    if kind == "price":
        return dict(conn.execute("""
            SELECT COUNT(*) FILTER (WHERE status = 'running') AS running,
                   COUNT(*) FILTER (WHERE status = 'queued') AS queued
            FROM capital_decision_tasks WHERE status IN ('queued', 'running')
        """).fetchone())
    if kind not in ("research", "diagnostic"):
        return {}
    diagnostic = kind == "diagnostic"
    queue = "'queued'" if diagnostic else "NULL"
    research = """, (SELECT COUNT(*) FROM runs WHERE kind='research' AND request_id IS NOT NULL
                     AND status IN ('queued','running')) AS research""" if diagnostic else ""
    return dict(conn.execute(f"""
        SELECT (SELECT COUNT(*) FROM scans WHERE status IN ('running', {queue})) AS scan,
               (SELECT COUNT(*) FROM batches WHERE status IN ('screening', {queue})) AS batch {research}
    """).fetchone())


def report(conn, report_id: int):
    return conn.execute("SELECT id, run_id, code, name, period, passed, verdict, created_at,"
                        " coverage, body FROM reports WHERE id = ?", (report_id,)).fetchone()


def report_run(conn, run_id: int):
    return conn.execute("SELECT kind, intent, status, request, request_id, identity, replay_of, material, batch_id "
                        "FROM runs WHERE id = ?", (run_id,)).fetchone()


_HISTORY_FIELDS = ('question', 'prior', 'parent_report_id')


def _history_columns(fields):
    return f"""NULLIF(json_extract(u.request, '$.question'), '') AS question,
               json_extract(u.request, '$.feedback.text') AS feedback_text,
               {research_queries.report_fields_sql(fields)} AS fields"""


def _history(rows, fields):
    result = []
    for row in rows:
        item = dict(row)
        raw = item.pop('fields')
        body = report_body.load_report_body(raw, fields=fields) if raw else None
        item['question'] = item['question'] or (body.get('question') if body else None)
        item['prior_report_id'] = body['prior']['report_id'] if body and body['prior'] else None
        if body and 'series' in fields:
            item['operating_series'] = body['stored'].get('series')
            if item['parent_report_id'] is None:
                item['parent_report_id'] = body['parent_report_id']
        result.append(item)
    return result


def followups(conn, code: str, report_id: int):
    key = _company_key(code)
    if key is None:
        return []
    return _history(conn.execute(f"""
        SELECT u.id, u.status, u.intent, {_history_columns(_HISTORY_FIELDS)}
        FROM runs u LEFT JOIN reports r ON r.run_id = u.id
        WHERE u.kind = 'research' AND u.company_key = ?1 AND (u.parent_report_id = ?2 OR
              (r.company_key = ?1 AND (json_extract(r.body, '$.parent_report_id') = ?2 OR json_extract(r.body, '$.prior.report_id') = ?2)))
        ORDER BY u.id DESC
    """, (key, report_id)), _HISTORY_FIELDS)


def api_run(conn, run_id: int):
    row = conn.execute(
        "SELECT u.id, u.kind, u.code, u.name, u.status, u.step, u.error, u.created_at, u.finished_at,"
        " r.id AS report_id, r.body -> '$.gaps' AS gaps, json_extract(u.material, '$.data.extra.gaps') AS fallback"
        " FROM runs u LEFT JOIN reports r ON r.run_id = u.id WHERE u.id = ?", (run_id,)).fetchone()
    if row is None:
        return None
    result = dict(row)
    fallback = result.pop('fallback')
    result['gaps'] = (report_body.load_report_body(result['gaps'], fields=('gaps',))['gaps']
                      if result['gaps'] else json.loads(fallback or "[]"))
    return result


def stock_reports(conn, code: str):
    key = _company_key(code)
    if key is None:
        return []
    # History needs metadata and saved series, not every report's full evidence body.
    fields = _HISTORY_FIELDS + ('series',)
    return _history(conn.execute(f"""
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


def run_usage(conn, run_id: int) -> dict:
    """Model requests one research run made, including failed and retried ones."""
    return dict(conn.execute(f"SELECT {_USAGE_SUMS} FROM calls WHERE run_id=?", (run_id,)).fetchone())


def model_usage(conn, months: int = 6) -> dict:
    """Monthly model requests by purpose, newest month first, in Shanghai calendar months."""
    rows = conn.execute(f"""
        WITH research AS (
            SELECT substr(c.created_at, 1, 7) AS month,
                   CASE WHEN r.intent IN ('batch_screen', 'discovery_screen') THEN 'screen'
                        WHEN r.intent = 'diagnostic' THEN 'diagnostic' ELSE 'research' END AS purpose,
                   c.run_id, c.seconds, c.usage
            FROM calls c JOIN runs r ON r.id = c.run_id),
        capital AS (
            SELECT substr(t.created_at, 1, 7) AS month, 'capital' AS purpose, t.id AS run_id,
                   call.value ->> '$.seconds' AS seconds, call.value -> '$.usage' AS usage
            FROM capital_decision_tasks t, json_each(t.calls) AS call),
        recent AS (SELECT DISTINCT month FROM (SELECT month FROM research UNION SELECT month FROM capital)
                   ORDER BY month DESC LIMIT ?)
        SELECT month, purpose, count(DISTINCT run_id) AS runs, {_USAGE_SUMS}
        FROM (SELECT * FROM research UNION ALL SELECT * FROM capital)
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
