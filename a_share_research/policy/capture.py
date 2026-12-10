"""Capture v0 monitoring inputs under an already selected policy.

The caller owns authentication, policy activation and source consistency checks.
This module never selects another policy or writes account state.
"""
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
import json
import os
from pathlib import Path
import sqlite3

from a_share_research import gate, market
from a_share_research.account.nav import latest_close_day
from a_share_research.core.market_data import EMPTY_RESPONSE
from a_share_research.policy import account_input, evaluation
from a_share_research.policy.v0 import (commands_holdings, commands_monitor, db, domain, monitor_research, paths,
                                        risk_budget, risk_policy)

# One bounded request covers ordinary suspensions; only an empty window falls back to the full history.
_RECENT_CLOSE_DAYS = 400
_FIRST_SESSION = date(1990, 12, 1)


class CaptureError(ValueError):
    """The selected policy and stored account inputs cannot be combined safely."""


def _current_policy(parameters: dict, current: datetime) -> None:
    evaluation.validate_parameters(parameters)
    if parameters['source'] == 'not_applied_account_scope_required':
        raise CaptureError('active monitoring requires a confirmed account scope')
    if account_input.policy_window_status(parameters, current) is not None:
        raise CaptureError('selected policy is not currently effective and confirmed')


def _quote_day(current: datetime) -> str:
    """The session quotes must belong to: today from the 09:30 open, otherwise the last completed session.

    Without a calendar answer this stays on the calendar day, so off-session quotes remain stale.
    """
    today = current.date()
    if os.environ.get('TUSHARE_TOKEN'):
        result = market.market_data_provider().fetch_trading_calendar((today - timedelta(days=40)).isoformat(),
                                                                       today.isoformat())
        if result.status == 'ok' and result.value is not None and not result.value.empty:
            open_days = set(result.value.loc[result.value['is_open'].eq('1'), 'cal_date'])
            if today in open_days and current.time() >= time(9, 30):
                return today.isoformat()
            prior = [day for day in open_days if day < today]
            if prior:
                return max(prior).isoformat()
    return today.isoformat()


def last_close(code: str, current: datetime, quote_day: str | None = None) -> commands_holdings.PriceQuote | None:
    """Use cached unadjusted daily bars through the latest completed session, including long suspensions."""
    provider = market.market_data_provider()
    end = latest_close_day(current)
    if quote_day is not None:
        # Before today's close the quote session can be today, whose daily bar does not exist yet.
        end = min(end, date.fromisoformat(quote_day))
    for start in (end - timedelta(days=_RECENT_CLOSE_DAYS), _FIRST_SESSION):
        bars = provider.fetch_daily_bars(code, start.isoformat(), end.isoformat())
        if bars.value is not None and not bars.value.empty:
            return commands_holdings.PriceQuote(float(bars.value.iloc[-1]['close']), bars.source_as_of, '15:00:00',
                                                source=bars.source, suspended=True)
        if bars.error_code != EMPTY_RESPONSE:
            return None
    return None


def holding_quote(code: str, quote: commands_holdings.PriceQuote | None, current: datetime,
                  quote_day: str | None = None) -> commands_holdings.PriceQuote | None:
    if quote is None:
        return last_close(code, current, quote_day)
    today = current.date().isoformat()
    target_day = quote_day or today
    # A prior-session quote values the account only as that session's completed close.
    intraday = target_day == today and current.hour < 15
    if risk_budget.valid_quote(quote, target_day) and (intraday or quote.quote_time >= '15:00:00'):
        return quote
    return None


def _ledger_denominator(parameters: dict, current: datetime, source: dict, cash: float, holdings: list[dict],
                        quotes: dict[str, commands_holdings.PriceQuote | None],
                        quote_day: str | None = None) -> risk_policy.RiskParameters:
    scope = source['watermark']['account_scope']
    stock_value = 0.0
    quote_times = []
    for holding in holdings:
        code = holding['code']
        quote = holding_quote(code, quotes[code], current, quote_day)
        if quote is None:
            return risk_policy.RiskParameters(None, parameters, account_scope=scope)
        stock_value += holding['shares'] * quote.price
        quote_times.append(datetime.fromisoformat(quote.quote_as_of).replace(tzinfo=current.tzinfo))
    as_of = max(quote_times, default=current)
    off_account = parameters.get('off_account_strategy_cash', 0.0)
    return risk_policy.RiskParameters(stock_value + cash + off_account, parameters, account_scope=scope,
                                      portfolio_value_as_of=as_of.isoformat(), off_account_strategy_cash=off_account)


