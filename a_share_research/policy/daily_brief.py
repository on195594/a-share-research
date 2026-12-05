"""Capture and replay the daily monitor brief and per-holding dividend checks."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
import re
from typing import Annotated, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, field_validator

from a_share_research.policy import evaluation, monitor
from a_share_research.policy.v0 import commands_holdings, commands_monitor, domain, risk_budget


def implemented_rows(rows: list[dict]) -> list[dict]:
    """Preserve the implemented-dividend filter and per-share conversion."""
    implemented = []
    for row in rows:
        cash = row.get('cash_div_tax')
        if row.get('div_proc') != '实施' or not isinstance(row.get('record_date'), str):
            continue
        if not risk_budget.positive_number(cash) and not risk_budget.positive_number(row.get('stk_div')):
            continue
        implemented.append({
            'record_date': row['record_date'],
            'ex_date': row.get('ex_date') if isinstance(row.get('ex_date'), str) else None,
            'pay_date': row.get('pay_date') if isinstance(row.get('pay_date'), str) else None,
            'cash_div': float(cash) if risk_budget.positive_number(cash) else 0.0,
            'split_ratio': float(row['stk_div']) if risk_budget.positive_number(row.get('stk_div')) else 0.0,
        })
    return implemented


def _day(value: str) -> str:
    if not isinstance(value, str) or re.fullmatch('[0-9]{4}-[0-9]{2}-[0-9]{2}', value) is None:
        raise ValueError('daily input date must be YYYY-MM-DD')
    date.fromisoformat(value)
    return value


class Provider(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', allow_inf_nan=False)
    rows: list[dict] | None
    source: str = Field(min_length=1)
    status: Literal['ok', 'degraded', 'failed']
    fetched_at: str
    source_as_of: str | None
    error_code: str | None
    error_type: str | None

    @field_validator('fetched_at')
    @classmethod
    def timestamp(cls, value):
        evaluation._time(value, 'dividend provider fetched_at')
        return value

    @field_validator('source_as_of')
    @classmethod
    def as_of(cls, value):
        return None if value is None else _day(value)

    @field_validator('rows')
    @classmethod
    def row_dates(cls, rows):
        if rows is not None:
            for row in rows:
                for field in ('record_date', 'ex_date', 'pay_date'):
                    if isinstance(row.get(field), str):
                        _day(row[field])
        return rows


# One holding_events row in lifecycle query order; `int | float` keeps integral values as captured.
class LifecycleEvent(NamedTuple):
    event_type: Annotated[str, Field(min_length=1)]
    event_date: str
    shares: int | None
    price: int | float | None
    fees: int | float | None
    tax: int | float | None
    cash_amount: int | float | None
    inferred: int


class DividendInput(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', allow_inf_nan=False)
    holding_id: int = Field(gt=0)
    code: str = Field(min_length=1)
    name: str | None
    current_shares: int | None
    events: list[LifecycleEvent]
    provider: Provider

    @field_validator('events')
    @classmethod
    def lifecycle_events(cls, rows):
        for row in rows:
            _day(row.event_date)
        if [row.event_date for row in rows] != sorted(row.event_date for row in rows):
            raise ValueError('lifecycle events must retain event_date/id query order')
        return rows


class Bundle(evaluation.Bundle):
    dividend_today: str
    brief_today: str
    dividends: list[DividendInput]

    @field_validator('dividend_today', 'brief_today')
    @classmethod
    def days(cls, value):
        return _day(value)


def evaluate(bundle: dict, parameters: dict) -> dict:
    """Recompute the original monitor, entitlement checks and report without acquiring facts."""
    evaluation._json(bundle)
    parsed = Bundle.model_validate(bundle)
    if parsed.research_result != {'status': 'not_configured'}:
        raise evaluation.EvaluationError('daily brief does not fetch research cards')
    captured_day = evaluation._time(parsed.now, 'now').astimezone(domain._CST).date().isoformat()
    if not captured_day <= parsed.dividend_today <= parsed.brief_today:
        raise evaluation.EvaluationError('daily capture dates cannot precede the monitor or dividend check')
    # v0 annotates nested L3 dictionaries while building its result. Keep that
    # behavior inside a detached input copy so the captured evidence stays fixed.
    monitor_input = parsed.model_dump(mode='json', exclude={'dividend_today', 'brief_today', 'dividends'})
    snapshot = evaluation.evaluate(monitor_input, parameters)
    try:
        expected = sorted([(row['id'], row['code'], row['name'], row['shares']) for row in parsed.local['holdings']
                           if row['code'] != domain.BENCHMARK], key=lambda row: (row[1], row[0]))
    except (TypeError, KeyError):
        raise evaluation.EvaluationError('local holdings need identity, code, name and shares') from None
    if any(type(hid) is not int or hid < 1 or not isinstance(code, str) or not code
           or name is not None and not isinstance(name, str)
           or shares is not None and type(shares) is not int for hid, code, name, shares in expected):
        raise evaluation.EvaluationError('local dividend holding identity fields have invalid types')
    actual = [(row.holding_id, row.code, row.name, row.current_shares) for row in parsed.dividends]
    if (len({row[0] for row in expected}) != len(expected)
            or actual != expected):
        raise evaluation.EvaluationError('dividend checks must match every monitor stock holding in code/id order')
    findings, failures = [], []
    for holding in parsed.dividends:
        provider = holding.provider
        if provider.rows is None:
            failures.append(dict(holding_id=holding.holding_id, code=holding.code, name=holding.name,
                                 error_code=provider.error_code, error_type=provider.error_type))
            continue
        for item in commands_holdings.unrecorded_dividends(
                holding.events, implemented_rows(provider.rows), parsed.dividend_today):
            findings.append(dict(holding_id=holding.holding_id, code=holding.code, name=holding.name,
                                 current_shares=holding.current_shares, item=item))
    extra = [f"{row['code']} 疑似漏记分红：登记日{row['item']['record_date']} 应收{row['item']['cash']:.2f}元"
             '（通过 a-share 核对券商流水）' for row in findings]
    extra += [f"{row['code']} 分红未核对：数据获取失败" for row in failures]
    brief = commands_monitor.format_daily_brief(snapshot, extra, parsed.brief_today)
    return dict(status='ready' if brief else 'silent', exit_code=0, stdout=brief + '\n' if brief else '', stderr='',
                snapshot=snapshot, dividends=dict(checked=len(parsed.dividends), findings=findings, failures=failures))


def _dividend_response(code: str) -> dict:
    """Keep provider-normalized rows and safe provenance, including failed acquisition."""
    from a_share_research.core.providers import TushareDividendProvider
    failed = dict(rows=None, source='tushare.dividend', status='failed', fetched_at=domain.cst_now().isoformat(),
                  source_as_of=None, error_code='UNKNOWN_ERROR', error_type=None)
    try:
        result = TushareDividendProvider().fetch_dividend_history(code)
        # Missing cells are JSON null; no to_json float rounding or executable serialization.
        rows = (None if result.value is None else
                result.value.astype(object).where(result.value.notna(), None).to_dict('records'))
        value = dict(rows=rows, source=result.source, status=result.status, fetched_at=result.fetched_at,
                     source_as_of=result.source_as_of, error_code=result.error_code, error_type=None)
        evaluation._json(value)
        return value
    except Exception as exc:
        # The old scan isolates each provider failure. Never echo its body or credentials.
        return failed | {'error_type': type(exc).__name__}


def _lifecycles(conn) -> tuple[list, dict]:
    # TuShare `dividend` covers stocks only; a distribution on the benchmark fund surfaces as a cash
    # difference at the next broker reconciliation.
    holdings = conn.execute('SELECT id,code,name,shares FROM holdings WHERE exit_date IS NULL AND code != ? ORDER BY code',
                            (domain.BENCHMARK,)).fetchall()
    return holdings, {row[0]: commands_holdings._load_lifecycle_events(conn, row[0]) for row in holdings}


def collect(database: Path, parameters: dict, *, source: dict | None = None,
            verify_evidence: bool = True) -> dict:
    from a_share_research.policy import capture
    # daily-brief never included the separate research-card opportunity feed.
    bundle = capture.collect(database, parameters, source=source, include_research=False,
                             verify_evidence=verify_evidence)
    with capture.ledger_session(database, parameters, source, _lifecycles, include_analysis=False,
                                verify_evidence=False) as (_, _, (holdings, events)):
        today = domain.cst_today()
        # Per-holding TuShare calls are network-bound; serial fetches used ~9s of the 25s capture budget.
        with ThreadPoolExecutor(max(1, min(8, len(holdings)))) as pool:
            providers = list(pool.map(_dividend_response, [row[1] for row in holdings]))
        dividends = [dict(holding_id=hid, code=code, name=name, current_shares=shares,
                          events=[list(event) for event in events[hid]], provider=provider)
                     for (hid, code, name, shares), provider in zip(holdings, providers)]
        bundle.update(dividend_today=today, brief_today=domain.cst_today(), dividends=dividends)
        return evaluation.pack(bundle)


def run(conn, principal, database, request_id: str, expected_activation_id: int) -> dict:
    request = monitor._request(expected_activation_id) | {'action': 'policy.daily_brief'}
    def collect_inputs(database, parameters, source):
        return monitor.bounded_capture('daily brief', collect, database, parameters,
                                       source=source, verify_evidence=False)
    return monitor._run(conn, principal, database, request_id, request, collect_inputs,
                        evaluate, context_version=4)
