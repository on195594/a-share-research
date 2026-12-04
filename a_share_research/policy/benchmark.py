"""Capture and replay ledger performance against total-return benchmarks."""
from datetime import date
import math
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from a_share_research.policy import monitor, registry


BENCHMARKS = (("H00300.CSI", "沪深300全收益"), ("H00922.CSI", "中证红利全收益"))


def _finite_event_amount(value: object, field: str) -> float:
    """Read one persisted monetary field without silently accepting NaN/Inf."""
    if value is None:
        return 0.0
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError(f"账本字段 {field} 非法")
    try:
        parsed = float(value)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"账本字段 {field} 非法") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"账本字段 {field} 非有限数值")
    return parsed


def ledger_cash_flows(events: list[tuple]) -> list[tuple[str, float]]:
    """Investor cash flows (buys negative) from all lifecycles' ledger events.

    Rows use ``event_type, event_date, shares, price, fees, tax, cash_amount``.
    """
    flows = []
    for event_type, event_date, shares, price, fees, tax, cash_amount, *_ in events:
        costs = _finite_event_amount(fees, "fees") + _finite_event_amount(tax, "tax")
        if event_type == "buy":
            flows.append((event_date, -(shares * price + costs)))
        elif event_type == "sell":
            flows.append((event_date, shares * price - costs))
        elif event_type == "dividend":
            flows.append((event_date, _finite_event_amount(cash_amount, "cash_amount")))
    return flows


def public_market_equivalent(
    flows: list[tuple[str, float]], closes: dict[str, float]
) -> float:
    """Net P&L had every ledger cash flow bought or sold the index instead.

    Each flow trades at the first index close on or after its date; the mirror
    is valued at the last close supplied, which must be the valuation date.
    """
    days = sorted(closes)
    units = 0.0
    for flow_date, flow in flows:
        trade_day = next((day for day in days if day >= flow_date), None)
        if trade_day is None:
            raise ValueError(f"指数在 {flow_date} 之后没有收盘价")
        units -= flow / closes[trade_day]
    return sum(flow for _, flow in flows) + units * closes[days[-1]]


def prepare(events: list, benchmarks: dict) -> dict:
    if not events or set(benchmarks) != {code for code, _ in BENCHMARKS} or any(not v for v in benchmarks.values()):
        raise ValueError('账本或指数资料不完整')
    first = events[0][2]
    valuation_day = min(max(closes) for closes in benchmarks.values())
    if valuation_day < first:
        raise ValueError('估值日期早于首笔交易')
    flows = ledger_cash_flows([row[1:] for row in events if row[2] <= valuation_day])
    open_shares = {}
    for code, event_type, day, shares, *_ in events:
        if day <= valuation_day and event_type in ('buy', 'sell', 'adjustment'):
            delta = (shares or 0) * (-1 if event_type == 'sell' else 1)
            open_shares[code] = open_shares.get(code, 0) + delta
    return dict(first=first, valuation_day=valuation_day, flows=[list(row) for row in flows], open_shares=open_shares)


