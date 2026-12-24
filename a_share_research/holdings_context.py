"""Freeze one company's verified position as research input; the home page reads the same ledger projections."""
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import json
import sqlite3

from a_share_research import research_queries
from a_share_research.account import cycle_store, position_store
from a_share_research.core import stock_codes
from a_share_research.policy import account_view, state
from a_share_research.policy.domain import BENCHMARK


def positions(conn, source, code: str | None = None):
    account_id = source['account_id']
    row = conn.execute('SELECT cost_projection AS projection FROM account_books WHERE account_id=?',
                       (account_id,)).fetchone()
    revisions = cycle_store.current_all(conn, account_id)
    positions = {}
    for cycle in json.loads(row['projection'])['cycles']:
        if cycle['exit_date'] is not None or (code is not None and cycle['code'] != code):
            continue
        revision = revisions.get(cycle['cycle_id'])
        theses = revision['snapshot']['theses'] if revision else []
        positions[cycle['code']] = {
            **{k: cycle[k] for k in ('cycle_id', 'name', 'shares', 'cost_price', 'buy_date')},
            'revision_version': revision['version'] if revision else None,
            'revision_at': revision['recorded_at'] if revision else None,
            'theses': [{k: item[k] for k in ('version', 'l1', 'l2', 'created_at')}
                       for item in theses if item['status'] == 'active'],
        }
    return positions


def _saved_quotes(captured, close):
    """This holding's saved prices as (time, price, day change, source); a close alone carries only its date."""
    quote = (captured or {}).get('quote') or {}
    if quote.get('price') is not None and quote.get('quote_date') and (captured or {}).get('market_value', 0) is not None:
        yield (f"{quote['quote_date']}T{quote['quote_time']}+08:00", Decimal(str(quote['price'])),
               quote.get('daily_change_pct'), 'evaluation')
    if close['last_close'] is not None and close['last_close_date']:
        yield close['last_close_date'], Decimal(str(close['last_close'])), None, 'scan_close'


def valuations(conn, account_id, evaluation, history, *, evaluation_current) -> tuple[dict, dict]:
    """The ledger's holdings at saved prices, with the account totals they add up to.

    An applicable evaluation is the only price source, so its stops and these figures share one quote. Once the
    ledger has moved on, each holding takes its newest saved price, dated, against today's shares and cost; a
    price older than a dividend or split of that company is no longer comparable and is left out.
    """
    book = conn.execute('SELECT projection, cost_projection FROM account_books WHERE account_id=?', (account_id,)).fetchone()
    cash = Decimal(json.loads(book['projection'])['cash'])
    captured = {}
    if evaluation:
        captured = {h['code']: h for h in evaluation.monitoring['holdings']}
        # The engine lists companies only; the benchmark fund it valued beside them stays in the frozen input.
        if fund := (evaluation['input'].get('valuation_quotes') or {}).get(BENCHMARK):
            captured[BENCHMARK] = {'quote': fund | {'daily_change_pct': _change(fund['price'], fund['previous_close'])}}
    actions = {}
    for row in position_store.active_journal(conn, account_id):
        event = json.loads(row['event'])
        if event['kind'] in ('adjustment', 'dividend'):
            actions.setdefault(event['code'], []).append(research_queries.aware_shanghai(event['occurred_at']).date())
    lines, priced = {}, []
    for cycle in json.loads(book['cost_projection'])['cycles']:
        if cycle['exit_date'] is not None:
            continue
        code, shares = cycle['code'], cycle['shares']
        quotes = list(_saved_quotes(captured.get(code), history.close(code)))
        if evaluation_current:
            quotes = [q for q in quotes if q[3] == 'evaluation']
        else:
            quotes = [q for q in quotes if not any(date.fromisoformat(q[0][:10]) < day for day in actions.get(code, ()))]
        # A date alone is that session's close, so an intraday quote of the same day is older.
        as_of, price, change, origin = max(quotes, key=lambda q: q[0] if len(q[0]) > 10 else f'{q[0]}T15:00:00+08:00',
                                           default=(None, None, None, None))
        value = price * shares if price is not None else None
        if value is not None:
            priced.append((code, value, as_of))
        basis = Decimal(str(cycle['cost_price'])) * shares if cycle['cost_price'] else None
        gain = value - basis if value is not None and basis is not None else None
        lines[code] = dict(price=price, as_of=as_of, source=origin, daily_change_pct=change, market_value=value,
                           gain=gain, gain_pct=float(gain / basis * 100) if gain is not None else None)
    if evaluation_current:
        figures = account_figures(evaluation.monitoring['account'])
    else:
        # Stop risk needs the evaluation's lines and policy, so it waits for the next one.
        if len(priced) == len(lines):
            fund = sum((value for code, value, _ in priced if code == BENCHMARK), Decimal(0))
            stocks = sum((value for code, value, _ in priced if code != BENCHMARK), Decimal(0))
            figures = _figures(cash + stocks + fund, cash, stocks, fund, priced_at=min((as_of for *_, as_of in priced), default=None))
        else:
            figures = _figures(None, cash, None, None, priced_at=None)
    total = figures['total_assets']
    for line in lines.values():
        line['weight_pct'] = _share(line['market_value'], total)
    return lines, figures


