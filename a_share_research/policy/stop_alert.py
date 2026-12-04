"""Capture and replay stop alerts with caller-owned notification state."""
from datetime import date as calendar_date
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from a_share_research.policy import monitor


Code = Annotated[str, Field(min_length=1)]
StopLevel = Literal['near', 'stop1', 'stop2']


class StopState(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')

    date: str | None = None
    levels: dict[Code, StopLevel] = Field(default_factory=dict)

    @field_validator('date')
    @classmethod
    def calendar_day(cls, value):
        if value is None or re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value) is None:
            raise ValueError('stop state date must be a calendar date')
        calendar_date.fromisoformat(value)
        return value

    @field_validator('levels')
    @classmethod
    def nonblank_codes(cls, value):
        if any(not code.strip() for code in value):
            raise ValueError('stop state codes must be nonempty')
        return value


def validate_state(value: dict) -> dict:
    """Validate the stored state without inventing omitted dates or notification levels."""
    return StopState.model_validate(value).model_dump(mode='json', exclude_unset=True)


class Holding(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', allow_inf_nan=False)
    code: str = Field(min_length=1)
    name: str | None
    stop_loss_15: float | None
    stop_loss_20: float | None


class Bundle[Quote](BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', allow_inf_nan=False)
    risk_policy: dict
    now: str
    holdings: list[Holding]
    quotes: dict[str, Quote | None]
    previous_state: StopState


def evaluate(bundle: dict, parameters: dict) -> dict:
    """Return legacy output and next notification state; never read a clock, file or provider."""
    from a_share_research.policy import evaluation
    from a_share_research.policy.v0 import commands_holdings, domain, risk_budget, risk_gates
    from a_share_research.policy.v0.market_quotes import PriceQuote
    parsed, now = evaluation.validate_bundle(bundle, parameters, Bundle[evaluation.QuoteInput], cst=True)
    previous = parsed.previous_state.model_dump(mode='json', exclude_unset=True)
    result = dict(status='outside_session', exit_code=0, stdout='', stderr='', state=previous, alerts=[])
    if not domain.is_a_share_trading_hours(now):
        return result
    # Match the legacy SELECT ORDER BY code, retaining input order for equal codes.
    rows = sorted(parsed.holdings, key=lambda row: row.code)
    if not rows:
        return result | {'status': 'no_holdings'}
    today = now.date().isoformat()
    quotes = {code: None if value is None else PriceQuote(**value.model_dump())
              for code, value in parsed.quotes.items()}
    fresh = {}
    for row in rows:
        quote = quotes.get(row.code)
        stamp = quote and risk_gates._parse_time(quote.quote_as_of)
        if risk_budget.valid_quote(quote, today) and stamp and abs((now - stamp).total_seconds()) <= 900:
            fresh[row.code] = quote
    if not fresh:
        return result | dict(status='unavailable', exit_code=1,
                             stderr='止损预警：本时段所有持仓行情无效或过期，未能检查\n')
    levels = {row.code: level for row in rows if row.code in fresh
              and (level := commands_holdings.stop_level(fresh[row.code].price, row.stop_loss_15, row.stop_loss_20))}
    alerts, state = commands_holdings.new_stop_alerts(levels, previous, today)
    if not alerts:
        return result | {'status': 'no_alerts'}
    names = {row.code: row for row in rows}
    lines = []
    for code, level in alerts:
        row, quote = names[code], fresh[code]
        where = f'（{quote.quote_time}，{quote.source}）'
        if level == 'near':
            lines.append(f'⚠️ 接近止损 {row.name}({code}) 现价{quote.price:.2f}，距第一档{row.stop_loss_15:.3f}'
                         f'仅{(quote.price - row.stop_loss_15) / quote.price:+.1%}{where}')
        else:
            stop = row.stop_loss_20 if level == 'stop2' else row.stop_loss_15
            label = '第二档' if level == 'stop2' else '第一档'
            lines.append(f'🚨 止损预警 {row.name}({code}) 现价{quote.price:.2f} 已跌破{label}止损{stop:.3f}{where}')
    lines.append('按 a-share 的生效政策复核止损与 L3；预警不等于自动卖出。')
    return result | dict(status='alerts', stdout='\n'.join(lines) + '\n', state=state,
                         alerts=[dict(code=code, level=level) for code, level in alerts])


def collect(parameters: dict, previous_state: dict, *, source: dict | None = None,
            verify_evidence: bool = True) -> dict:
    """Capture canonical stop lines and current holding quotes; never write notification state."""
    from a_share_research.policy import capture, evaluation
    from a_share_research.policy.v0 import db, domain, market_quotes
    previous_state = validate_state(previous_state)
    with capture.ledger_session(parameters, source, include_analysis=False, verify_evidence=verify_evidence) as (now, _):
        holdings, quotes = [], {}
        if domain.is_a_share_trading_hours(now):
            with db.read_only_db_session() as conn:
                rows = conn.execute('SELECT code,name,stop_loss_15,stop_loss_20 FROM holdings '
                                    'WHERE exit_date IS NULL ORDER BY code').fetchall()
            holdings = [dict(zip(('code', 'name', 'stop_loss_15', 'stop_loss_20'), row, strict=True)) for row in rows]
            if holdings:
                quotes = market_quotes.fetch_current_price_quotes([row['code'] for row in holdings])
        return evaluation.pack(dict(risk_policy=parameters, now=now, holdings=holdings,
                                    quotes=quotes, previous_state=previous_state))


def run(conn, principal, database, request_id: str, expected_activation_id: int, previous_state: dict) -> dict:
    """Retain one alert assessment; the caller owns sending and advancing its notification state."""
    request = monitor._request(expected_activation_id) | dict(action='policy.stop_alert', previous_state=validate_state(previous_state))
    def collect_inputs(database, parameters, source):
        return monitor._capture(database, 'a_share_research.policy.stop_alert',
            dict(parameters=parameters, previous_state=request['previous_state'], source=source, verify_evidence=False))
    def evaluate_inputs(bundle, parameters):
        if bundle.get('previous_state') != request['previous_state']:
            raise ValueError('captured notification state differs from the request')
        return evaluate(bundle, parameters)
    return monitor._run(conn, principal, database, request_id, request, collect_inputs, evaluate_inputs, context_version=3)


def main() -> int:
    return monitor.collector_main('stop', collect, 'previous_state')


if __name__ == '__main__':
    raise SystemExit(main())
