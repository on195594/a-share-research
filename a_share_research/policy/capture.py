"""Capture v0 monitoring inputs under an already selected policy in an isolated process.

The caller owns authentication, policy activation and source consistency checks.
This module never selects another policy, writes account state or accepts paths.
"""
from contextlib import closing, contextmanager
from datetime import datetime
import json
import os
import sqlite3

from a_share_research import gate
from a_share_research.account.nav import latest_close_day
from a_share_research.core.providers import TushareMarketDataProvider
from a_share_research.policy import account_input, evaluation, monitor
from a_share_research.policy.v0 import commands_holdings, commands_monitor, domain, monitor_research, paths, risk_budget, risk_policy


class CaptureError(ValueError):
    """The selected policy and stored account inputs cannot be combined safely."""


def _current_policy(parameters: dict, current: datetime) -> None:
    evaluation.validate_parameters(parameters)
    if parameters['source'] == 'not_applied_account_scope_required':
        raise CaptureError('active monitoring requires a confirmed account scope')
    if account_input.policy_window_status(parameters, current) is not None:
        raise CaptureError('selected policy is not currently effective and confirmed')


def last_close(code: str, current: datetime) -> commands_holdings.PriceQuote | None:
    """Use unadjusted daily bars through the latest completed session, including long suspensions."""
    bars = TushareMarketDataProvider().fetch_daily_bars(code, '1990-12-01', latest_close_day(current).isoformat())
    if bars.value is None:
        return None
    return commands_holdings.PriceQuote(float(bars.value.iloc[-1]['close']), bars.source_as_of, '15:00:00',
                                        source=bars.source, suspended=True)


def holding_quote(code: str, quote: commands_holdings.PriceQuote | None,
                  current: datetime) -> commands_holdings.PriceQuote | None:
    if quote is None:
        return last_close(code, current)
    if risk_budget.valid_quote(quote, current.date().isoformat()) and (current.hour < 15 or quote.quote_time >= '15:00:00'):
        return quote
    return None


def _ledger_denominator(parameters: dict, current: datetime, source: dict, cash: float, holdings: list[dict],
                        quotes: dict[str, commands_holdings.PriceQuote | None]) -> risk_policy.RiskParameters:
    scope = source['watermark']['account_scope']
    stock_value = 0.0
    quote_times = []
    for holding in holdings:
        code = holding['code']
        quote = holding_quote(code, quotes[code], current)
        if quote is None:
            return risk_policy.RiskParameters(None, parameters, account_scope=scope)
        stock_value += holding['shares'] * quote.price
        quote_times.append(datetime.fromisoformat(quote.quote_as_of).replace(tzinfo=current.tzinfo))
    as_of = max(quote_times, default=current)
    off_account = parameters.get('off_account_strategy_cash', 0.0)
    return risk_policy.RiskParameters(stock_value + cash + off_account, parameters, account_scope=scope,
                                      portfolio_value_as_of=as_of.isoformat(), off_account_strategy_cash=off_account)


def _verify_ledger(source: dict, *, verify_evidence: bool = True) -> float:
    account_input.validate_source(source)
    database=paths.cache_db_path().resolve()
    with closing(sqlite3.connect(database.as_uri()+'?mode=ro',uri=True)) as connection:
        connection.execute('BEGIN')
        row=connection.execute('SELECT mode,source_sha256,updated_at,watermark FROM account_source WHERE id=1').fetchone()
        if row is None or account_input.read(connection, database.parent, row, verify_evidence=verify_evidence) != source:
            raise CaptureError('ledger source changed during collection')
        cash, = connection.execute("SELECT json_extract(projection,'$.cash') FROM account_books WHERE account_id=?",
                                   (source['watermark']['account_id'],)).fetchone()
        return float(cash)


@contextmanager
def _ledger_projection(source: dict, *, include_analysis: bool = True, verify_evidence: bool = True):
    cash = _verify_ledger(source, verify_evidence=verify_evidence)
    selected = {'POLICY_V0_ACCOUNT_SHADOW': source['watermark']['account_id']}
    if include_analysis:
        selected['POLICY_V0_ANALYSIS_SHADOW'] = '1'
    previous = {key: os.environ.get(key) for key in ('POLICY_V0_ACCOUNT_SHADOW', 'POLICY_V0_ANALYSIS_SHADOW')}
    os.environ.update(selected)
    if not include_analysis:
        os.environ.pop('POLICY_V0_ANALYSIS_SHADOW', None)
    try:
        yield cash
        _verify_ledger(source, verify_evidence=False)
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@contextmanager
def ledger_session(parameters: dict, source: dict | None, *, include_analysis: bool = True,
                   verify_evidence: bool = True):
    """Bind a verified ledger projection, validate the active policy on entry and exit."""
    if source is None:
        raise CaptureError('ledger source is required')
    with _ledger_projection(source, include_analysis=include_analysis, verify_evidence=verify_evidence) as cash:
        now = domain.cst_now()
        _current_policy(parameters, now)
        if parameters.get('account_scope') != source['watermark']['account_scope']:
            raise CaptureError('ledger binding differs from selected policy scope')
        yield now, cash
        # Reject policies that expire during collection without re-running full evaluation.
        _current_policy(parameters, domain.cst_now())


def collect(parameters: dict, *, source: dict | None = None, include_research: bool = True,
            verify_evidence: bool = True) -> dict:
    """Capture verified account inputs, stored research and bounded quotes as a replayable JSON bundle."""
    with ledger_session(parameters, source, verify_evidence=verify_evidence) as (now, cash):
        # Own a JSON copy so collection cannot accidentally mutate the registered parameters.
        parameters = json.loads(gate.canonical(parameters))
        local = commands_monitor._load_monitor_local_snapshot()
        # ledger_session verifies originals before yield and re-checks the full source state after yield.
        research = monitor_research.fetch_cards(verify_evidence=False) if include_research else {'status': 'not_configured'}
        codes = list(dict.fromkeys(item['code'] for item in local['holdings']))
        # The service owns its persistent market cache; an expired/missing cache
        # can be refreshed using only its market credential, never host config.
        if codes and os.environ.get('TUSHARE_TOKEN'):
            from a_share_research.core.providers import TushareFundamentalsProvider
            TushareFundamentalsProvider(cache_path=paths.industry_cache_path()).fetch_industry_map()
        quotes, industry = commands_holdings.fetch_monitor_price_quotes(codes)
        denominator = _ledger_denominator(parameters, now, source, cash, local['holdings'], quotes)
        denominator_evidence = denominator.denominator_evidence() | dict(
            portfolio_value_source='ledger_cash_and_quotes', ledger_cash=cash, portfolio_value_recorded_at=now.isoformat())
        return evaluation.pack(dict(
            local=local, quotes=quotes, portfolio_value=denominator.portfolio_value,
            industry_result=industry, now=now, risk_policy=parameters,
            denominator_evidence=denominator_evidence,
            account_scope_required=denominator.account_scope_required, research_result=research))


def main() -> int:
    return monitor.collector_main('policy', collect)


if __name__ == '__main__':
    raise SystemExit(main())
