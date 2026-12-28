"""Display formats for owner-facing HTML."""
from collections import Counter
from datetime import date
import re
from decimal import Decimal
from typing import Any

from markdown_it import MarkdownIt
from markupsafe import Markup, escape
from pydantic import TypeAdapter

from a_share_research import reading
from a_share_research.policy import models
from a_share_research.policy.domain import BENCHMARK
from a_share_research.research_queries import aware_shanghai as instant


_ESCALATION = TypeAdapter(models.Escalation)


def receipt_changes(receipt: dict) -> dict:
    """What a receipt moved: cash before and after, and every position whose share count changed."""
    before, after = receipt['before'], receipt['after']
    held = before['positions'], after['positions']
    positions = [{'code': code, 'before': held[0].get(code, 0), 'after': held[1].get(code, 0)}
                 for code in sorted(held[0].keys() | held[1].keys()) if held[0].get(code, 0) != held[1].get(code, 0)]
    cash = None
    if before.get('cash') is not None and after.get('cash') is not None:
        cash = {'before': Decimal(str(before['cash'])), 'after': Decimal(str(after['cash']))}
        if cash['before'] == cash['after']:
            cash = None
    return {'cash': cash, 'positions': positions}


def shanghai_minute(value: str) -> str:
    # Legacy thesis records may carry only a date.
    return value if len(value) == 10 else instant(value).strftime('%Y-%m-%d %H:%M')


def decimal_format(value: str | float, spec: str) -> str:
    return format(Decimal(str(value)), spec)


def _names(policy: dict) -> dict[str, str]:
    holdings = ((h['code'], h.get('name')) for h in policy.get('holdings') or [])
    return models.monitor_names(policy.get('research') or {}, holdings)


def monitor_lines(policy: dict, own_code: str | None = None) -> list[tuple[str, str]]:
    """Escalations, then data gaps; the same line for several holdings collapses into one."""
    items = [_ESCALATION.validate_python(item) for item in policy.get('escalations', [])]
    gaps = [models.DataGap.model_validate(item) for item in policy.get('data_gaps', [])]
    return models.group_monitor_lines([*items, *models.drop_echoed_gaps(items, gaps)], _names(policy), own_code)


# Account gaps name a cycle by its ledger id for agents; the owner knows it as a company.
_CYCLE_GAP = re.compile(r'(\d{6}) 周期 \S+ (.+)')


def _advice(row: dict[str, Any]) -> dict[str, Any]:
    """One decision as the trades it asked for, largest effect first, and what the owner did with each."""
    simulation: dict[str, Any] = row['simulation'] or {}
    parts: dict[str, Any] = row['parts'] or dict(by_code={}, closes={}, distributions=Decimal(0))
    simulated = {leg['index']: leg for leg in simulation.get('legs', ())}
    fills = {(fill['code'], fill['side']): fill for fill in row['fills']}
    stopped = {trade['code'] for trade in simulation.get('trades', ()) if trade['source'] == 'stop'}
    traded = Counter(leg['code'] for leg in row['legs'])
    amounts = dict(parts['by_code'])
    lines: list[dict[str, Any]] = []
    for leg in row['legs']:
        code, side, trade = leg['code'], leg['side'], simulated.get(leg['index'], {})
        # Several trades of one security share an effect that cannot be told apart; it stays in the rest.
        amount = amounts.pop(code, Decimal(0)) if trade.get('status') == 'filled' and traded[code] == 1 else None
        # The effect includes distributions, so an ex-date does not read as a fall. A stop ends the comparison early.
        moved = None if amount is None or code in stopped or code == BENCHMARK else (
            amount / (Decimal(trade['price']) * trade['shares']) * (100 if side == 'buy' else -100))
        lines.append(dict(code=code, side=side, leg=leg, status=trade.get('status'), price=trade.get('price'),
                          close=parts['closes'].get(code), amount=amount, moved=moved, fill=fills.get((code, side))))
    # Holding still also puts idle cash in the benchmark fund, so that trade explains little and goes last.
    lines.sort(key=lambda line: (line['code'] == BENCHMARK, -abs(line['amount'] or 0)))
    rest = sum(amounts.values(), Decimal(0)) + parts['distributions']
    started, gain, days = simulation.get('first_fill'), None, None
    if started:
        mark = simulation['mark']
        gain = Decimal(mark['difference'])
        days = (date.fromisoformat(mark['date']) - date.fromisoformat(started)).days
    return row | dict(lines=lines, gist=[line for line in lines if line['leg']['executed_shares']] or lines,
                      rest=rest if abs(rest) >= 1 else None, gain=gain, days=days)


