"""Ledger-backed policy capture, deterministic evaluations and immutable receipts."""
from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
import json
import logging
import os
from pathlib import Path
import sqlite3
from threading import Thread
from time import monotonic
from typing import Annotated, Literal

from pydantic import Field

from a_share_research import db, gate, research_queries
from a_share_research.account import LedgerError
from a_share_research.account import cycle_store, ledger, position_store
from a_share_research.account.cycle_models import CycleBaselineInitRequest, CyclePolicyBaseline
from a_share_research.account.positions import Cycle, PositiveId
from a_share_research.account.reconciliation import Code, Event, Money, Value, money
from a_share_research.policy import account_view, domain, models, monitor_engine as engine, registry
from a_share_research.policy.account_view import account_watermarks as watermarks
from a_share_research.policy.portfolio_scenario import compare
from a_share_research.policy.position_size import size
from a_share_research.policy.framework_catalog import VALUATION_PERCENTILES
from a_share_research.policy.monitor_engine import Capture

log = logging.getLogger(__name__)
CAPTURE_TIMEOUT = 25
# Well inside CAPTURE_TIMEOUT: a slow valuation history must not cost the stop-loss check.
PERCENTILE_TIMEOUT = 8
PAYOUT_TIMEOUT = 5


def _active(conn, expected_id=None):
    return account_view.effective_policy(conn, expected_id=expected_id)


def initialize_cycle_baseline(conn, principal, account_id: str, cycle_id: str,
                              request: CycleBaselineInitRequest) -> dict:
    request = CycleBaselineInitRequest.model_validate(request)
    with db.transaction(conn):
        registry.authorize(conn, principal)
        account_id = cycle_store.account_key(account_id)
        binding = ledger.bound_account(conn)
        _, manifest = _active(conn)
        parameters = manifest['parameters']
        if account_id != binding['account_id'] or binding['account_scope'] != parameters['account_scope']:
            raise registry.PolicyError('周期与生效政策的绑定账户范围不一致')
        framework = domain.FRAMEWORK_ALIASES.get(request.framework)
        if framework is None:
            raise registry.PolicyError('须选择已登记的 A/B/C/D/E/F 框架', 422)
        # v4 identities bind owner parameters. Framework coefficients are versioned with the running rules.
        baseline = CyclePolicyBaseline(policy_identity=manifest['identity'], framework=framework,
                                       framework_confident=request.framework_confident,
                                       stop_loss_pct=domain.get_stop_loss_pct(framework),
                                       main_entry_ratio=money(parameters.get('main_entry_ratio') or '0.5'))
        code, = conn.execute("SELECT c.value ->> '$.code' FROM account_books b,"
                             " json_each(b.cost_projection, '$.cycles') c WHERE b.account_id=?"
                             " AND c.value ->> '$.cycle_id'=?", (account_id, cycle_id)).fetchone() or (None,)
        if code == domain.BENCHMARK:
            raise registry.PolicyError('基准仓无需股票周期政策框架', 422)
        return cycle_store.initialize_baseline(conn, account_id, cycle_id, baseline, request.evidence_hashes,
                                               expected_account_version=request.expected_account_version,
                                               expected_version=request.expected_version, actor_key_id=principal.key_id)


def register_new_baselines(conn, principal, account_id: str, receipt_id: int, industry_cache: Path) -> dict:
    """Give each stock cycle opened by a ledger buy its industry framework, so a posting leaves no holding without
    stop lines. An unknown industry stays pending: a baseline can never be overwritten. The posting already
    committed, so a failure here leaves the gap and never reports the posting as failed."""
    from a_share_research import market

    def opened():
        return [f for f in cycle_facts(conn, account_id)
                if f.cycle.exit_date is None and f.cycle.code != domain.BENCHMARK and f.events
                and f.events[0].before_shares == 0 and f.events[0].event.kind == 'buy']

    account_id = cycle_store.account_key(account_id)
    reported, pending = set(), []
    try:
        industries = market.read_industry_map(industry_cache, refresh=True).value or {}
        for facts in opened():
            cycle = facts.cycle
            batch_id, evidence_hashes = conn.execute(
                "SELECT b.id, b.request ->> '$.evidence_hashes' FROM account_journal j"
                " JOIN account_batches b ON b.id=j.batch_id WHERE j.account_id=? AND j.business_id=?",
                (account_id, facts.events[0].business_id)).fetchone()
            if facts.analysis.policy_baseline is None:
                framework, confident = domain.infer_framework(industries.get(cycle.code))
                if not confident:
                    pending.append(cycle.code)
                    continue
                version, = conn.execute('SELECT version FROM account_books WHERE account_id=?', (account_id,)).fetchone()
                try:
                    initialize_cycle_baseline(conn, principal, account_id, cycle.cycle_id, CycleBaselineInitRequest(
                        expected_account_version=version, evidence_hashes=json.loads(evidence_hashes),
                        framework=framework, framework_confident=True))
                except (registry.PolicyError, LedgerError, sqlite3.Error) as exc:
                    log.error('Framework registration failed (%s)', type(exc).__name__)
                    pending.append(cycle.code)
                    continue
            elif batch_id != receipt_id:
                continue
            reported.add(cycle.cycle_id)
        frameworks = []
        for facts in opened():
            if facts.cycle.cycle_id in reported:
                risk_basis = engine.cycle_risk_basis(facts)
                frameworks.append({'code': facts.cycle.code, 'framework': facts.analysis.policy_baseline.framework,
                                   'stop_lines': [str(risk_basis.stop_loss_15), str(risk_basis.stop_loss_20)]})
    except (registry.PolicyError, LedgerError, sqlite3.Error, ValueError) as exc:
        log.error('Framework registration unavailable (%s)', type(exc).__name__)
        return {}
    return {key: value for key, value in (('frameworks', frameworks), ('framework_pending', pending)) if value}


