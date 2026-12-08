"""Display formats for owner-facing HTML."""
import re
from decimal import Decimal
from markupsafe import Markup, escape

from a_share_research import reading
from a_share_research.scans import instant


RECEIPT_STATUS = {'posted': '已入账', 'conflict': '对账冲突', 'missing_material': '缺少材料',
                  'service_failure': '入账服务失败'}
_ACTION_STATUS = {'no_action': '暂无动作', 'review_candidate': '待复核', 'trade_candidate': '有待确认的交易候选'}
_DATA_STATUS = {'complete': '资料完整', 'partial': '资料不完整', 'stale': '资料过期', 'unavailable': '资料不可用',
                'conflicted': '资料有冲突'}
_REVIEW_STATUS = {'cleared': '复核已通过', 'review_required': '需要复核', 'blocked': '复核受阻'}


def receipt_status(status: str) -> str:
    return RECEIPT_STATUS.get(status, status)


def monitor_status(policy: dict) -> str:
    """One line for a saved evaluation's three states; the review state is dropped when it repeats the action."""
    parts = [_ACTION_STATUS.get(policy['action_status'], policy['action_status']),
             _DATA_STATUS.get(policy['data_status'], policy['data_status'])]
    if not (policy['review_status'] == 'review_required' and policy['action_status'] == 'review_candidate'):
        parts.append(_REVIEW_STATUS.get(policy['review_status'], policy['review_status']))
    return ' · '.join(parts)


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


_GAP_FIELDS = {
    'shares': '持仓股数', 'framework': '持仓分析框架',
    'stop_loss_15': '第一档止损参考价', 'stop_loss_20': '第二档止损参考价',
    'quote': '个股行情', 'previous_close': '前收盘价', 'industry_change_pct': '行业涨跌幅',
    'stop_risk': '止损参考风险', 'p3_liquidity_gate': 'P3 流动性复核',
    'tier': '分档退出条件', 'alert.review_due': '预警复核日期', 'l3': 'L3 持仓论点条件',
    'industry_context': '行业对照资料', 'portfolio_value': '组合总资产',
    'account_scope': '账户范围', 'active_holding': '当前持仓周期',
    'account_valuation': '账户估值', 'database': '状态数据库',
}

_GAP_ACTIONS = {
    'supply a same-day industry comparison': '补充同一交易日的行业涨跌幅',
    'resolve quote source conflict': '核对行情来源之间的差异',
    'refresh the current quote': '更新当前行情',
    'retrieve a fresh timestamped quote': '补充带时间戳的最新行情',
    'retrieve a valid previous close': '补充有效的前收盘价',
    'restore valid risk inputs': '核对计算止损参考风险所需的数据',
    'reconcile structured Tier status and entry-time path configuration': '核对各档状态和建仓时设置的退出路径',
    'verify quarterly/interim L3 evidence and three-star timing for path A': '核对路径 A 的季报或中报 L3 证据及三星时点',
    'restore the entry-time path B target': '补充建仓时设置的路径 B 目标',
    'restore reference_cost for the configured Tier target': '补充分档目标使用的参考成本',
    'repair the alert review date': '核对并更正预警复核日期',
    'active thesis version missing': '补充当前生效的持仓论点',
    'active L3 contract incomplete': '补全当前论点的 L3 条件',
    'provide --portfolio-value': '补充组合总资产',
    'confirm and provide --account-scope': '确认并补充账户范围',
    'reconcile the active lifecycle': '核对当前持仓周期',
    'restore finite account valuation inputs': '核对账户估值所需的数据',
    'restore the required state database': '恢复监控所需的状态数据库',
}


_P3_REASONS = {
    'price_stop2_liquidity_defer': '系统性流动性休克延迟复核',
    'quote_or_stop_line_missing': '缺少行情或第二档止损价',
    'review_quote_tradability_missing': '缺少复核行情可交易性信息',
    'review_quote_untradeable': '复核时不可交易',
    'market_snapshot_incomplete': '市场流动性快照不完整',
    'quote_tradability_missing': '缺少个股可交易性信息',
    'quote_untradeable': '个股当前不可交易',
}

_CACHE_ERRORS = {
    'CACHE_STALE': '缓存已过期',
    'CACHE_MISSING': '缓存缺失',
    'unknown': '原因未知',
}

_ALERT_REASONS = {
    'price_stop2_liquidity_defer': '第二档止损流动性延迟复核',
}