def calculate(events: list, benchmarks: dict, prices: dict) -> dict:
    prepared = prepare(events, benchmarks)
    first, valuation_day, flows, open_shares = (prepared[k] for k in ('first', 'valuation_day', 'flows', 'open_shares'))
    required = {code for code, shares in open_shares.items() if shares}
    if set(prices) != required or any(type(p) not in (int, float) or not math.isfinite(p) or p <= 0 for p in prices.values()):
        raise ValueError('在仓股票缺少有效价格')
    market_value = sum(shares * prices[code] for code, shares in open_shares.items() if shares)
    gross_buys = -sum(flow for _, flow in flows if flow < 0)
    pnl = sum(flow for _, flow in flows) + market_value
    if gross_buys <= 0 or not all(math.isfinite(v) for v in (market_value, gross_buys, pnl)):
        raise ValueError('账本没有有效买入现金流或计算溢出')
    lines = [f"账本 vs 指数（{first} 至 {valuation_day} 收盘）| 累计买入 {gross_buys:,.0f} 元 | 在仓市值 {market_value:,.0f} 元",
             f"  账本净盈亏：{pnl:+,.0f} 元（{pnl / gross_buys:+.2%}）"]
    comparisons = []
    for code, label in BENCHMARKS:
        closes = {day: px for day, px in benchmarks[code].items() if day <= valuation_day}
        bench = public_market_equivalent(flows, closes)
        excess = pnl - bench
        if not math.isfinite(bench) or not math.isfinite(excess):
            raise ValueError('指数比较计算溢出')
        comparisons.append(dict(code=code, label=label, pnl=bench, excess=excess))
        lines.append(f"  同样现金流买{label}：{bench:+,.0f} 元（{bench / gross_buys:+.2%}） | 账本超额 {excess:+,.0f} 元")
    contains_inferred = any(row[8] for row in events)
    if contains_inferred:
        lines.append('  ⚠️ 含推断补录的早期事件：结果为近似值，须与券商流水核对')
    lines.append('  样本期短、交易少时只说明期间相对表现，不证明方法有效')
    return prepared | dict(stdout='\n'.join(lines) + '\n', market_value=market_value, gross_buys=gross_buys,
                           pnl=pnl, comparisons=comparisons, contains_inferred=contains_inferred)