def advice_review(scores: dict) -> dict:
    """One entry per frozen book, newest first: the change that counts, with the owner's versions and later changes."""
    rows = [_advice(row) for row in scores['rows']]
    ids = {row['id'] for row in rows}
    # A correction of a decision to hold has no advice row to sit under and stands on its own.
    replaced = {row['correction']['corrects_id']: row for row in rows
                if row['correction'] and row['correction']['corrects_id'] in ids}
    nested = {row['id'] for row in replaced.values()}

    def versions(row: dict) -> list[dict]:
        found, newer = [], replaced.get(row['id'])
        while newer:
            found.append(newer)
            newer = replaced.get(newer['id'])
        return found

    groups: dict[int, list[dict]] = {}
    for row in rows:
        if row['id'] not in nested:
            groups.setdefault(row['group'], []).append(row)
    entries: list[dict[str, Any]] = [first | dict(versions=versions(first), later=[item for row in later for item in (row, *versions(row))])
               for *later, first in groups.values()]
    counted = [entry for entry in entries if entry['origin'] == 'ai' and entry['counted'] and entry['gain'] is not None]
    gains: list[Decimal] = [entry['gain'] for entry in counted]
    return dict(entries=entries, total=len(gains), better=sum(gain > 0 for gain in gains),
                worse=sum(gain < 0 for gain in gains), best=max(gains, default=None), worst=min(gains, default=None),
                days=max((entry['days'] for entry in counted), default=0))


def pending(view: dict) -> dict:
    """What awaits the owner, one group per company, urgent groups first, apart from what the ruling answered.

    Urgent items and conflicts with the ruling always show; of the rest only the first does, the others fold.
    """
    holdings = view.get('holdings') or []
    names = {c['code']: c['name'] or c['code'] for c in holdings}
    paths = {name: f'/stock/{code}' for code, name in names.items()}
    alerts = view.get('attention') or {}
    groups: dict[str, list[dict]] = {}
    answered = []

    def add(who, text, *, urgent=False, notes=(), url=None, done=False):
        if done:
            answered.append(dict(who=who, text=text, notes=notes))
        else:
            groups.setdefault(who, []).append(dict(text=text, urgent=urgent, notes=notes, url=url))

    for urgent in (True, False):
        for row in alerts.get('urgent' if urgent else 'review', ()):
            add(row['who'] or '组合', row['text'], urgent=urgent, notes=row.get('decision_notes', ()),
                done=row.get('answered', False))
    # Items the ruling answered that no current alert repeats, as when the monitor is missing or out of date.
    recommendation = view.get('recommendation')
    if recommendation and recommendation['applicability']['status'] == 'current':
        for item in view.get('remaining_review_items', ()):
            stop = item['reason_code'] in ('price_stop_1', 'price_stop_2')
            add(names.get(item['code'], item['code'] or '组合'), item['text'], notes=[item], urgent=stop,
                done=not stop and bool(item['response']) and not item['conflict'])
    for gap in view['gaps']:
        if cycle := _CYCLE_GAP.fullmatch(gap):
            add(names.get(cycle[1], cycle[1]), cycle[2])
        else:
            add('账户', gap)
    for company in holdings:
        who = names[company['code']]
        for gap in company['gaps']:
            add(who, gap)
        for event in company['announcements']:
            if event['unresolved']:
                add(who, event['title'], url=event['source_url'] or f"{paths[who]}#evidence-{company['code']}",
                    notes=[dict(after_decision=True)] if event.get('after_decision') else ())
    result: list[dict] = []
    for who, items in groups.items():
        shown, folded = [], []
        for item in items:
            pinned = item['urgent'] or any(note.get('conflict') for note in item['notes'])
            (shown if pinned else folded).append(item)
        if not shown:
            shown, folded = folded[:1], folded[1:]
        result.append(dict(who=who, path=paths.get(who), count=len(items), shown=shown, folded=folded))
    result.sort(key=lambda group: not any(item['urgent'] for item in group['shown']))
    return dict(groups=result, answered=answered)


def _prompt_line(prompt, names):
    code, detail = prompt.get('code'), prompt['detail']
    # The line is already headed by the company name; do not open the sentence with it again.
    if code and (name := names.get(code)) and detail.startswith(f'{name} {code}'):
        detail = detail[len(name) + 1:]
    if code and detail.startswith(code):
        rest = detail[len(code):]
        if not rest or rest[0] in (' ', '：', ':', '·'):
            detail = rest.lstrip(' ：:·')
    return (names.get(code, code) if code else ''), detail