def monitor_gap(gap: dict) -> str:
    field = gap['field']
    label = _GAP_FIELDS.get(field, field)
    action = gap['minimum_action']
    if action == f'reconcile holding {field}' and field in _GAP_FIELDS:
        hint = f'核对{label}'
    elif action.startswith('complete P3 review: '):
        reason = action.removeprefix('complete P3 review: ')
        hint = f'完成 P3 流动性复核（{_P3_REASONS.get(reason, reason)}）'
    elif action.startswith('restore same-industry context (') and action.endswith(')'):
        reason = action[len('restore same-industry context ('):-1]
        hint = f'补充同行业对照资料（{_CACHE_ERRORS.get(reason, reason)}）'
    elif match := re.fullmatch(r'L3 condition (\d+) (contract invalid|review date invalid)', action):
        detail = '复核日期' if match[2] == 'review date invalid' else '约定'
        hint = f'核对 L3 条件 #{match[1]} 的{detail}'
    else:
        hint = _GAP_ACTIONS.get(action, action)
    return f'{label} · {hint}'


_ESCALATIONS = {
    'quote sources conflict': '行情来源之间有冲突',
    'multiple active holding rows for one code': '同一代码有多条在仓记录',
    'quote is stale': '行情已过期',
    'quote or timestamp unavailable': '缺少行情或时间戳',
    'current price reached the stored second stop line': '现价已触及第二档止损参考价',
    'current price reached the stored first stop line': '现价已触及第一档止损参考价',
    'explicit portfolio value is required for weights and risk budgets': '缺少组合总资产，无法计算仓位占比和风险预算',
    'account scope is unconfirmed; policy not applied; weights and risk budgets unavailable':
        '账户范围未确认，未执行政策，仓位占比和风险预算不可用',
}

_L3_CONTRACTS = {'versioned': '有条件尚待核实', 'legacy': '缺少当前生效的论点版本',
                 'invalid': '论点条件不完整', 'none': '没有持仓论点'}

_ESCALATION_PATTERNS = (
    (r'daily change (\S+)% is at or below -3%', lambda m: f'当日涨跌 {m[1]}%，已到 -3% 提醒线'),
    (r'relative change (\S+)pts is at or below -2pts', lambda m: f'相对行业 {m[1]} 个百分点，已到 -2 个百分点提醒线'),
    (r'(?:path (\S+)|Tier1) price target reached; review Step 4',
     lambda m: f'{"路径 " + m[1] if m[1] else "第一档"}目标价已到，复核第 4 步'),
    (r'alert (\S+) is due', lambda m: f'预警「{_ALERT_REASONS.get(m[1], m[1])}」已到复核日'),
    (r'L3 state requires verification \((.*)\)', lambda m: 'L3 持仓论点待核实：' + _L3_CONTRACTS.get(m[1], m[1])),
    (r'L3 condition (\d+) is due', lambda m: f'L3 条件 #{m[1]} 已到复核日'),
    (r'L3 condition (\d+) is triggered', lambda m: f'L3 条件 #{m[1]} 已触发'),
    (r'L3 condition (\d+) is watch \(as_of (\S+), next_review (\S+)\); no new risk',
     lambda m: f'L3 条件 #{m[1]} 观察中（资料截至 {m[2]}，下次复核 {m[3]}），无新增风险'),
)


def monitor_escalation(item: dict) -> str:
    # Saved evaluations keep the policy's English detail; the owner reads the Chinese rendering.
    detail = item['detail']
    if item['reason_code'] == 'risk_budget_exceeded':
        fields = dict(part.split('=', 1) for part in detail.split('; ') if '=' in part)
        scope = '单只' if fields.get('scope') == 'position' else '组合'
        ratio = fields.get('ratio', '?')
        if re.fullmatch(r'\d+(\.\d+)?%', ratio):
            ratio = f'{round(float(ratio[:-1]), 2):g}%'
        text = (f'{scope}止损参考风险 {fields.get("amount", "?").removesuffix(" CNY")} 元，占 {ratio}，'
                f'超过上限 {fields.get("limit", "?")}')
        principal, gain = fields.get('principal'), fields.get('unrealized_gain')
        if principal and gain and principal != 'unknown' and gain != 'unknown':
            text += f'（其中本金风险 {principal.removesuffix(" CNY")} 元、浮盈风险 {gain.removesuffix(" CNY")} 元）'
        return text
    if item['reason_code'] == 'denominator_missing':
        for english, chinese in _ESCALATIONS.items():
            detail = detail.replace(english, chinese)
        return detail.replace('; ', '；')
    for pattern, render in _ESCALATION_PATTERNS:
        if match := re.fullmatch(pattern, detail):
            return render(match)
    if item['reason_code'] == 'tier_review_due' and detail in _GAP_ACTIONS:
        # Match monitor_gap's rendering so a tier gap also recorded as an escalation collapses into one line.
        return f'分档退出条件 · {_GAP_ACTIONS[detail]}'
    return _ESCALATIONS.get(detail) or _GAP_ACTIONS.get(detail, detail)


