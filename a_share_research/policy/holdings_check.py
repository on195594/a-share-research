"""Capture and replay holding stops and P3 liquidity reviews."""
import json
import re

from pydantic import BaseModel, ConfigDict

from a_share_research.policy import evaluation, monitor
from a_share_research.policy.v0 import domain, risk_gates
from a_share_research.policy.v0.market_quotes import PriceQuote


def calculate(holdings, defers, quotes, market_snapshot, now) -> dict:
    lines = []
    def emit(value=''):
        lines.append(value)
    if not holdings:
        return dict(status="no_holdings", exit_code=0, stdout="暂无持仓\n", stderr="", checks=[])

    today_str = now.strftime("%Y-%m-%d")

    emit(f"\n{'─' * 72}")
    emit(f"  持仓止损检查  现价查询时间: {now.strftime('%Y-%m-%d %H:%M')}")
    emit(f"{'─' * 72}")

    existing_defers = {}
    for holding_id, evidence, review_due in defers:
        try:
            parsed = json.loads(evidence) if evidence else {}
        except (TypeError, json.JSONDecodeError):
            parsed = {}
        if isinstance(parsed, dict):
            existing_defers[holding_id] = {
                key: value
                for key, value in {
                    "defer_started_at": parsed.get("defer_started_at"),
                    "review_due": parsed.get("review_due") or review_due,
                    "original_price": parsed.get("original_price"),
                    "original_stop_loss_20": parsed.get("original_stop_loss_20"),
                }.items()
                if value is not None
            }

    checks = []
    alerts = []
    for holding_id, code, name, _cost, sl15, sl20 in holdings:
        label, status, is_alert = domain.evaluate_holding_status(
            code, name, sl15, sl20, quotes.get(code), today_str, now
        )
        quote = quotes.get(code)
        existing_defer = existing_defers.get(holding_id)
        p3 = risk_gates.liquidity_shock_gate(
            {
                "stop_loss_triggered": bool(
                    existing_defer or is_alert and quote and quote.price <= sl20
                ),
                "stop_loss_20": sl20,
                "quote": {
                    "price": quote.price,
                    "source": quote.source,
                    "suspended": quote.suspended,
                    "limit_down_locked": quote.limit_down_locked,
                    "trading_status": quote.trading_status,
                }
                if quote
                else {},
                "market_snapshot": market_snapshot,
                "existing_defer": existing_defer,
                "now": now,
            }
        )
        if p3["status"] in {"deferred", "untradeable", "incomplete"}:
            status = status.replace("建议立即止损", "暂不可执行")
            status += f" | P3:{p3['status']}({p3['reason_code']})"
            is_alert = True
        if is_alert:
            alerts.append((label, status))
        checks.append(dict(holding_id=holding_id, code=code, label=label, status=status, is_alert=is_alert,
                           p3=p3))
        emit(f"  {label:<16} {status}")

    emit()
    if alerts:
        emit(f"  共 {len(alerts)} 项预警，请及时处理：")
        for label, status in alerts:
            emit(f"    {label}: {status}")
    unpriced = sum(1 for _id, code, *_ in holdings if quotes.get(code) is None)
    unverified = sum(
        1
        for _id, code, *_ in holdings
        if (quote := quotes.get(code)) is not None and quote.quote_date != today_str
    )
    if not alerts and (unpriced or unverified):
        parts = []
        if unpriced:
            parts.append(f"{unpriced} 只持仓无实时价格")
        if unverified:
            parts.append(
                f"{unverified} 只无当日有效报价"
                if parts
                else f"{unverified} 只持仓无当日有效报价"
            )
        emit(f"  无预警；{'、'.join(parts)}，未判定止损")
    elif not alerts:
        emit("  无预警，所有持仓价格在止损线之上")
    emit()
    return dict(status="ready", exit_code=0, stdout="\n".join(lines) + "\n", stderr="", checks=checks)


