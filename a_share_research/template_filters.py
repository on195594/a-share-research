"""Display formats for owner-facing HTML."""
import re
from decimal import Decimal
from markupsafe import Markup, escape
from pydantic import TypeAdapter

from a_share_research import reading
from a_share_research.policy import models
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
    research = policy.get('research') or {}
    names = {c['code']: c['card'].get('name') or c['code']
             for c in (research.get('candidates') or []) + (research.get('holdings') or []) if c.get('card')}
    return names | {h['code']: h.get('name') or h['code'] for h in policy.get('holdings') or []}


def monitor_lines(policy: dict, own_code: str | None = None) -> list[tuple[str, str]]:
    """Escalations, then data gaps; the same line for several holdings collapses into one."""
    items = [_ESCALATION.validate_python(item) for item in policy.get('escalations', [])]
    gaps = [models.DataGap.model_validate(item) for item in policy.get('data_gaps', [])]
    return models.group_monitor_lines([*items, *gaps], _names(policy), own_code)


def monitor_prompts(policy: dict) -> list[tuple[str, str]]:
    """Render research review prompts with Chinese holding names and without repeating a leading code."""
    names = _names(policy)
    out = []
    for prompt in policy.get('review_prompts') or []:
        code = prompt.get('code')
        detail = prompt['detail']
        who = names.get(code, code) if code else ''
        if code and detail.startswith(code):
            rest = detail[len(code):]
            if not rest or rest[0] in (' ', '：', ':', '·'):
                detail = rest.lstrip(' ：:·')
        out.append((who, detail))
    return out


def monitor_page(policy: dict) -> dict:
    """One saved evaluation arranged for reading: alerts by urgency, switch comparisons, distance to stop lines."""
    from a_share_research.overview import account_figures

    snapshot = models.MonitorSnapshot.model_validate(policy)
    attention = models.monitor_attention(snapshot)
    policy = snapshot.model_dump()
    names = _names(policy)
    switches = []
    for prompt in policy.get('review_prompts') or []:
        comparisons = prompt['evidence'].get('comparisons') if prompt['kind'] == 'opportunity_cost' else None
        if not comparisons:
            continue
        first = comparisons[0]
        switches.append({
            'name': names.get(prompt['code'], prompt['code']), 'code': prompt['code'],
            'report_id': first['candidate']['report_id'], 'return_pct': first['candidate_neutral_return'] * 100,
            'rows': [(names.get(c['holding']['code'], c['holding']['code']), c['holding_neutral_return'] * 100,
                      c['net_advantage'] * 100) for c in sorted(comparisons, key=lambda c: -c['net_advantage'])],
            'detail': prompt['detail']})
    prompts = [line for line, prompt in zip(monitor_prompts(policy), policy.get('review_prompts') or [])
               if not (prompt['kind'] == 'opportunity_cost' and prompt['evidence'].get('comparisons'))]
    holdings = []
    for h in policy.get('holdings') or []:
        price, stop = (h.get('quote') or {}).get('price'), h.get('stop_loss_15')
        holdings.append({'code': h['code'], 'name': h.get('name') or h['code'], 'price': price,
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


FILTERS = dict(highlight_terms=highlight_terms, monitor_page=monitor_page, receipt_status=models.receipt_status,
               receipt_changes=receipt_changes,
               shanghai_minute=shanghai_minute, decimal_format=decimal_format,
               monitor_lines=monitor_lines, without_verdict=reading.without_verdict)