def _names(policy: dict) -> dict[str, str]:
    research = policy.get('research') or {}
    names = {c['code']: c['card'].get('name') or c['code']
             for c in (research.get('candidates') or []) + (research.get('holdings') or []) if c.get('card')}
    return names | {h['code']: h.get('name') or h['code'] for h in policy.get('holdings') or []}


def monitor_lines(policy: dict, own_code: str | None = None) -> list[tuple[str, str]]:
    """Escalations, then data gaps; the same line for several holdings collapses into one."""
    names = _names(policy)
    lines: dict[str, list[str]] = {}
    for text, code in ([(monitor_escalation(e), e['code']) for e in policy.get('escalations') or []]
                       + [(monitor_gap(g), g['code']) for g in policy.get('data_gaps') or []]):
        codes = lines.setdefault(text, [])
        if code and code not in codes:
            codes.append(code)
    result = []
    for text, codes in lines.items():
        who = '' if own_code and codes == [own_code] else '、'.join(names.get(code, code) for code in codes)
        result.append((who, text))
    return result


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


# Reasons that put money at risk now; everything else asks for a review, and l3_watch only reports.
_URGENT = ('price_stop_2', 'price_stop_1', 'risk_budget_exceeded', 'daily_drop')
_WATCH = 'l3_watch'


def _concentration_lines(policy: dict, names: dict[str, str]) -> list[tuple[str, str]]:
    """Render account-level concentration warnings as watch lines, matching the daily brief."""
    out = []
    for item in (policy.get('account') or {}).get('concentration') or []:
        who = '、'.join(names.get(code, code) for code in item.get('codes') or [])
        parts = ([] if item.get('stock_value_pct') is None
                 else [f"占股票市值 {item['stock_value_pct']:.0f}%"])
        if item.get('stop_risk_pct') is not None and item.get('stop_risk_limit_pct') is not None:
            parts.append(f"止损风险 {item['stop_risk_pct']:.1f}% / 提示线 {item['stop_risk_limit_pct']:g}%")
        label = f"行业集中 {item['industry']}" if item.get('industry') else item.get('kind', '集中度')
        out.append((who, f"{label}：{'，'.join(parts)}" if parts else label))
    return out


def monitor_attention(policy: dict) -> dict:
    """Alerts by urgency: stop lines and risk limits first, then reviews and data gaps; watch-only items apart."""
    names = _names(policy)
    escalations = policy.get('escalations') or []

    def lines(items, gaps=()):
        return monitor_lines({'holdings': policy.get('holdings'), 'research': policy.get('research'),
                              'escalations': items, 'data_gaps': list(gaps)})

    urgent = lines(sorted((e for e in escalations if e['reason_code'] in _URGENT),
                          key=lambda e: _URGENT.index(e['reason_code'])))
    review = lines([e for e in escalations if e['reason_code'] not in _URGENT and e['reason_code'] != _WATCH],
                   policy.get('data_gaps') or [])
    watch = _concentration_lines(policy, names) + lines([e for e in escalations if e['reason_code'] == _WATCH])
    # The monitor marks a pending L3 condition as partial data without recording a gap; name it here.
    unverified = [] if policy.get('data_gaps') else list(dict.fromkeys(
        names.get(e['code'], e['code']) for e in escalations if e['reason_code'] == 'l3_candidate'))
    return {'urgent': urgent, 'review': review, 'watch': watch, 'unverified': unverified}


def monitor_page(policy: dict) -> dict:
    """One saved evaluation arranged for reading: alerts by urgency, switch comparisons, distance to stop lines."""
    from a_share_research.overview import account_figures

    names = _names(policy)
    attention = monitor_attention(policy)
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
    return attention | {'figures': account_figures(policy['account']), 'switches': switches, 'prompts': prompts,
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


FILTERS = dict(highlight_terms=highlight_terms, monitor_page=monitor_page, monitor_status=monitor_status, receipt_status=receipt_status,
               receipt_changes=receipt_changes,
               shanghai_minute=shanghai_minute, decimal_format=decimal_format,
               monitor_lines=monitor_lines, without_verdict=reading.without_verdict)