def _change(price, previous):
    return float((Decimal(str(price)) / Decimal(str(previous)) - 1) * 100) if previous else None


def _share(part, total):
    if part is None or total is None or Decimal(str(total)) <= 0:
        return None
    return float(Decimal(str(part)) / Decimal(str(total)) * 100)


def _figures(total, cash, stocks, fund, *, priced_at, stop_risk=None, stop_risk_pct=None, stop_risk_limit_pct=None):
    return dict(total_assets=total, cash=cash, cash_pct=_share(cash, total), stock_value=stocks,
                stock_pct=_share(stocks, total), fund_value=fund, fund_pct=_share(fund, total), stop_risk=stop_risk, stop_risk_pct=stop_risk_pct,
                stop_risk_limit_pct=stop_risk_limit_pct, priced_at=priced_at)


def account_figures(account):
    """The evaluation's own valuation of the account; None where it could not value it."""
    # Evaluations saved before the ledger valued cash carry neither ledger_cash nor always a risk policy.
    total, cash, stocks = account['portfolio_value'], account.get('ledger_cash'), account.get('stock_market_value')
    # Total assets cover the benchmark fund, which the engine keeps out of the stock figure.
    fund = None
    if account.get('benchmark_sleeve_shares') and None not in (total, cash):
        fund = Decimal(str(total)) - Decimal(str(cash)) - Decimal(str(stocks or 0))
    return _figures(total, cash, stocks, fund,
                    priced_at=account['portfolio_value_as_of'], stop_risk=account.get('total_stop_risk'),
                    stop_risk_pct=account['total_stop_risk_pct'],
                    stop_risk_limit_pct=(account.get('risk_policy') or {}).get('max_portfolio_risk_pct'))


def account_context(conn, source):
    account_id = source['account_id']
    stamp = conn.execute("""
        SELECT max(stamp) FROM (
            SELECT created_at AS stamp FROM account_books WHERE account_id=?1
            UNION ALL SELECT created_at FROM account_batches WHERE account_id=?1 AND status='posted'
            UNION ALL SELECT created_at FROM account_observations WHERE account_id=?1)
    """, (account_id,)).fetchone()[0]
    return dict(account_id=account_id, version=source['account_version'], source_updated_at=stamp)


def _latest_asset(conn, account_id):
    rows = conn.execute("""
        SELECT 'account_batch' AS source,id AS record_id,created_at AS recorded_at,
               request ->> '$.snapshot.total_assets' AS portfolio_value,
               request ->> '$.snapshot.portfolio_value_as_of' AS portfolio_value_as_of
        FROM account_batches WHERE account_id=?1 AND status='posted'
        UNION ALL
        SELECT 'account_observation',id,created_at,observation ->> '$.total_assets',
               observation ->> '$.portfolio_value_as_of' FROM account_observations WHERE account_id=?1
    """, (account_id,))
    latest = {}
    for row in rows:
        if row['portfolio_value'] is not None:
            key = datetime.fromisoformat(row['recorded_at']), row['record_id']
            if row['source'] not in latest or key > latest[row['source']][0]:
                latest[row['source']] = (key, row)
    if latest:
        stamp = max(key[0] for key, _ in latest.values())
        tied = [row for key, row in latest.values() if key[0] == stamp]
        if len({Decimal(str(r['portfolio_value'])) for r in tied}) > 1:
            raise state.PolicyError('同一记录时点的资产观察与入账快照金额冲突')
        return min(tied, key=lambda r: r['source'])
    return None