class Metadata(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', allow_inf_nan=False)
    status: Literal['ok', 'degraded', 'failed']
    source: str
    fetched_at: str
    source_as_of: str | None
    error_code: str | None
    error_type: str | None
    fallback_reason: str | None
    freshness_days: int | None = Field(ge=0)


class IndexResponse(Metadata):
    rows: list[dict] | None


class PriceResponse(Metadata):
    value: float | None = Field(gt=0)


class Bundle(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', allow_inf_nan=False)
    risk_policy: dict
    now: str
    end: str
    events: list[list]
    indices: dict[str, IndexResponse]
    prices: dict[str, PriceResponse]


def _day(value):
    from a_share_research.policy import evaluation
    if type(value) is not str:
        raise evaluation.EvaluationError('date must be YYYY-MM-DD')
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise evaluation.EvaluationError('date must be YYYY-MM-DD') from None
    if parsed.isoformat() != value:
        raise evaluation.EvaluationError('date must be YYYY-MM-DD')
    return value


def _events(rows, end):
    from a_share_research.policy import evaluation
    previous = ''
    for row in rows:
        if len(row) != 9:
            raise evaluation.EvaluationError('event must have exactly nine fields')
        code, kind, day, shares, price, fees, tax, cash, inferred = row
        if type(code) is not str or not code or kind not in ('buy', 'sell', 'dividend', 'adjustment'):
            raise evaluation.EvaluationError('invalid event code or type')
        if _day(day) > end or day < previous:
            raise evaluation.EvaluationError('events must be ordered and no later than end')
        previous = day
        if shares is not None and type(shares) is not int:
            raise evaluation.EvaluationError('event shares must be integer or null')
        for value in (price, fees, tax, cash):
            if value is not None and type(value) not in (int, float):
                raise evaluation.EvaluationError('event amounts must be numbers or null')
        if type(inferred) is not int or inferred not in (0, 1):
            raise evaluation.EvaluationError('inferred must be zero or one')
        if kind in ('buy', 'sell') and (shares is None or shares <= 0 or price is None or price <= 0):
            raise evaluation.EvaluationError('trade requires positive shares and price')
        if any(value is not None and value < 0 for value in (fees, tax, cash)):
            raise evaluation.EvaluationError('event costs and cash must be nonnegative')


def _failure(kind, code, response=None):
    return dict(kind=kind, code=code, error_code=response.error_code if response else None,
                error_type=response.error_type if response else None)


def index_closes(indices: dict, end: str) -> dict | None:
    """Validate captured index responses, preserving last-row duplicate semantics."""
    from a_share_research.policy import evaluation
    evaluation._json(indices)
    end = _day(end)
    if type(indices) is not dict or set(indices) != {c for c, _ in BENCHMARKS}:
        raise evaluation.EvaluationError('indices must contain exactly the registered benchmarks')
    benchmarks = {}
    unavailable = False
    for code, data in indices.items():
        response = IndexResponse.model_validate(data)
        evaluation._time(response.fetched_at, 'fetched_at')
        if response.source_as_of is not None:
            _day(response.source_as_of)
        closes = {}
        for row in response.rows or []:
            if 'date' not in row or 'close' not in row:
                raise evaluation.EvaluationError('index rows require date and close')
            day, close = _day(row['date']), row['close']
            if day > end or type(close) not in (int, float) or close <= 0:
                raise evaluation.EvaluationError('invalid index date or close')
            closes[day] = close
        unavailable = unavailable or response.status == 'failed' or not closes
        benchmarks[code] = closes
    return None if unavailable else benchmarks


def evaluate(bundle: dict, parameters: dict) -> dict:
    from a_share_research.policy import evaluation
    parsed, _ = evaluation.validate_bundle(bundle, parameters, Bundle)
    end = _day(parsed.end)
    _events(parsed.events, end)
    for response in [*parsed.indices.values(), *parsed.prices.values()]:
        evaluation._time(response.fetched_at, 'fetched_at')
        if response.source_as_of is not None:
            _day(response.source_as_of)
    result = dict(status='unavailable', exit_code=1, stdout='', stderr='', metrics=None, failures=[])
    if not parsed.events:
        if parsed.indices or parsed.prices:
            raise evaluation.EvaluationError('empty events require empty indices and prices')
        return result | dict(status='no_events', stderr='错误：账本没有交易事件\n')
    if set(parsed.indices) != {code for code, _ in BENCHMARKS}:
        raise evaluation.EvaluationError('indices must contain exactly the registered benchmarks')
    benchmarks = index_closes(bundle['indices'], end)
    failures = [_failure('index', code, response) for code, response in parsed.indices.items()
                if response.status == 'failed' or not response.rows]
    if failures:
        if parsed.prices:
            raise evaluation.EvaluationError('unavailable indices require empty prices')
        return result | dict(stderr='错误：指数行情不可用，无法比较账本\n', failures=failures)
    try:
        prepared = prepare(parsed.events, benchmarks)
    except ValueError:
        if parsed.prices:
            raise evaluation.EvaluationError('unavailable valuation requires empty prices') from None
        return result | dict(stderr='错误：账本或指数资料无法完成比较\n', failures=[_failure('calculation', None)])
    required = {code for code, shares in prepared['open_shares'].items() if shares}
    if set(parsed.prices) != required:
        raise evaluation.EvaluationError('prices must match nonzero ledger holdings exactly')
    failures = [_failure('stock', code, response) for code, response in parsed.prices.items()
                if response.status == 'failed' or response.value is None]
    if failures:
        return result | dict(stderr='错误：持仓收盘价不可用，无法比较账本\n', failures=failures)
    warnings = []
    for code in prepared['open_shares']:
        response = parsed.prices.get(code)
        if response is not None and response.status == 'degraded':
            warnings.append(f"价格参考：{code} {prepared['valuation_day']} 使用 {response.source_as_of} 收盘价，"
                            f"相差 {response.freshness_days} 天（{response.source}；{response.fallback_reason}）\n")
    try:
        metrics = calculate(parsed.events, benchmarks, {c: r.value for c, r in parsed.prices.items()})
    except (ValueError, OverflowError):
        return result | dict(stderr=''.join(warnings) + '错误：账本或指数资料无法完成比较\n',
                             failures=[_failure('calculation', None)])
    stdout = metrics.pop('stdout')
    return result | dict(status='ready', exit_code=0, stdout=stdout, stderr=''.join(warnings), metrics=metrics)


def _end(value):
    if not isinstance(value, str):
        raise registry.PolicyError('end 须为 YYYY-MM-DD 日期', 422)
    try:
        if date.fromisoformat(value).isoformat() != value:
            raise ValueError
    except ValueError:
        raise registry.PolicyError('end 须为 YYYY-MM-DD 日期', 422) from None
    return value


def _response(call, *, kind: str, source: str) -> dict:
    from a_share_research.policy.evaluation import _json
    from a_share_research.policy.v0 import domain
    field = 'rows' if kind == 'index' else 'value'
    failed = {field: None, 'status': 'failed', 'source': source, 'fetched_at': domain.cst_now().isoformat(),
              'source_as_of': None, 'error_code': 'UNKNOWN_ERROR', 'error_type': None,
              'fallback_reason': None, 'freshness_days': None}
    try:
        result = call()
        value = result.value
        if kind == 'index' and value is not None:
            value = value.astype(object).where(value.notna(), None).to_dict('records')
        response = {field: value, 'status': result.status, 'source': result.source, 'fetched_at': result.fetched_at,
                    'source_as_of': result.source_as_of, 'error_code': result.error_code, 'error_type': None,
                    'fallback_reason': result.fallback_reason, 'freshness_days': result.freshness_days}
        _json(response)
        return response
    except Exception as exc:
        return failed | {'error_type': type(exc).__name__}


def collect(parameters: dict, end: str, *, source: dict | None = None,
            verify_evidence: bool = True) -> dict:
    from a_share_research.core.providers import TushareMarketDataProvider
    from a_share_research.policy import capture, evaluation
    from a_share_research.policy.v0 import db, paths
    end = _end(end)
    with capture.ledger_session(parameters, source, include_analysis=False, verify_evidence=verify_evidence) as (now, _):
        with db.read_only_db_session() as conn:
            events = conn.execute('SELECT code,event_type,event_date,shares,price,fees,tax,cash_amount,inferred '
                                  'FROM holding_events WHERE event_date<=? ORDER BY event_date,id', (end,)).fetchall()
        indices, prices = {}, {}
        if events:
            provider = TushareMarketDataProvider(token=paths.tushare_token())
            for code, _ in BENCHMARKS:
                indices[code] = _response(lambda: provider.fetch_index_bars(code, events[0][2], end),
                                           kind='index', source='tushare.index_daily')
            # Use the same pure validation/selection as replay; never select a day from a failed index.
            closes = index_closes(indices, end)
            if closes is not None:
                try:
                    prepared = prepare(events, closes)
                except ValueError:
                    prepared = None  # Pure replay retains the calculation failure with the original inputs.
                for code, shares in (prepared['open_shares'] if prepared else {}).items():
                    if shares:
                        prices[code] = _response(lambda: provider.fetch_close_price(code, prepared['valuation_day']),
                                                kind='stock', source='tushare.daily')
        return evaluation.pack(dict(risk_policy=parameters, now=now, end=end,
                                    events=[list(row) for row in events], indices=indices, prices=prices))


def run(conn, principal, database, request_id: str, expected_activation_id: int, end: str) -> dict:
    request = monitor._request(expected_activation_id) | dict(action='policy.benchmark', end=_end(end))
    def collect_inputs(database, parameters, source):
        return monitor._capture(database, 'a_share_research.policy.benchmark',
            dict(parameters=parameters, end=request['end'], source=source, verify_evidence=False), market_token=True)
    def evaluate_inputs(bundle, parameters):
        if bundle.get('end') != request['end']:
            raise ValueError('captured end date differs from request')
        return evaluate(bundle, parameters)
    return monitor._run(conn, principal, database, request_id, request, collect_inputs, evaluate_inputs, context_version=5)


def main() -> int:
    return monitor.collector_main('benchmark', collect, 'end')


if __name__ == '__main__':
    raise SystemExit(main())