def cycle_facts(conn, account_id: str) -> list[engine.CycleFacts]:
    """Join each replay step to its active financial event and optional per-share distribution."""
    row = conn.execute('SELECT cost_projection FROM account_books WHERE account_id=?', (account_id,)).fetchone()
    if row is None or row[0] is None:
        raise registry.PolicyError('尚未建立账户成本期初')
    projection = json.loads(row[0])
    active = position_store.active_journal(conn, account_id)
    dividends = position_store.batch_context(account_id, position_store.active_batch_requests(conn, active),
                                             'position_distributions')
    events = {r['business_id']: Event.model_validate_json(r['event']) for r in active}
    by_cycle = defaultdict(list)
    distributions = defaultdict(dict)
    for step in projection['events']:
        key, cycle_id = step['business_id'], step['cycle_id']
        by_cycle[cycle_id].append(engine.CycleEvent(business_id=key, event=events[key],
                                                     before_shares=step['before_shares'], before_cost=step['before_cost']))
        if key in dividends:
            distributions[cycle_id][key] = dividends[key]
    analyses = cycle_store.current_all(conn, account_id)
    facts = []
    for raw in projection['cycles']:
        cycle = Cycle.model_validate(raw)
        cid = cycle.cycle_id
        record = analyses.get(cid)
        steps = by_cycle[cid]
        facts.append(engine.CycleFacts(cycle=cycle, analysis=record['snapshot'] if record else {},
                                       events=steps, position_distributions=distributions[cid]))
    return facts


def _read_capture(conn, source, parameters, action, request) -> Capture:
    account = ledger.verified_bound_account(conn)
    if account != source['account_id'] or parameters['account_scope'] != source['account_scope']:
        raise registry.PolicyError('生效政策的账户范围与账本绑定不一致')
    cash, = conn.execute("SELECT projection ->> '$.cash' FROM account_books WHERE account_id=?", (account,)).fetchone()
    cycles = cycle_facts(conn, account)
    cards = None
    if action == 'monitor':
        codes = [f.cycle.code for f in cycles if f.cycle.exit_date is None and f.cycle.code != domain.BENCHMARK]
        try:
            cards = research_queries.monitor_cards(conn, codes)
        except (ValueError, TypeError, KeyError, sqlite3.Error) as exc:
            log.warning('Research cards unavailable (%s)', type(exc).__name__)
            cards = dict(status='unavailable', reason='论点卡读取失败')
    now = datetime.fromisoformat(db.now())
    return Capture(risk_policy=parameters, account_scope=source['account_scope'], ledger_cash=cash,
                   cycles=cycles, research_result=cards, previous_state=request.get('previous_state'),
                   now=now, quote_day=now.date())


def _history(code: str) -> engine.DividendHistory:
    from a_share_research.core.providers.tushare_financials import TushareDividendProvider
    from a_share_research.market import frame_records

    try:
        result = TushareDividendProvider().fetch_dividend_history(code)
        rows = frame_records(result.value) if result.value is not None else None
        return engine.DividendHistory(rows=rows, status=result.status, source=result.source,
                                      fetched_at=result.fetched_at, source_as_of=result.source_as_of,
                                      error_code=result.error_code)
    except Exception as exc:
        log.warning('%s dividend capture failed (%s)', code, type(exc).__name__)
        return engine.DividendHistory(rows=None, status='failed', source='tushare.dividend',
                                      fetched_at=datetime.now(db.SHANGHAI), error_code='UNKNOWN_ERROR',
                                      error_type=type(exc).__name__)