def monitor_page(snapshot: models.MonitorSnapshot) -> dict:
    """One saved evaluation arranged for reading: alerts by urgency, switch comparisons, distance to stop lines."""
    from a_share_research.holdings_context import account_figures

    attention = models.monitor_attention(snapshot)
    policy = snapshot.model_dump()
    names = _names(policy)
    switches, prompts = [], []
    for prompt in policy['review_prompts']:
        comparisons = prompt['evidence'].get('comparisons') if prompt['kind'] == 'opportunity_cost' else None
        if not comparisons:
            prompts.append(_prompt_line(prompt, names))
            continue
        first = comparisons[0]
        switches.append({
            'name': names.get(prompt['code'], prompt['code']), 'code': prompt['code'],
            'report_id': first['candidate']['report_id'], 'return_pct': first['candidate_neutral_return'] * 100,
            'rows': [(names.get(c['holding']['code'], c['holding']['code']), c['holding_neutral_return'] * 100,
                      c['net_advantage'] * 100) for c in sorted(comparisons, key=lambda c: -c['net_advantage'])],
            'detail': prompt['detail']})
    holdings = []
    for h in policy.get('holdings') or []:
        price, stop = (h.get('quote') or {}).get('price'), h.get('stop_loss_15')
        holdings.append({'code': h['code'], 'name': names.get(h['code'], h['code']), 'price': price,
                         'stop_1': stop, 'stop_2': h.get('stop_loss_20'),
                         'distance_pct': (price / stop - 1) * 100 if price and stop else None,
                         'stop_risk_pct': h.get('stop_risk_pct'), 'weight_pct': h.get('portfolio_weight_pct')})
    # Closest to (or furthest through) the first stop line first; unpriced rows last.
    holdings.sort(key=lambda h: (h['distance_pct'] is None, h['distance_pct'] or 0))
    prior_close = any((h.get('quote') or {}).get('status') == 'prior_close' for h in policy.get('holdings') or [])
    return attention | {'status': models.monitor_status(snapshot), 'figures': account_figures(policy['account']), 'switches': switches, 'prompts': prompts,
                        'holdings': holdings, 'prior_close': prior_close}


def highlight_terms(text: str, query: str) -> Markup:
    """Wrap whitespace-separated query terms in <mark>, escaping every piece of the raw text."""
    text = text or ""
    terms = sorted(set((query or "").split()), key=len, reverse=True)
    if not terms:
        return escape(text)
    # Match the raw text, not its escaped form, so a term never lands inside an entity like &amp;.
    parts = re.split(f"({'|'.join(map(re.escape, terms))})", text, flags=re.IGNORECASE)
    return Markup("").join(Markup('<mark class="hit-mark">{}</mark>').format(part) if index % 2 else escape(part)
                           for index, part in enumerate(parts))


def plain_text(text: str) -> str:
    """Model prose for a one-line preview: no emphasis or list marks, no gap left by a removed citation."""
    text = re.sub(r'\*\*|^\s*(?:[-*]|#+)\s+', '', text or '', flags=re.MULTILINE)
    return re.sub(r'\s+(?=[。，；：、）])|(?<=[。，；：、）])\s+', '', text).strip()


def excerpt(text: str, query: str) -> str:
    """The text around each matched term, so one hit stays a few lines; the link opens the full paragraph."""
    text = plain_text(text)
    found = (re.search(re.escape(term), text, re.IGNORECASE) for term in (query or '').split())
    spans = []
    for start, end in sorted((max(0, m.start() - 36), min(len(text), m.end() + 64)) for m in found if m):
        if spans and start <= spans[-1][1]:
            spans[-1][1] = max(end, spans[-1][1])
        else:
            spans.append([start, end])
    spans = spans or [[0, min(len(text), 100)]]
    pieces = '…'.join(text[start:end].lstrip('。，；：、）') for start, end in spans)
    return f"{'…' if spans[0][0] else ''}{pieces}{'…' if spans[-1][1] < len(text) else ''}"


def _table_cell(renderer, tokens, index, options, env):
    # Markdown-it emits inline alignment styles, which the site's CSP blocks.
    attrs = tokens[index].attrs
    if style := attrs.pop('style', None):
        attrs['data-align'] = style.removeprefix('text-align:')
    return renderer.renderToken(tokens, index, options, env)


# Model prose is untrusted: no raw HTML, navigations, remote images or automatic links.
_MARKDOWN = MarkdownIt('commonmark', {'html': False}).disable(['link', 'image', 'autolink']).enable('table')
_MARKDOWN.add_render_rule('th_open', _table_cell)
_MARKDOWN.add_render_rule('td_open', _table_cell)


def analysis_markdown(body: str) -> Markup:
    return Markup(_MARKDOWN.render(body))


FILTERS = dict(item_link=reading.item_link, analysis_markdown=analysis_markdown, highlight_terms=highlight_terms, plain_text=plain_text, excerpt=excerpt, monitor_page=monitor_page, receipt_status=models.receipt_status,
               receipt_changes=receipt_changes,
               shanghai_minute=shanghai_minute, decimal_format=decimal_format,
               monitor_lines=monitor_lines, pending=pending, advice_review=advice_review)