class Bundle(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', allow_inf_nan=False)
    risk_policy: dict
    now: str
    holdings: list[list]
    defers: list[list]
    quotes: dict[str, evaluation.QuoteInput | None]
    market_snapshot: dict | None


def evaluate(bundle: dict, parameters: dict) -> dict:
    parsed, now = evaluation.validate_bundle(bundle, parameters, Bundle, cst=True)
    ids, codes = set(), []
    for row in parsed.holdings:
        if len(row) != 6:
            raise evaluation.EvaluationError('holding must have six fields')
        holding_id, code, name, cost, stop15, stop20 = row
        if type(holding_id) is not int or holding_id <= 0 or holding_id in ids:
            raise evaluation.EvaluationError('holding IDs must be unique positive integers')
        if type(code) is not str or not re.fullmatch(r'[0-9]{6}', code):
            raise evaluation.EvaluationError('holding code must be six ASCII digits')
        if name is not None and type(name) is not str:
            raise evaluation.EvaluationError('holding name must be string or null')
        if any(value is not None and type(value) not in (int, float) for value in (cost, stop15, stop20)):
            raise evaluation.EvaluationError('holding cost and stops must be numbers or null')
        ids.add(holding_id)
        codes.append(code)
    if codes != sorted(codes):
        raise evaluation.EvaluationError('holdings must be ordered by code')
    if set(parsed.quotes) != set(codes):
        raise evaluation.EvaluationError('quotes must exactly match holding codes')
    for row in parsed.defers:
        if (len(row) != 3 or type(row[0]) is not int or row[0] <= 0
                or any(value is not None and type(value) is not str for value in row[1:])):
            raise evaluation.EvaluationError('defer requires positive holding ID and nullable evidence/review strings')
    if not codes and parsed.market_snapshot is not None:
        raise evaluation.EvaluationError('empty holdings require no market snapshot')
    quotes = {code: None if value is None else PriceQuote(**value.model_dump()) for code, value in parsed.quotes.items()}
    try:
        result = calculate(parsed.holdings, parsed.defers, quotes, parsed.market_snapshot, now)
    except TypeError:
        raise evaluation.EvaluationError('holding inputs cannot be evaluated by the legacy calculation') from None
    evaluation._json(result, 'holdings check result')
    return result


def collect(parameters: dict, *, source: dict | None = None,
            verify_evidence: bool = True) -> dict:
    from a_share_research.policy import capture
    from a_share_research.policy.v0 import db, market_quotes
    with capture.ledger_session(parameters, source, verify_evidence=verify_evidence) as (now, _):
        with db.read_only_db_session() as conn, conn:
            if not conn.in_transaction:
                conn.execute('BEGIN DEFERRED')
            holdings = conn.execute('SELECT id,code,name,cost_price,stop_loss_15,stop_loss_20 '
                                    'FROM holdings WHERE exit_date IS NULL ORDER BY code').fetchall()
            defers = conn.execute("SELECT holding_id,evidence,review_due FROM holding_alerts "
                                 "WHERE reason_code='price_stop2_liquidity_defer' AND status!='resolved'").fetchall()
        quotes, market_snapshot = {}, None
        if holdings:
            codes = [row[1] for row in holdings]
            quotes = market_quotes.fetch_current_price_quotes(codes)
            # The v0 provider currently returns None. Retain that absence, never invent a market count.
            market_snapshot = market_quotes.fetch_market_limit_down_snapshot()
        return evaluation.pack(dict(risk_policy=parameters, now=now, holdings=[list(row) for row in holdings],
                                    defers=[list(row) for row in defers], quotes=quotes,
                                    market_snapshot=market_snapshot))


def run(conn, principal, database, request_id: str, expected_activation_id: int) -> dict:
    request = monitor._request(expected_activation_id) | dict(action='policy.holdings_check')
    def collect_inputs(database, parameters, source):
        return monitor._capture(database, 'a_share_research.policy.holdings_check',
                                dict(parameters=parameters, source=source, verify_evidence=False))
    return monitor._run(conn, principal, database, request_id, request, collect_inputs,
                        evaluate, context_version=8)


def main() -> int:
    return monitor.collector_main('holdings check', collect)


if __name__ == '__main__':
    raise SystemExit(main())