def _histories(codes: list[str]) -> dict[str, engine.DividendHistory]:
    """A slow payout source leaves those holdings unchecked; it must not cost the evaluation."""
    pool = ThreadPoolExecutor(max_workers=min(8, len(codes)))
    jobs = {code: pool.submit(_history, code) for code in codes}
    done, _ = wait(jobs.values(), timeout=PAYOUT_TIMEOUT)
    pool.shutdown(wait=False, cancel_futures=True)
    return {code: job.result() for code, job in jobs.items() if job in done}


def _percentile(code: str, metric: models.ValuationMetric, years: int, day: date) -> models.ValuationPercentile:
    from a_share_research import sources

    try:
        found = sources.valuation_percentile(code, metric, years, end=day)
    except sources.SourceError as exc:
        return models.ValuationPercentile(status='unavailable', metric=metric, window_years=years, reason=str(exc))
    except Exception as exc:
        log.warning('%s valuation percentile failed (%s)', code, type(exc).__name__)
        return models.ValuationPercentile(status='unavailable', metric=metric, window_years=years, reason='估值历史读取失败')
    return models.ValuationPercentile(status='ready', metric=metric, window_years=years, **found)


def _percentiles(stocks, industries: dict, day: date) -> dict[str, models.ValuationPercentile]:
    wanted = {}
    for facts in stocks:
        code = facts.cycle.code
        if rule := VALUATION_PERCENTILES.get(engine.holding_valuation_framework(facts, industries.get(code))):
            wanted[code] = rule[:2]
    if not wanted:
        return {}
    pool = ThreadPoolExecutor(max_workers=min(8, len(wanted)))
    jobs = {code: pool.submit(_percentile, code, *rule, day) for code, rule in wanted.items()}
    done, _ = wait(jobs.values(), timeout=PERCENTILE_TIMEOUT)
    pool.shutdown(wait=False, cancel_futures=True)
    return {code: job.result() if job in done else models.ValuationPercentile(
        status='unavailable', metric=wanted[code][0], window_years=wanted[code][1], reason='估值历史读取超时')
        for code, job in jobs.items()}


def _collect(capture: Capture, action: str, database: Path) -> Capture:
    from a_share_research import market

    open_cycles = [f for f in capture.cycles if f.cycle.exit_date is None]
    stocks = [f for f in open_cycles if f.cycle.code != domain.BENCHMARK]
    codes = sorted({f.cycle.code for f in stocks})
    if action == 'monitor':
        from a_share_research.industry import industry_cache_path

        all_codes = sorted({f.cycle.code for f in open_cycles})
        if all_codes:
            capture.quote_day = date.fromisoformat(market.quote_session(capture.now))
            quotes, industries = market.fetch_monitor_price_quotes(
                all_codes, industry_cache_path(database.parent), quote_day=capture.quote_day.isoformat(),
                refresh_industry=True)
            capture.valuation_quotes = {}
            halted = market.session_halts(capture.quote_day.strftime('%Y%m%d')) or set()
            for code in all_codes:
                valued = market.holding_quote(code, quotes[code], capture.now, capture.quote_day.isoformat(),
                                              halted_today=code in halted)
                if code in halted and quotes[code] is not None and valued is not None:
                    quotes[code] = valued
                capture.valuation_quotes[code] = (domain.PriceQuote.model_validate(valued, from_attributes=True)
                                                  if valued is not None else None)
            if industries is not None:
                values = None if industries.value is None else {code: industries.value[code] for code in codes
                                                                if code in industries.value}
                capture.industry_result = replace(industries, value=values, error_message=None)
            found = capture.industry_result.value if capture.industry_result else None
            capture.valuation_percentiles = _percentiles(stocks, found or {}, capture.now.date())
        else:
            quotes = {}
        if codes:
            capture.histories = _histories(codes)
    else:
        if action == 'stop_alert' and not domain.is_a_share_trading_hours(capture.now):
            return capture
        quotes = market.fetch_current_price_quotes(codes) if codes else {}
        if action == 'holdings_check':
            review = []
            for facts in stocks:
                code = facts.cycle.code
                quote = quotes.get(code)
                stop = engine.cycle_risk_basis(facts).stop_loss_20
                deferred = any(a.reason_code == 'price_stop2_liquidity_defer' and a.status != 'resolved'
                               for a in facts.analysis.alerts)
                if deferred or (quote and quote.quote_date == capture.now.date().isoformat()
                                and stop is not None and Decimal(str(quote.price)) <= stop):
                    review.append(code)
            if review:
                quotes, capture.market_snapshot = market.fetch_stop_review(review, quotes, capture.now)
    capture.quotes = {code: domain.PriceQuote.model_validate(q, from_attributes=True) if q is not None else None
                      for code, q in quotes.items()}
    return capture