def _verify_ledger(conn: sqlite3.Connection, database: Path, source: dict, *, verify_evidence: bool) -> float:
    """Check the source inside the connection's open read transaction and return the ledger cash."""
    if verify_evidence:
        row = conn.execute('SELECT mode,updated_at,watermark FROM main.account_source WHERE id=1').fetchone()
        if row is None or account_input.read(conn, database.parent, row, verify_evidence=True) != source:
            raise CaptureError('ledger source changed during collection')
    elif account_input.watermarks(conn) != account_input.source_watermarks(source):
        raise CaptureError('ledger source changed during collection')
    cash, = conn.execute("SELECT json_extract(projection,'$.cash') FROM main.account_books WHERE account_id=?",
                         (source['watermark']['account_id'],)).fetchone()
    return float(cash)


def _sleeve_shares(conn: sqlite3.Connection, source: dict) -> int:
    """The quasi-cash sleeve is no policy holding (account_store.install), but its value stays in the denominator."""
    shares, = conn.execute('SELECT json_extract(projection, ?) FROM main.account_books WHERE account_id=?',
                           (f'$.positions."{domain.BENCHMARK}"', source['watermark']['account_id'])).fetchone()
    return shares or 0


@contextmanager
def ledger_session[T](database: Path, parameters: dict, source: dict | None, read: Callable[[sqlite3.Connection], T],
                      *, include_analysis: bool = True,
                      verify_evidence: bool = True) -> Iterator[tuple[datetime, float, T]]:
    """Yield (now, cash, read(conn)) for one verified ledger, with the policy valid on entry and exit.

    `read` runs on a private mode=ro connection whose TEMP projection was built from the same
    snapshot the source was verified against, so concurrent captures never see another account.
    The connection closes before the caller acquires quotes; the source is rechecked on exit.
    """
    if source is None:
        raise CaptureError('ledger source is required')
    account_input.validate_source(source)
    now = domain.cst_now()
    _current_policy(parameters, now)
    if parameters.get('account_scope') != source['watermark']['account_scope']:
        raise CaptureError('ledger binding differs from selected policy scope')
    with db.read_only_db_session(database, account_id=source['watermark']['account_id'],
                                 analysis=include_analysis) as conn:
        cash = _verify_ledger(conn, database, source, verify_evidence=verify_evidence)
        local = read(conn)
    yield now, cash, local
    with db.read_only_db_session(database) as conn:
        _verify_ledger(conn, database, source, verify_evidence=False)
    # Reject policies that expire during collection without re-running full evaluation.
    _current_policy(parameters, domain.cst_now())


def collect(database: Path, parameters: dict, *, source: dict | None = None, include_research: bool = True,
            verify_evidence: bool = True) -> dict:
    """Capture verified account inputs, stored research and bounded quotes as a replayable JSON bundle."""
    def read(conn):
        return commands_monitor._load_monitor_local_snapshot(conn), _sleeve_shares(conn, source)

    with ledger_session(database, parameters, source, read,
                        verify_evidence=verify_evidence) as (now, cash, (local, sleeve)):
        # Own a JSON copy so collection cannot accidentally mutate the registered parameters.
        parameters = json.loads(gate.canonical(parameters))
        # ledger_session verified the originals on entry and re-checks the full source state on exit.
        research = (monitor_research.fetch_cards(database, verify_evidence=False) if include_research
                    else {'status': 'not_configured'})
        codes = list(dict.fromkeys(item['code'] for item in local['holdings']))
        industry_cache = paths.industry_cache_path(database.parent)
        # The service owns its persistent market cache; an expired/missing cache
        # can be refreshed using only its market credential, never host config.
        if codes and os.environ.get('TUSHARE_TOKEN'):
            from a_share_research.core.providers.tushare_fundamentals import TushareFundamentalsProvider
            TushareFundamentalsProvider(cache_path=industry_cache).fetch_industry_map()
        valued = [*local['holdings'], dict(code=domain.BENCHMARK, shares=sleeve)] if sleeve else local['holdings']
        quote_day = _quote_day(now) if codes or sleeve else now.date().isoformat()
        quotes, industry = commands_holdings.fetch_monitor_price_quotes([*codes, domain.BENCHMARK] if sleeve else codes,
                                                                        industry_cache, quote_day=quote_day)
        denominator = _ledger_denominator(parameters, now, source, cash, valued, quotes, quote_day)
        quotes = {code: quotes[code] for code in codes}
        denominator_evidence = denominator.denominator_evidence() | dict(
            portfolio_value_source='ledger_cash_and_quotes', ledger_cash=cash, benchmark_sleeve_shares=sleeve,
            portfolio_value_recorded_at=now.isoformat())
        return evaluation.pack(dict(
            local=local, quotes=quotes, portfolio_value=denominator.portfolio_value,
            industry_result=industry, now=now, quote_day=quote_day, risk_policy=parameters,
            denominator_evidence=denominator_evidence,
            account_scope_required=False, research_result=research))