def _weight(position, close, asset) -> dict:
    """Freeze a weight only from a stored close and a verified total-asset record; never estimate one."""
    frozen = {'close': close['last_close'], 'close_date': close['last_close_date'],
              'total_assets': asset['portfolio_value'] if asset else None,
              'total_assets_as_of': asset['portfolio_value_as_of'] if asset else None,
              'total_assets_source': {k: asset[k] for k in ('source', 'record_id', 'recorded_at')} if asset else None,
              'weight_pct': None}
    if close['last_close'] is None:
        return frozen | {'reason': '没有已保存的收盘价'}
    if asset is None:
        return frozen | {'reason': '没有已核实的账户总资产记录'}
    if asset['portfolio_value_as_of'] is None:
        # Record time is when the figure was saved, not when it was true.
        return frozen | {'reason': '账户总资产记录缺少估值时点，无法核对分母时间'}
    try:
        total = Decimal(str(asset['portfolio_value']))
        value = Decimal(str(position['shares'])) * Decimal(str(close['last_close']))
    except (InvalidOperation, TypeError, ValueError):
        return frozen | {'reason': '股数、收盘价或总资产不是有效数值'}
    if total <= 0:
        return frozen | {'reason': '已核实总资产不为正'}
    return frozen | {'weight_pct': float(round(value / total * 100, 2))}


def _monitor(saved, cycle_id) -> dict | None:
    if saved is None:
        return None
    captured = next((h for h in saved['result']['holdings'] if h['cycle_id'] == cycle_id), None)
    return captured and {'evaluation_id': saved['id'], 'as_of': saved['result']['as_of'],
                         'stop_risk_pct': captured['stop_risk_pct']}


def freeze(conn: sqlite3.Connection, code: str, *, frozen_at: str) -> dict:
    """Project the accepted position from stored records. Both held and unheld require a verified ledger binding."""
    code = stock_codes.normalize_key(code)
    snapshot = {'code': code, 'frozen_at': frozen_at}
    try:
        current = account_view.verified_current(conn, gap_code=code)
    except state.PolicyError as exc:
        return snapshot | {'status': 'unverified', 'reason': str(exc)}
    source = current['source']
    account = account_context(conn, source)
    snapshot |= {'account': account, 'policy_gaps': current['policy_gaps']}
    if code not in current['codes']:
        return snapshot | {'status': 'unheld'}
    position = positions(conn, source, code).get(code)
    if position is None:
        return snapshot | {'status': 'unverified', 'reason': '账本显示在仓，但持仓周期投影缺少该公司'}
    try:
        held_days = (datetime.fromisoformat(frozen_at).date() - date.fromisoformat(str(position['buy_date'])[:10])).days
    except (TypeError, ValueError):
        held_days = None
    gaps = [] if position['theses'] else ['本次持仓周期缺少在仓论点']
    try:
        monitor = _monitor(account_view.current_monitor(conn, watermarks=source), position['cycle_id'])
    except state.PolicyError as exc:
        monitor, gaps = None, gaps + [str(exc)]
    if monitor is None:
        gaps.append('本次持仓周期暂无可引用的监控评估')
    close = research_queries.closing_prices(conn, codes=[code]).get(code) or {'last_close': None, 'last_close_date': None}
    try:
        asset = _latest_asset(conn, account['account_id'])
    except state.PolicyError as exc:
        return snapshot | {'status': 'unverified', 'reason': str(exc)}
    weight = _weight(position, close, asset)
    if weight['weight_pct'] is None:
        gaps.append(f"仓位权重缺失：{weight['reason']}")
    return snapshot | {
        'status': 'held',
        'position': {k: position[k] for k in ('cycle_id', 'name', 'shares', 'cost_price', 'buy_date')}
                    | {'holding_days': held_days, 'revision_version': position['revision_version'], 'theses': position['theses']},
        'monitor': monitor, 'weight': weight, 'gaps': gaps}