def _bounded_collect(capture, action, database, deadline):
    """Provider timeouts bound the worker lifetime; a timed-out capture never obtains a write connection."""
    from concurrent.futures import Future, TimeoutError

    future = Future()

    def collect():
        try:
            future.set_result(_collect(capture, action, database))
        except BaseException as exc:
            future.set_exception(exc)

    Thread(target=collect, name=f'policy-{action}', daemon=True).start()
    try:
        return future.result(timeout=max(0, deadline - monotonic()))
    except TimeoutError:
        raise registry.PolicyError('政策行情采集超时，可按同一请求编号重试', 504) from None
    except (ValueError, KeyError, RuntimeError, OSError, TypeError) as exc:
        log.warning('%s capture failed (%s)', action, type(exc).__name__)
        raise registry.PolicyError('行情输入采集失败，请核对账户范围与行情来源', 503) from None


def _calculate(action, capture):
    if action == 'stop_alert':
        return engine.evaluate_stop_alert(capture.cycles, capture.quotes, now=capture.now,
                                          previous_state=capture.previous_state)
    if action == 'holdings_check':
        return engine.evaluate_holdings_check(capture.cycles, capture.quotes, now=capture.now,
                                              market_snapshot=capture.market_snapshot)
    inputs = {name: getattr(capture, name) for name in (
        'ledger_cash', 'risk_policy', 'account_scope', 'now', 'quote_day', 'industry_result', 'research_result', 'valuation_quotes',
        'valuation_percentiles')}
    snapshot = engine.evaluate_monitor(capture.cycles, capture.quotes, **inputs)
    dividends = engine.check_unrecorded_dividends(capture.cycles, capture.histories, today=capture.now.date())
    return snapshot.model_copy(update={'dividends': dividends})


def _existing(conn, principal, request_id, request):
    registry.authorize(conn, principal)
    row = conn.execute('SELECT * FROM policy_evaluations WHERE created_by=? AND request_id=?',
                       (principal.key_id, request_id)).fetchone()
    if row is None:
        return None
    saved = registry._evaluation(row)
    if saved['capture_context']['request'] != request:
        raise registry.PolicyError('request_id 已用于不同的评估请求')
    return saved


def _save(conn, principal, request_id, request, manifest, source, mode, bundle, result):
    stamp = db.now()
    context = dict(request=request, source=source, mode=mode, code_commit=os.environ.get('GIT_COMMIT') or None)
    cursor = conn.execute('''
        INSERT INTO policy_evaluations(identity,activation_id,created_at,created_by,request_id,input,result,capture_context)
        VALUES(?,?,?,?,?,?,?,?) RETURNING *
    ''', (manifest['identity'], request['expected_activation_id'], stamp, principal.key_id, request_id,
          gate.canonical(bundle), gate.canonical(result.model_dump(mode='json')), gate.canonical(context)))
    return registry._evaluation(cursor.fetchone())


def _request(action, expected_activation_id, **fields):
    if type(expected_activation_id) is not int or expected_activation_id <= 0:
        raise registry.PolicyError('expected_activation_id 须为当前生效指针编号', 422)
    return dict(action=f'policy.{action}', expected_activation_id=expected_activation_id, **fields)


def _evaluate(conn, principal, database, request_id, expected_id, action, should_save=None, **fields):
    request = _request(action, expected_id, **fields)
    request_id = registry._text(request_id, 'request_id')
    deadline = monotonic() + CAPTURE_TIMEOUT
    for _ in range(2):
        with db.transaction(conn, immediate=False):
            if saved := _existing(conn, principal, request_id, request):
                return saved
            _, manifest = _active(conn, expected_id)
            source = watermarks(conn)
            if source is None:
                raise registry.PolicyError('当前账本尚未绑定')
            capture = _read_capture(conn, source, manifest['parameters'], action, request)
        capture = _bounded_collect(capture, action, Path(database), deadline)
        result = _calculate(action, capture)
        bundle = capture.model_dump(mode='json')
        if len(gate.canonical(bundle).encode('utf-8')) > 8 * 1024 * 1024:
            raise registry.PolicyError('政策输入包过大，未保存评估', 503)
        with db.transaction(conn):
            if saved := _existing(conn, principal, request_id, request):
                return saved
            _active(conn, expected_id)
            if watermarks(conn) != source:
                continue
            if action == 'stop_alert' and (
                result.status != 'alerts'
                or (should_save is not None
                    and not should_save(conn, source['account_id'], bundle, result.model_dump(mode='json')))
            ):
                # Quiet or fully acknowledged five-minute checks carry nothing worth freezing.
                return dict(id=None, input=bundle, result=result.model_dump(mode='json'))
            if action == 'monitor':
                for cycle_id, checked_day in result.dividends.checked_through.items():
                    cycle_store.advance_dividend_watermark(conn, source['account_id'], cycle_id, checked_day,
                                                          expected_version=None, actor_key_id=principal.key_id)
            return _save(conn, principal, request_id, request, manifest, source, f'service_{action}_capture',
                         bundle, result)
    raise registry.PolicyError('采集期间账户或分析版本持续变化，请按原请求编号重试')


def evaluate_monitor(conn, principal, database, request_id, expected_activation_id):
    return _evaluate(conn, principal, database, request_id, expected_activation_id, 'monitor')


def evaluate_holdings_check(conn, principal, database, request_id, expected_activation_id):
    return _evaluate(conn, principal, database, request_id, expected_activation_id, 'holdings_check')


def evaluate_stop_alert(conn, principal, database, request_id, expected_activation_id, previous_state, should_save=None):
    state = models.StopState.model_validate(previous_state).model_dump(mode='json')
    return _evaluate(conn, principal, database, request_id, expected_activation_id, 'stop_alert',
                     should_save=should_save, previous_state=state)


class PositionProposal(Value):
    code: Code
    price: Annotated[Money, Field(gt=0)]
    framework: Annotated[Literal['A', 'B', 'C', 'D', 'E', 'F'] | None, Field(
        description='已有持仓省略，沿用建仓时冻结的框架；新开仓必填')] = None
    cash: Annotated[Money, Field(ge=0)] | None = None


class ScenarioProposal(Value):
    sales: Annotated[dict[Code, PositiveId], Field(min_length=1)]
    fees: Annotated[Money, Field(ge=0)]
    cash: Annotated[Money, Field(ge=0)] | None = None


class PositionResult(Value):
    status: Literal['ready', 'unavailable']
    sizing: dict | None = None
    error: str | None = None


class ScenarioResult(Value):
    status: Literal['ready', 'unavailable']
    scenario: dict | None = None
    error: str | None = None


def _derived(conn, principal, request_id, expected_id, parent_id, proposal):
    if type(parent_id) is not int or parent_id < 1:
        raise registry.PolicyError('monitor_evaluation_id 须为监控评估编号', 422)
    position = isinstance(proposal, PositionProposal)
    action = 'position_size' if position else 'portfolio_scenario'
    request_id = registry._text(request_id, 'request_id')
    request = _request(action, expected_id, monitor_evaluation_id=parent_id, proposal=proposal.model_dump(mode='json'))
    with db.transaction(conn):
        if saved := _existing(conn, principal, request_id, request):
            return saved
        activation, manifest = _active(conn, expected_id)
        parent = registry.evaluation(conn, principal, parent_id)
        source = parent['capture_context']['source']
        if (not account_view.is_current_monitor(parent, watermarks=watermarks(conn), activation=activation)
                or parent['input'].get('risk_policy') != manifest['parameters']):
            raise registry.PolicyError('请先取得当前账本与生效政策的监控回执')
        snapshot = parent.snapshot
        bundle = dict(risk_policy=manifest['parameters'], monitor_evaluation=dict(id=parent_id),
                      proposal=request['proposal'])
        try:
            if position:
                result = PositionResult(status='ready', sizing=size(snapshot, **proposal.model_dump()))
            else:
                result = ScenarioResult(status='ready', scenario=compare(snapshot, **proposal.model_dump()))
        except (ValueError, OverflowError) as exc:
            result = (PositionResult if position else ScenarioResult)(status='unavailable', error=str(exc))
        return _save(conn, principal, request_id, request, manifest, source, f'derived_{action}', bundle, result)


def position_size(conn, principal, database, request_id, expected_activation_id, monitor_evaluation_id, proposal):
    return _derived(conn, principal, request_id, expected_activation_id, monitor_evaluation_id,
                    PositionProposal.model_validate(proposal))


def portfolio_scenario(conn, principal, database, request_id, expected_activation_id, monitor_evaluation_id, proposal):
    return _derived(conn, principal, request_id, expected_activation_id, monitor_evaluation_id,
                    ScenarioProposal.model_validate(proposal))
