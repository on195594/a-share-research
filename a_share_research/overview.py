"""Compact read models shared by authenticated owner and assistant entry points."""
from collections import Counter, defaultdict
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import json
import sqlite3
from typing import get_args

from a_share_research import (
    capital_execution, capital_recommendations, companies, db, holdings_context, reading, ready_set, report,
    research_queries, stance, stop_acknowledgements,
)
from a_share_research.core import stock_codes
from a_share_research.account import cycle_store, ledger
from a_share_research.account.reconciliation import money
from a_share_research.evidence import safe_url
from a_share_research.policy import account_view, models, registry as policies, research_cards, risk


def bound_scope(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT account_scope FROM account_books WHERE is_bound=1").fetchone()
    return row[0] if row else None


def _capital_names(conn, account_id, refs):
    names = ledger.holding_names(conn, account_id)
    refs_json = json.dumps(refs)
    candidates = conn.execute("""
        SELECT c.value ->> '$.code', c.value ->> '$.name'
        FROM json_each(?, '$.screening_batch_ids') ref JOIN batches b ON b.id=ref.value,
             json_each(b.groups) pool, json_each(pool.value, '$.candidates') c
    """, (refs_json,))
    names.update((stock_codes.normalize_key(code), name) for code, name in candidates)
    names.update(conn.execute("""
        SELECT company_key,name FROM reports WHERE id IN (
            SELECT value FROM json_each(?1, '$.report_ids') UNION ALL SELECT value FROM json_each(?1, '$.candidate_report_ids'))
    """, (refs_json,)))
    return names


def _policy_notice(conn: sqlite3.Connection, snapshot: dict) -> str | None:
    identity = snapshot.get('identity')
    raw_drawdown = snapshot.get('pool_drawdown')
    if not identity or raw_drawdown is None:
        return None
    try:
        parameters = policies.read_version(conn, identity)['parameters']
    except policies.PolicyError as exc:
        if exc.status == 404:
            return None
        raise research_queries.RequestError(str(exc), exc.status) from exc
    if 'drawdown_halt_amount' not in parameters:
        return None
    drawdown = money(raw_drawdown)
    if risk.drawdown_halted(drawdown, parameters):
        limit = money(parameters['drawdown_halt_amount'])
        return f'已触发回撤停买线（资金池回落 {drawdown:.2f} 元 ≥ {limit:g} 元）：当时政策禁止新增买入，现有持仓不强迫卖出。'
    return None


def _comparable_terms(simulation: dict) -> dict:
    return {k: v for k, v in simulation['checkpoints'].items() if k not in simulation.get('checkpoint_conflicts', {})}


def _compact_recommendation(rec: dict) -> dict:
    """Drop read-only reference blobs while keeping every field that governs action."""
    changes = []
    for change in rec['changes']:
        legs = []
        for leg in change['legs']:
            item = {k: leg[k] for k in ('side', 'code', 'name', 'requested_shares', 'executed_shares', 'status')
                    if k in leg}
            for opt in ('detail', 'filled_shares', 'latest_check'):
                if opt in leg:
                    item[opt] = leg[opt]
            if 'order' in leg and isinstance(leg['order'], dict):
                item['order'] = {k: leg['order'][k] for k in ('limit_price', 'worst_price', 'review_price')
                                 if k in leg['order']}
            legs.append(item)
        changes.append({
            **{k: change[k] for k in ('funding_source', 'destination', 'reason_vs_keep',
                                      'invalidating_evidence', 'valid_until', 'expired') if k in change},
            'legs': legs,
        })
    return {
        **{k: rec[k] for k in ('id', 'close_day', 'created_at', 'decision', 'keep_reason', 'applicability',
                               'cash_after', 'total_stop_risk_pct', 'worst_case', 'policy_notice',
                               'trade_notice', 'superseded_by', 'correction', 'owner_response') if k in rec},
        'changes': changes,
    }


COMPACT_SCORE_ROWS = 20


def _compact_score_row(row: dict) -> dict:
    sim = row['simulation']
    compact_sim = None
    if sim is not None:
        compact_sim = {
            k: sim[k] for k in ('finished', 'first_fill', 'mark') if k in sim
        }
        compact_sim['checkpoints'] = {
            h: {k: v[k] for k in ('date', 'difference') if k in v}
            for h, v in (sim.get('checkpoints') or {}).items()
        }
        if 'checkpoint_conflicts' in sim:
            compact_sim['checkpoint_conflicts'] = sim['checkpoint_conflicts']
    return {
        **{k: row[k] for k in ('id', 'group', 'counted', 'close_day', 'origin', 'status', 'error',
                               'repeat_of', 'same_book_as', 'corrected_by', 'correction',
                               'execution', 'share', 'term_shares') if k in row},
        'simulation': compact_sim,
    }


def capital_recommendation(conn: sqlite3.Connection, account_scope: str | None,
                           recommendation_id: int | None = None, *, compact: bool = False) -> dict:
    """Project a frozen recommendation and later ledger activity in the caller's read transaction."""
    result = _capital_recommendation(conn, account_scope, account_view.active_activation(conn), recommendation_id)
    if compact and result['recommendation'] is not None:
        result['recommendation'] = _compact_recommendation(result['recommendation'])
    return result


def _capital_recommendation(conn: sqlite3.Connection, account_scope: str | None, activation: dict | None,
                            recommendation_id: int | None = None) -> dict:
    row = conn.execute("""
        SELECT r.id, r.request_id, r.close_day, r.created_at,
               r.snapshot, r.proposal, r.ruling,
               s.result AS simulation, s.error AS simulation_error, c.corrects_id, c.reason AS correction_reason,
               (SELECT max(id) FROM capital_recommendations newer
                WHERE newer.account_scope=r.account_scope AND newer.close_day=r.close_day AND newer.id>r.id) AS newer_id,
               by.recommendation_id AS corrected_by, by.reason AS corrected_reason,
               (SELECT account_id FROM account_books
                WHERE is_bound=1 AND account_scope=r.account_scope) AS account_id
        FROM capital_recommendations r LEFT JOIN capital_simulations s ON s.recommendation_id=r.id
        LEFT JOIN capital_corrections c ON c.recommendation_id=r.id
        LEFT JOIN capital_corrections by ON by.corrects_id=r.id
        WHERE r.account_scope=? AND (? IS NULL OR r.id=?)
        ORDER BY r.id DESC LIMIT 1
    """, (account_scope, recommendation_id, recommendation_id)).fetchone()
    # Compare by exchange close day, which can precede the snapshot date.
    latest_task = capital_recommendations.latest_task(conn, account_scope)
    task = None
    if latest_task is not None and latest_task['status'] != 'done':
        task_day = latest_task['close_day']
        if row is None or task_day > row['close_day'] or (
                task_day == row['close_day'] and latest_task['request_id'] != row['request_id']):
            task = dict(close_day=task_day, status=latest_task['status'], error=latest_task['error'])
    result = dict(recommendation=None, task=task)
    if row is None:
        return result

    snapshot, proposal, ruling = (json.loads(row[k]) for k in ('snapshot', 'proposal', 'ruling'))
    names = _capital_names(conn, row['account_id'], snapshot.get('evidence_refs', {}))
    legs = _ruled_legs(ruling['legs'], names)
    for index, requested in enumerate(leg for change in proposal['changes'] for leg in change['legs']):
        if 'order' in requested:
            legs[index]['order'] = requested['order']
    for leg in legs.values():
        if ref := leg.get('add_trigger_reference'):
            latest = research_cards.add_trigger_check_summary(research_queries.card_checks(conn, ref['report_id']))
            if latest['status'] != 'pending' and latest != ref['check']:
                leg['latest_check'] = latest | {'label': research_cards.CHECK_STATUS_LABELS[latest['status']]}
    today = db.now()[:10]
    evidence = {item['id']: item for item in snapshot.get('citable_evidence', ())}
    changes = []
    index = 0
    for change in proposal['changes']:
        end = index + len(change['legs'])
        if 'evidence_ids' in change:
            change = change | dict(evidence=[evidence[key] for key in change['evidence_ids'] if key in evidence])
        changes.append(change | dict(legs=[legs[i] for i in range(index, end)], expired=change['valid_until'] < today))
        index = end
    holdings = [dict(code=code, name=names.get(code), **h) for code, h in proposal['holdings'].items()]
    for holding in holdings:
        frozen = snapshot['holdings'][holding['code']]
        if 'stop_loss_15' in frozen:
            holding['stop_loss_15'] = frozen['stop_loss_15']
    # Records frozen before alternatives existed have neither key.
    alternatives = [
        dict(
            verdict=alternative['verdict'],
            plan=ruled['comparison']['proposed'],
            legs=[leg for _, leg in sorted(_ruled_legs(ruled['legs'], names).items())],
        ) | ({'vs_previous': ruled['comparison']['vs_previous']} if 'vs_previous' in ruled['comparison'] else {})
        for alternative, ruled in zip(proposal.get('alternatives', []), ruling.get('alternatives', []),
                                      strict=True)
    ]
    comparison = ruling.get('comparison')
    plans = [plan for plan in ([comparison['proposed'], comparison['sell_to_cash']] if comparison else [])
             + [a['plan'] for a in alternatives] if plan]
    # Only caveats every plan shares are listed once; rejected legs, missing valuations and horizon folds stay
    # with the plan they describe so an alternative's caveat is never read as the proposal's.
    unknowns = [item for item in dict.fromkeys(plans[0]['unknowns'] if plans else [])
                if all(item in plan['unknowns'] for plan in plans[1:])]
    simulation = None
    if row['simulation'] is not None or row['simulation_error'] is not None:
        simulation = (json.loads(row['simulation']) if row['simulation'] is not None else {}) | dict(error=row['simulation_error'])
    previous = capital_recommendations.previous_change(
        conn, account_scope, snapshot,
        before_id=row['id'], before_close_day=row['close_day'], account_id=row['account_id'],
    )
    if previous is not None:
        current = capital_recommendations.net_trades(ruling['legs'])
        previous['changes'] = [dict(code=code, name=names.get(code), previous=previous['net_shares'].get(code, 0),
                                    current=current.get(code, 0))
                               for code in sorted(previous['net_shares'].keys() | current.keys())
                               if previous['net_shares'].get(code, 0) != current.get(code, 0)]
    ledger_updated, count = capital_recommendations.postings_since(conn, row['account_id'], snapshot)
    filled = (capital_execution.followed(conn, row['account_id'], snapshot, ruling['legs'], proposal['changes'])
              if ledger_updated else None)
    if filled is not None:
        # The postings only carried out this plan, so what is left of it still stands.
        ledger_updated = False
        for index, shares in filled.items():
            legs[index]['filled_shares'] = shares
        done = sum(shares >= legs[index]['executed_shares'] for index, shares in filled.items())
        trade_notice = ('建议已全部按原案成交，无需再下单' if done == len(filled) else
                        f'已按建议成交 {done}/{len(filled)} 笔，其余按原价格和有效期执行')
    elif count:
        trade_notice = f'快照后已入账 {count} 笔成交，本建议未计入，下次资金决定按最新账本计算'
    elif ledger_updated:
        trade_notice = '快照后账本有新入账变动，本建议未计入，下次资金决定按最新账本计算'
    else:
        trade_notice = None
    if row['corrected_by']:
        applicability = dict(status='superseded', reason=f"已被 #{row['corrected_by']} 更正：{row['corrected_reason']}")
    elif row['newer_id']:
        applicability = dict(status='superseded', reason=f"已被同一收盘日的 #{row['newer_id']} 取代。")
    elif ledger_updated:
        applicability = dict(status='ledger_changed', reason=trade_notice)
    elif any(change['expired'] for change in changes):
        # The changes were ruled as one plan, so a later one may rest on money or risk an expired one was to free.
        applicability = dict(status='expired', reason=(
            '这份建议已过有效期。' if all(change['expired'] for change in changes)
            else '部分改变已过有效期，其余改变未单独裁决，不能照做。'))
    elif not snapshot.get('identity') or not snapshot.get('activation_id') or activation is None:
        applicability = dict(status='policy_unavailable', reason='无法核实原建议与当前生效政策，请先核对政策。')
    elif activation['id'] != snapshot['activation_id'] or activation['identity'] != snapshot['identity']:
        applicability = dict(status='policy_changed', reason='建议生成后政策已切换或重新启用，原裁决仅供复盘。')
    elif paused := [code for code, side in capital_recommendations.executed_by_side(ruling['legs'])
                    if side == 'buy' and row['account_id'] and cycle_store.adds_paused(conn, row['account_id'], code)]:
        # Thesis conditions belong to the account's books, so this is a ledger change to existing readers.
        applicability = dict(status='ledger_changed', reason=(
            f"{'、'.join(names.get(code) or code for code in paused)} 有持仓论点条件在观察期或已触发，暂停加仓；"
            '整案按一次裁决，不能照做。'))
    else:
        applicability = dict(status='current', reason=None)
    result['recommendation'] = dict(
        id=row['id'], close_day=row['close_day'], created_at=row['created_at'], decision=proposal['decision'],
        keep_reason=proposal.get('keep_reason'), changes=changes, simulation=simulation,
        holdings=sorted(holdings, key=lambda h: h['action'] == 'keep'),
        cash_after=ruling['cash_after'], total_stop_risk_pct=ruling['total_stop_risk_pct'],
        policy_notice=_policy_notice(conn, snapshot), worst_case=ruling.get('worst_case'),
        comparison=comparison, alternatives=alternatives, unknowns=unknowns,
        trade_notice=trade_notice, applicability=applicability, versus_previous=previous,
        superseded_by=row['corrected_by'] or row['newer_id'],
        correction=None if row['corrects_id'] is None else dict(corrects_id=row['corrects_id'], reason=row['correction_reason']),
        owner_response=capital_recommendations.latest_response(conn, row['id']))
    for key in ('review_items', 'citable_evidence', 'previous_decision', 'evidence_refs'):
        if key in snapshot:
            result['recommendation'][key] = snapshot[key]
    if 'review_responses' in proposal:
        result['recommendation']['review_responses'] = proposal['review_responses']
    return result


def _ruled_legs(ruled: list[dict], names: dict) -> dict[int, dict]:
    """Ruled legs keyed by proposal order; the host applies sales before buys."""
    legs = {}
    for leg in ruled:
        item = {k: leg[k] for k in ('side', 'code', 'requested_shares', 'executed_shares', 'status')}
        item['name'] = names.get(leg['code'])
        if leg['status'] != 'executable':
            item['detail'] = leg['detail']
        if 'add_trigger_reference' in leg:
            item['add_trigger_reference'] = leg['add_trigger_reference']
        legs[leg['index']] = item
    return legs


_KNOWN_BASIS_DIFFERENCES = (
    '闲置现金模拟自动停放 515800，实盘未买入部分',
    '第二档价格自动模拟止损',
    '复权分红不含红利税',
    '带挂单价的建议按日线高低价和收盘价近似成交，旧建议按次日开盘价，与盘中实际成交有差',
)


def _owner_activity(matches: capital_execution.Matches, records: list[dict], nav_view: dict | None) -> dict:
    trades = matches.trades
    root_legs = [leg for group in matches.legs.values() for leg in group]
    unmatched = []
    for trade in trades:
        rem = trade['remaining_shares']
        if rem <= 0:
            continue
        amount = (Decimal(rem) * trade['price']).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        unmatched.append(dict(date=trade['date'], side=trade['side'], code=trade['code'], shares=rem, amount=amount))
    pending_legs_count = sum(leg['pending'] for leg in root_legs)
    unexecuted_legs_count = sum(leg['remaining_shares'] > 0 and not leg['pending'] for leg in root_legs)

    execution_basis_gap = None
    execution_basis_gap_reason = None
    if nav_view and nav_view.get('days'):
        nav_by_date = {day['date']: Decimal(str(day['total_assets'])) for day in nav_view['days']}
        latest_sim = next(
            (rec for rec in reversed(records)
             if rec['simulation'] is not None and rec['repeat_of'] is None
             and rec['simulation']['mark']['date'] > rec['close_day']),
            None,
        )
        if latest_sim is not None:
            start_date = latest_sim['close_day']
            end_date = latest_sim['simulation']['mark']['date']
            if start_date in nav_by_date and end_date in nav_by_date:
                legs_followed = matches.summary(latest_sim)['status'] == 'executed'
                window_unmatched = any(
                    (trade['remaining_shares'] > 0 or trade['matched_rec_ids'] != {latest_sim['id']})
                    and latest_sim['as_of'] < trade['occurred_at']
                    and trade['date'] <= end_date
                    for trade in trades
                )
                if legs_followed and not window_unmatched:
                    actual_change = (nav_by_date[end_date] - nav_by_date[start_date]).quantize(Decimal('0.01'))
                    adopt_change = (
                        Decimal(latest_sim['simulation']['mark']['adopt_assets']) - Decimal(latest_sim['total_assets'])
                    ).quantize(Decimal('0.01'))
                    execution_basis_gap = dict(
                        label='执行与模拟口径差', start_date=start_date, end_date=end_date, actual_change=actual_change,
                        adopt_change=adopt_change, gap=(actual_change - adopt_change).quantize(Decimal('0.01')),
                        known_differences=list(_KNOWN_BASIS_DIFFERENCES))
                elif not legs_followed and window_unmatched:
                    execution_basis_gap_reason = '最新模拟建议存在未全额成交腿，且窗口内存在未匹配建议成交，暂不归因为结构性口径差'
                elif not legs_followed:
                    execution_basis_gap_reason = '最新模拟建议存在未全额成交腿，暂不归因为结构性口径差'
                else:
                    execution_basis_gap_reason = '模拟窗口内存在未匹配建议成交，暂不归因为结构性口径差'

    unmatched_trades = dict(count=len(unmatched), total_amount=sum((t['amount'] for t in unmatched), Decimal('0.00')),
                            items=list(reversed(unmatched)))
    return dict(missing_reason=matches.missing_reason, latest_trade_date=trades[-1]['date'] if trades else None,
                unmatched_trades=unmatched_trades, unexecuted_legs_count=unexecuted_legs_count,
                pending_legs_count=pending_legs_count, execution_basis_gap=execution_basis_gap,
                execution_basis_gap_reason=execution_basis_gap_reason)


def _simulation_status(simulation: dict | None, executable: bool) -> str:
    if not executable:
        return '无可执行交易'
    if simulation is None or 'mark' not in simulation:
        return '待计值'
    counts = Counter(leg['status'] for leg in simulation['legs'])
    return '、'.join(f'{counts[key]} 笔{label}' for key, label in (
        ('filled', '已成交'), ('pending', '待成交'), ('unfilled', '未成交')) if counts[key])


def capital_scores(conn: sqlite3.Connection, account_scope: str | None, *, nav_view: dict | None = None,
                   compact: bool = False, recommendation_id: int | None = None) -> dict:
    """Sum each frozen book once: later changes on the same origin, shares and book cash are shown but not summed.

    Changes the owner left unexecuted are alternatives for one sum of money; adding each day's simulated
    difference would count the same holdings switch several times. Owner trade matching (including extended
    windows) also requires identical executable quantities. Historical selection and book totals do not.
    A decision the owner corrected keeps its own result under its author, and the correction is credited to the owner.
    """
    rows, records = [], []
    seen_selection, books, anchors = set(), {}, {}
    credits = get_args(capital_recommendations.Credit)
    totals, weighted_totals, bases = ({credit: defaultdict(Decimal) for credit in credits} for _ in range(3))
    for row, rec in capital_execution.changes(conn, account_scope, corrected=True):
        legs, holdings = rec['legs'], rec['holdings']
        ruling_for_origin = (
            {'origin': json.loads(row['origin_json'])}
            if row['origin_json'] is not None
            else {'legs': legs, 'reductions': json.loads(row['reductions'] or '{}')}
        )
        origin: capital_recommendations.Credit = (
            'owner' if row['corrects_id'] else capital_recommendations.recommendation_origin(ruling_for_origin))
        executable, selection_key = rec['executable_legs'], rec['selection_key']
        simulation = json.loads(row['result']) if row['result'] is not None else None
        selection_repeat = selection_key in seen_selection
        repeat_of = same_book_as = None
        group = row['id']
        # Only a valued executable change claims money. Selection and trade links span books.
        if selection_key and simulation is not None:
            seen_selection.add(selection_key)
            book = (origin, *capital_recommendations.book_key(dict(cash=row['cash'], holdings=holdings)))
            plans = books.setdefault(book, {})
            repeat_of = plans.get(selection_key)
            if plans and repeat_of is None:
                same_book_as = next(iter(plans.values()))
            plans.setdefault(selection_key, row['close_day'])
            # Later changes on one book belong under the one that is summed.
            group = anchors.setdefault(book, row['id'])
        selection = []
        status = _simulation_status(simulation, bool(executable))
        if simulation is not None:
            # Each distinct traded-code pick keeps its stock-versus-pool record; only money totals are per book.
            for leg in simulation['legs'] if not selection_repeat else []:
                if 'selection' not in leg:
                    continue
                points = leg['selection']['checkpoints']
                horizon, mark = ('6 个月', points['6m']) if '6m' in points else ('至今', leg['selection']['mark'])
                selection.append(dict(code=leg['code'], date=leg['selection']['date'], batch_id=leg['peers']['batch_id'],
                                      group=leg['peers']['group'], horizon=horizon, mark_date=mark['date'],
                                      pct={k: Decimal(mark[k]) * 100 for k in ('stock', 'pool', 'top', 'excess')}))
        counted = bool(executable and simulation is not None and repeat_of is None and same_book_as is None)
        rows.append(dict(id=row['id'], group=group, counted=counted, close_day=row['close_day'], legs=legs,
                         status=status, simulation=simulation, error=row['error'],
                         origin=origin, repeat_of=repeat_of, same_book_as=same_book_as, selection=selection,
                         corrected_by=row['corrected_by'],
                         correction=None if row['corrects_id'] is None else dict(
                             corrects_id=row['corrects_id'], reason=row['correction_reason'])))
        records.append(rec | dict(total_assets=row['total_assets'], simulation=simulation))
    live = [rec for rec in records if rec['corrected_by'] is None]
    matches = capital_execution.match(conn, account_scope, live)
    owner_activity = _owner_activity(matches, live, nav_view)
    execution_counts = Counter()
    execution_totals = defaultdict(lambda: defaultdict(Decimal))
    for item, rec in zip(rows, records, strict=True):
        execution = (matches.summary(rec) if rec['corrected_by'] is None or not rec['executable_legs'] else
                     dict(status='corrected', reason=f"已被 #{rec['corrected_by']} 更正，未参与成交匹配"))
        item['execution'] = execution | dict(repeat_of=rec['repeat_of'])
        item['fills'] = matches.fills(rec)
        outcome = execution['status']
        execution_counts[outcome] += 1
        simulation = item['simulation']
        terms = _comparable_terms(simulation) if simulation else {}
        base_assets = Decimal(rec['total_assets'] or 0)
        valued = simulation if simulation and base_assets > 0 else None
        item['share'] = Decimal(valued['mark']['difference']) / base_assets * 100 if valued else None
        item['term_shares'] = {horizon: Decimal(mark['difference']) / base_assets * 100
                               for horizon, mark in terms.items()} if valued else {}
        if not item['counted']:
            continue
        origin = item['origin']
        for horizon, mark in (terms | {'latest': simulation['mark']}).items():
            diff = Decimal(mark['difference'])
            totals[origin][horizon] += diff
            execution_totals[outcome][horizon] += diff
            if base_assets > 0:
                weighted_totals[origin][horizon] += diff
                bases[origin][horizon] += base_assets
    by_id = {item['id']: item for item in rows}
    for item in rows:
        if item['correction']:
            item['correction'] |= _correction_gain(item, by_id.get(item['correction']['corrects_id']))
    weighted_mean_pct = {}
    for origin in credits:
        means = {
            horizon: weighted_totals[origin][horizon] / bases[origin][horizon] * 100
            for horizon in weighted_totals[origin]
            if bases[origin][horizon] > 0
        }
        if means:
            weighted_mean_pct[origin] = means
    rows.reverse()
    if recommendation_id is not None:
        rows = [row for row in rows if row['id'] == recommendation_id]
        if not rows:
            raise research_queries.RequestError('没有找到这份资金建议', 404)
    selection_rows = [item for row in rows for item in row['selection']]
    omitted_rows = 0
    if compact:
        omitted_rows = max(0, len(rows) - COMPACT_SCORE_ROWS)
        rows = [_compact_score_row(row) for row in rows[:COMPACT_SCORE_ROWS]]
    result = dict(rows=rows, totals={k: dict(v) for k, v in totals.items() if v},
                  weighted_mean_pct=weighted_mean_pct,
                  horizons=sorted({h for v in totals.values() for h in v} - {'latest'}),
                  owner_activity=owner_activity, execution_counts=dict(execution_counts),
                  execution_totals={key: dict(amounts) for key, amounts in execution_totals.items()})
    if compact:
        result['omitted_rows'] = omitted_rows
    else:
        result['selection'] = selection_rows
    return result


def _correction_gain(item: dict, original: dict | None) -> dict:
    """What the correction added to the decision it replaced. Both start from one book, so holding still cancels out."""
    old, new = (row and row['simulation'] for row in (original, item))
    if not old or not new:
        return dict(latest=None, terms={})

    def gain(before, after):
        return Decimal(after['difference']) - Decimal(before['difference']) if before['date'] == after['date'] else None

    before, after = _comparable_terms(old), _comparable_terms(new)
    terms = {key: gain(before[key], mark) for key, mark in after.items() if key in before}
    return dict(latest=gain(old['mark'], new['mark']), terms={k: v for k, v in terms.items() if v is not None})


def _capital_research(conn, recommendation, decision_at):
    refs = recommendation.get('evidence_refs', {})
    adopted = set(refs.get('report_ids', ())) | set(refs.get('candidate_report_ids', ()))
    names = {}
    for item in [leg for change in recommendation['changes'] for leg in change['legs']] + recommendation['holdings']:
        names[item['code']] = names.get(item['code']) or item.get('name')
    companies = {code: dict(code=code, name=name, reports=[], later_reports=[], disclosures=[])
                 for code, name in names.items()}
    for row in conn.execute(f"""
        SELECT r.id, r.company_key, r.name, r.verdict, COALESCE(u.finished_at, r.created_at) AS completed_at
        FROM reports r JOIN runs u ON u.id=r.run_id
        WHERE r.company_key IN (SELECT value FROM json_each(?)) AND {research_queries.BLIND_FORMAL_REPORT}
        ORDER BY completed_at DESC, r.id DESC
    """, (json.dumps(list(names)),)):
        company = companies[row['company_key']]
        if row['id'] in adopted:
            target = company['reports']
        elif research_queries.aware_shanghai(row['completed_at']) > decision_at:
            target = company['later_reports']
        else:
            continue
        target.append(dict(row) | dict(path=f"/reports/{row['id']}"))
    for code, company in companies.items():
        for event in reversed(research_queries.events(conn, code=code)):
            if research_queries.aware_shanghai(event['detected_at']) > decision_at:
                company['disclosures'].append(dict(title=event['title'], announced=event['announced'],
                                                    detected_at=event['detected_at'], source_url=safe_url(event['url'])))
    return list(companies.values())


def _capital_trail(conn, recommendation: dict) -> dict | None:
    """What the author opened and tried before submitting, replayed from the recorded conversation.

    Only the newest call keeps the conversation, which contains every earlier tool call and its result.
    """
    row = conn.execute("""
        SELECT json_array_length(calls) AS calls, calls ->> '$[#-1].identity.actual.model' AS model,
               calls -> '$[#-1].messages' AS messages
        FROM capital_decision_tasks WHERE recommendation_id=? ORDER BY id DESC LIMIT 1
    """, (recommendation['id'],)).fetchone()
    if row is None or row['messages'] is None:
        return None
    messages = json.loads(row['messages'])
    results = {m['toolCallId']: m for m in messages if m['role'] == 'toolResult' and 'toolCallId' in m}
    legs = [leg for change in recommendation['changes'] for leg in change['legs']]
    names = {item['code']: item['name'] for item in (*recommendation['holdings'], *legs) if item.get('name')}
    reports, documents, data, evaluations, failures = {}, {}, {}, [], []
    for message in messages:
        if message['role'] != 'assistant' or not isinstance(message['content'], list):
            continue
        for block in message['content']:
            if block['type'] != 'toolCall' or (answer := results.get(block['id'])) is None:
                continue
            tool, args = block['name'], block['arguments']
            text = ''.join(part['text'] for part in answer['content'] if part['type'] == 'text')
            try:
                result = json.loads(text)
            except ValueError:  # Pi reports arguments it could not accept as plain text.
                result = {'error': text}
            if tool == 'evaluate_legs':
                evaluations.append(
                    dict(error=result['error'], legs=[]) if 'error' in result else
                    dict(error=None, legs=result['legs'], plan=(result.get('comparison') or {}).get('proposed')))
            elif tool not in ('research_report', 'public_data', 'disclosure_page'):
                continue
            elif 'error' in result:
                failures.append(dict(tool=tool, topic=args.get('topic'), code=args.get('code'), reason=result['error']))
            elif tool == 'research_report':
                reports[result['report_id']] = dict(code=result['code'], id=result['report_id'],
                                                    path=f"/reports/{result['report_id']}")
            elif tool == 'public_data':
                topic, code, query = args['topic'], args.get('code'), args.get('query')
                code = None if topic == 'benchmark' else code
                data[topic, code, query] = dict(topic=topic, code=code, query=query, gap=result.get('gap'))
            elif document := result.get('document'):
                names.setdefault(document['code'][:6], document['name'])
                opened = documents.setdefault(document['url'], dict(
                    code=document['code'][:6], title=document['title'], announced=document['announced'],
                    source_url=safe_url(document['url']), pages=set()))
                opened['pages'].update(int(page) for page in result.get('selected_pages', ()))
            else:
                failures.append(dict(tool=tool, topic=None, code=None, reason=result['gap']))
    names |= conn.execute("SELECT company_key, name FROM reports WHERE id IN (SELECT value FROM json_each(?))",
                          (json.dumps(list(reports)),)).fetchall()
    disclosures = [document | dict(pages=sorted(document['pages'])) for document in documents.values()]
    tried = [leg for evaluation in evaluations for leg in evaluation['legs']]
    for item in (*reports.values(), *disclosures, *data.values(), *failures, *tried):
        item['name'] = names.get(item['code'])
    return dict(model=row['model'], calls=row['calls'], reports=list(reports.values()), disclosures=disclosures,
                data=list(data.values()), evaluations=evaluations, failures=failures)


def capital_detail(conn: sqlite3.Connection, recommendation_id: int) -> dict:
    scope = bound_scope(conn)
    recommendation = (capital_recommendation(conn, scope, recommendation_id)['recommendation']
                      if 0 < recommendation_id < 2**63 else None)
    if recommendation is None:
        raise research_queries.RequestError('没有找到这份资金建议', 404)
    decision_at = research_queries.aware_shanghai(recommendation['created_at'])
    # Matching consumes trades across recommendations, including later extensions of the window.
    scores = capital_scores(conn, scope)
    row = next((r for r in scores['rows'] if r['id'] == recommendation_id), None)
    if row:
        execution = row['execution']
    else:
        executable = any(leg['executed_shares'] for change in recommendation['changes'] for leg in change['legs'])
        execution = (dict(status='unknown', reason='已被同一收盘日的后续建议替代，未参与成交匹配')
                     if executable else dict(status='no_trade'))
    can_respond, response_blocked_reason = capital_recommendations.response_eligibility(conn, scope, recommendation_id)
    return dict(recommendation=recommendation, remaining_review_items=list(_reviewed_items(recommendation).values()),
                execution=execution,
                latest_trade_date=scores['owner_activity']['latest_trade_date'],
                companies=_capital_research(conn, recommendation, decision_at),
                trail=_capital_trail(conn, recommendation),
                owner_response=recommendation['owner_response'],
                response_history=capital_recommendations.response_history(conn, recommendation_id),
                can_respond=can_respond,
                response_blocked_reason=response_blocked_reason,
                response_choices=list(capital_recommendations.RESPONSE_LABELS.items()),
                max_response_note=capital_recommendations.MAX_RESPONSE_NOTE)


def monitor_detail(conn, evaluation_id):
    try:
        saved = account_view.saved_evaluation(conn, evaluation_id)
    except policies.PolicyError as exc:
        raise research_queries.RequestError(str(exc), 409) from exc
    if saved is None:
        if conn.execute('SELECT 1 FROM policy_evaluations WHERE id=?', (evaluation_id,)).fetchone():
            raise research_queries.RequestError('绑定账户没有这份监控评估', 404)
        return {'id': evaluation_id, 'archived': True}
    return _named(conn, saved)


def receipt_detail(conn, receipt_id):
    row = conn.execute("""
        SELECT b.receipt FROM account_batches b JOIN account_books s USING(account_id)
        WHERE s.is_bound=1 AND b.id=?
    """, (receipt_id,)).fetchone()
    if row is None:
        raise research_queries.RequestError('绑定账户没有这份对账回执', 404)
    return json.loads(row[0])


def code_names(conn, account_id, codes):
    """Names for account codes: ledger records first, then saved research."""
    codes = set(codes)
    names = {k: v for k, v in ledger.holding_names(conn, account_id).items() if k in codes}
    if missing := sorted(codes - names.keys()):
        names.update(conn.execute(f"""SELECT company_key, max(name) FROM reports
            WHERE company_key IN ({','.join('?' * len(missing))}) AND name != '' GROUP BY company_key""", missing))
    return names


def _named(conn, saved):
    """Fill names the ledger never recorded, so every reader shows the company rather than its code."""
    if saved is None or saved.snapshot is None:
        return saved
    held = saved.snapshot.holdings
    if unnamed := [h.code for h in held if not h.name]:
        names = code_names(conn, saved['capture_context']['source']['account_id'], unnamed)
        saved.snapshot = saved.snapshot.model_copy(update=dict(
            holdings=type(held)(h if h.name else h.model_copy(update=dict(name=names.get(h.code))) for h in held)))
    return saved


def _receipt_refs(conn, account_id):
    query = 'SELECT id, created_at, status FROM account_batches WHERE account_id=?'
    order = ' ORDER BY id DESC LIMIT 1'
    latest = conn.execute(query + order, (account_id,)).fetchone()
    posted = latest
    if latest and latest['status'] != 'posted':
        posted = conn.execute(query + " AND status='posted'" + order, (account_id,)).fetchone()
    return {
        'latest_receipt': dict(latest, path=f"/account/receipts/{latest['id']}",
                               status_text=models.receipt_status(latest['status'])) if latest else None,
        'last_receipt': {'id': posted['id'], 'created_at': posted['created_at'],
                         'path': f"/account/receipts/{posted['id']}"} if posted else None,
    }


def _policy(saved, holding=None, *, current=False, stale_reason=None, price=None):
    if saved is None:
        return None
    result = saved.monitoring
    reference = {k: saved[k] for k in ('id', 'identity', 'activation_id', 'created_at')}
    reference.update(as_of=result['as_of'], account_version=saved['capture_context']['source']['account_version'],
                     path=f"/policy/evaluations/{saved['id']}", policy_path='/policy',
                     current=current, stale_reason=None if current else stale_reason)
    def issues(code):
        return {key: [item for item in result[key] if item['code'] == code] for key in ('escalations', 'data_gaps')}

    if holding is None:
        if not current:
            return reference | {'action_status': None, 'review_status': None, 'data_status': None,
                                'status_text': None, 'escalations': [], 'data_gaps': []}
        return reference | {k: result[k] for k in ('action_status', 'review_status', 'data_status')} | {
            'status_text': models.monitor_status(saved.snapshot),
            **issues(None)}
    captured = next((h for h in result['holdings'] if h['cycle_id'] == holding['cycle_id']), None)
    if captured is None:
        return None
    if not current:
        return reference | {'stop_risk_pct': None, 'stop_price': None, 'stop_distance_pct': None,
                            'escalations': [], 'data_gaps': []}
    # A zero line is the benchmark sleeve's placeholder, not a price to watch.
    stop = Decimal(str(captured.get('stop_loss_15') or 0)) or None
    return reference | {'stop_risk_pct': captured['stop_risk_pct'],
                        'stop_price': stop,
                        'stop_distance_pct': _pct(price, stop) - 100 if price and stop else None,
                        **issues(captured['code'])}


def _pct(part, whole):
    return float(Decimal(str(part)) / Decimal(str(whole)) * 100)


def _announcements(events, reviews, path, *, decision_at=None):
    reviews = {e['id']: e['review'] for e in reviews}
    events = sorted(events, key=lambda e: (e['announced'], e['id']), reverse=True)
    announcements = []
    for index, event in enumerate(events):
        review = reviews.get(event['id'])
        unresolved = review['state'] not in report.RESOLVED if review else event['action'] == 'no_card'
        if index and not unresolved:
            continue
        event_path = path
        if review and review['report_id']:
            event_path = f"/reports/{review['report_id']}"
        elif event['run_id']:
            event_path = f"/runs/{event['run_id']}"
        item = {k: event[k] for k in ('id', 'scan_id', 'title', 'kind', 'announced', 'action')} | {
            'review': {k: review[k] for k in ('state', 'label', 'report_id')} if review else None,
            'unresolved': unresolved, 'path': event_path, 'source_url': safe_url(event['url'])}
        if unresolved and decision_at and research_queries.aware_shanghai(event['detected_at']) > decision_at:
            item['after_decision'] = True
        announcements.append(item)
    return announcements


def _company(conn, code, held, position, valuation, saved, history, *,
             account_id=None, monitor_current=False, stale_reason=None, decision_at=None):
    from a_share_research.policy.domain import BENCHMARK
    benchmark = code == BENCHMARK  # quasi-cash fund: no research report or position thesis to expect
    events = research_queries.events(conn, code=code)
    reviews = research_queries.event_reviews(conn, code, company_events=events, include_no_card=True)
    card = research_queries.card_or_none(conn, code, history=history, reviews=reviews)
    gaps = []
    research = None
    path = f'/stock/{code}'
    if card:
        decision = reading.stance_decision(card['stance'], card['stance_calc'], card['valuation_calc'])
        research = {k: card[k] for k in ('report_id', 'period', 'completed_at', 'verdict', 'status', 'summary')}
        research['current'] = {k: card['current'][k] for k in ('last_close', 'last_close_date', 'current_zone')}
        research.update(stance={k: decision[k] for k in ('action', 'text', 'hurdle', 'valid_until')} if decision else None,
                        zone_note=card['current'].get('note'), path=f"/reports/{card['report_id']}")
        if card['check_failure']:
            gaps.append(card['check_failure']['reason'])
    elif held and not benchmark:
        financial = companies.FINANCIAL_NAME.search((position or {}).get('name') or '')
        gaps.append(UNSUPPORTED_RESEARCH if financial else '暂无通过复核的研究报告')
    # Holdings-aware research sits beside the blind card; it never replaces it.
    aware = conn.execute(
        "SELECT r.id, r.created_at, r.verdict, r.body,"
        " json_extract(u.request, '$.holdings_snapshot.status') AS snapshot_status,"
        " json_extract(u.request, '$.holdings_snapshot.frozen_at') AS frozen_at"
        " FROM reports r JOIN runs u ON u.id = r.run_id WHERE r.company_key = ?"
        f" AND {research_queries.RESEARCH_ORIGINAL} AND {research_queries.HOLDINGS_AWARE} AND r.passed = 1 AND u.status = 'done'"
        " ORDER BY r.created_at DESC, r.id DESC LIMIT 1", (code,)).fetchone()
    holdings_research = None
    if aware:
        holdings_research = dict(aware)
        body = report.load_report_body(holdings_research.pop('body'), conn)
        holdings_research.update(summary=body.get('summary'), path=f"/reports/{aware['id']}")
    if failure := history.announcements.get(code):
        gaps.append(failure['reason'])

    price = valuation and valuation['price']
    policy = _policy(saved, position, current=monitor_current, stale_reason=stale_reason, price=price) if position else None
    if research:
        # The holding's price keeps both distances on one quote; the line is the one an add must reach.
        threshold = stance.add_threshold(card, date.fromisoformat(db.now()[:10]))
        research.update(add_threshold=threshold,
                        add_distance_pct=_pct(price, threshold) - 100 if price and threshold else None)
    if position and not position['theses'] and not benchmark:
        gaps.append(_NO_THESIS)
    if held and policy is None and not benchmark:
        gaps.append('本次持仓周期暂无可引用的监控评估')
    return dict(code=code, name=card['name'] if card else (position or {}).get('name'), path=path,
                evidence_path=f'{path}#evidence-{code}',
                held=held, position=position, valuation=valuation, research=research, holdings_research=holdings_research,
                announcements=_announcements(events, reviews, path, decision_at=decision_at),
                policy=policy, gaps=gaps,
                stop_acknowledgement=stop_acknowledgements.company_state(
                    conn, account_id, code, position, saved, monitor_current=monitor_current))


@dataclass(frozen=True)
class _AccountState:
    activation: dict | None
    current: dict | None
    account: dict | None
    gaps: list[str]
    positions: dict
    saved: policies.Evaluation | None
    reminders: policies.Evaluation | None  # the applicable full monitor, whose research a daily brief lacks
    monitor_current: bool
    stale_reason: str | None

    def valuations(self, conn, history):
        if self.account is None:
            return {}, None
        return holdings_context.valuations(conn, self.account['account_id'], self.saved, history,
                                           evaluation_current=self.monitor_current)

    def company(self, conn, code, history, valuations, *, decision_at=None):
        held = code in self.current['codes'] if self.current else None
        account_id = self.account['account_id'] if self.account else None
        return _company(conn, code, held, self.positions.get(code), valuations.get(code), self.saved, history,
                        account_id=account_id, monitor_current=self.monitor_current, stale_reason=self.stale_reason,
                        decision_at=decision_at)


def _read_transaction(conn):
    return nullcontext() if conn.in_transaction else db.transaction(conn, immediate=False)


def _account_state(conn, code=None):
    """The verified account with its saved evaluation; ``code`` limits positions to one company."""
    activation = account_view.active_activation(conn)
    gaps = []
    # An unverified account is unknown, including when public company research exists.
    try:
        current = account_view.verified_current(conn)
    except policies.PolicyError as exc:
        if exc.status != 409:
            raise
        return _AccountState(activation, None, None, [str(exc)], {}, None, None, False, None)
    gaps.extend(current['policy_gaps'])
    source = current['source']
    if not source:
        return _AccountState(activation, current, None, gaps, {}, None, None, False, None)
    account_id = source['account_id']
    opening = conn.execute('SELECT opened_at FROM account_books WHERE account_id=?', (account_id,)).fetchone()
    account = dict(path='/policy#policy-source', opened_at=opening['opened_at'],
                   **holdings_context.account_context(conn, source), **_receipt_refs(conn, account_id))
    positions = holdings_context.positions(conn, source, code)
    saved, reminders, monitor_current, stale_reason = None, None, False, None
    try:
        saved = _named(conn, account_view.latest_evaluation(conn))
        # The newest evaluation is usually the current monitor itself; read another only when it is not.
        reminders = (saved if account_view.is_current_monitor(saved, watermarks=source, activation=activation)
                     else _named(conn, account_view.current_monitor(conn, watermarks=source, activation=activation)))
    except policies.PolicyError as exc:
        gaps.append(str(exc))
    else:
        if saved is None:
            gaps.append('暂无绑定账户的已保存监控评估')
        else:
            monitor_current = account_view.is_applicable(saved, watermarks=source, activation=activation)
            stale_reason = account_view.monitor_stale_reason(saved, watermarks=source, activation=activation)
    return _AccountState(activation, current, account, gaps, positions, saved, reminders, monitor_current, stale_reason)


def _portfolio(conn, state, *, decision_at=None):
    codes = state.current['codes'] if state.current else None
    history = research_queries.ScanHistory(conn)
    valuations, figures = state.valuations(conn, history)
    holdings = None if codes is None else [state.company(conn, code, history, valuations, decision_at=decision_at)
                                           for code in codes]
    if holdings:
        # Largest position first; unpriced holdings go last, by code.
        values = {code: line['market_value'] for code, line in valuations.items()}
        holdings.sort(key=lambda c: (-(values.get(c['code']) or 0), c['code']))
    return dict(account=state.account, figures=figures,
                policy=_policy(state.saved, current=state.monitor_current, stale_reason=state.stale_reason),
                gaps=state.gaps, holdings=holdings)


def _reviewed_items(recommendation):
    """Each frozen review item with the response it got and any conflict with the ruling."""
    responses = recommendation.get('review_responses', {})
    legs = [leg for change in recommendation['changes'] for leg in change['legs']]
    net = capital_recommendations.net_trades(legs)
    sold = {leg['code'] for leg in legs if leg['side'] == 'sell' and leg['executed_shares'] > 0}

    def conflict(code, reason):
        if reason in ('price_stop_1', 'price_stop_2') and net.get(code, 0) > 0:
            return '已破止损，裁决仍为加仓'
        if reason == 'price_stop_2' and code not in sold:
            return '已破第二档止损，裁决未卖出'
        return None

    return {tuple(item['dedup_key']): item | dict(response=responses.get(item['id']),
                                                  conflict=conflict(item['code'], item['reason_code']))
            for item in recommendation.get('review_items', ())}


_NO_THESIS = '本次持仓周期缺少在仓论点'
# Nothing the owner can clear, so it is shown without counting as pending.
UNSUPPORTED_RESEARCH = '系统不支持研究金融类公司，买卖需自行判断'
_PROMPT_LABELS = {'research_opportunity': '进入测算支持区', 'opportunity_cost': '预期回报高于现持仓',
                  'valuation_stretched': '持仓估值偏高'}


def _research_prompts(conn, saved):
    """One short line per research-driven reminder; the evaluation page keeps the full wording.

    A buy reminder rests on the latest card alone, so it says when the library would not call the company ready.
    """
    if saved is None:
        return []
    snapshot = saved.snapshot
    assert snapshot is not None
    names = models.monitor_names(snapshot.research, ((h.code, h.name) for h in snapshot.holdings))
    labels = {}
    for prompt in snapshot.review_prompts:
        if label := _PROMPT_LABELS.get(prompt['kind']):
            labels.setdefault(prompt['code'], []).append(label)
    history, day = research_queries.ScanHistory(conn), date.fromisoformat(db.now()[:10])
    lines = []
    for code, found in labels.items():
        note = ''
        if set(found) & {_PROMPT_LABELS['research_opportunity'], _PROMPT_LABELS['opportunity_cost']}:
            card = research_queries.card_or_none(conn, code, history=history)
            evidence = ready_set.period_evidence(conn, card, day)
            if not (card and card['status'] == '有效' and evidence.is_ready(history.close(code)['last_close'])):
                note = '未满足两研到价'
        lines.append(dict(who=names.get(code, code), text='、'.join(found), note=note))
    return lines


def research_reminders(conn: sqlite3.Connection) -> dict | None:
    with _read_transaction(conn):
        saved = _account_state(conn).reminders
        items = _research_prompts(conn, saved)
        return dict(items=items, path=f"/policy/evaluations/{saved['id']}") if items else None


def account_source(conn: sqlite3.Connection) -> dict | None:
    with _read_transaction(conn):
        return _account_state(conn).account


def _decision_attention(saved, recommendation, decision_at, *, active_acks=None):
    """Current alerts annotated with the decision's responses, and the review items no alert matches."""
    reviewed = _reviewed_items(recommendation)
    if saved is None:
        return None, list(reviewed.values())
    snapshot = saved.snapshot
    assert snapshot is not None
    groups = models.monitor_attention_groups(snapshot)
    if active_acks:
        names = models.monitor_names(snapshot.research, ((h.code, h.name) for h in snapshot.holdings))
        groups = stop_acknowledgements.apply_to_attention_groups(groups, active_acks, names)
    after_decision = research_queries.aware_shanghai(snapshot.as_of) > decision_at
    # A decision frozen without a monitor saw only price stops, so other alerts may well predate it.
    monitored = bool((recommendation.get('evidence_refs') or {}).get('monitor_evaluation_ids'))
    live = recommendation['applicability']['status'] == 'current'

    def answered(signal):
        # The same alert with new figures is news again, and a broken stop never counts as dealt with.
        item = reviewed.get(signal.dedup_key)
        return bool(live and item and item['response'] and not item['conflict'] and item['text'] == signal.render_zh()
                    and not isinstance(signal, models.PriceStopEscalation))

    # Actively acknowledged first-tier stops move to watch unless the ruling conflicts with the stop.
    matched = {
        (code, 'price_stop_1') for code in (active_acks or ())
        if not (reviewed.get((code, 'price_stop_1')) or {}).get('conflict')
    }
    alerts = dict(watch=[dict(who=who, text=text) for who, text in groups['watch']])
    for group in ('urgent', 'review'):
        alerts[group] = []
        for who, text, signals in groups[group]:
            row = dict(who=who, text=text)
            notes = []
            for signal in signals:
                subject = signal.code if len(signals) > 1 else None
                if item := reviewed.get(signal.dedup_key):
                    notes.append(dict(who=subject, response=item['response'], conflict=item['conflict']))
                    matched.add(signal.dedup_key)
                elif after_decision and (isinstance(signal, models.PriceStopEscalation)
                                         or monitored and not isinstance(signal, models.DataGap)):
                    notes.append(dict(who=subject, after_decision=True))
            if notes:
                row['decision_notes'] = notes
            row['answered'] = all(answered(signal) for signal in signals)
            alerts[group].append(row)
    return alerts, [item for key, item in reviewed.items() if key not in matched]


def attention(saved, *, active_acks=None):
    """The saved evaluation's alerts grouped by urgency, worded as the evaluation page words them."""
    if saved is None:
        return None
    snapshot = saved.snapshot if isinstance(saved, policies.Evaluation) else models.MonitorSnapshot.model_validate(saved['result'])
    groups = models.monitor_attention_groups(snapshot)
    if active_acks:
        names = models.monitor_names(snapshot.research, ((h.code, h.name) for h in snapshot.holdings))
        groups = stop_acknowledgements.apply_to_attention_groups(groups, active_acks, names)
    return {
        'urgent': [{'who': who, 'text': text} for who, text, _ in groups['urgent']],
        'review': [{'who': who, 'text': text} for who, text, _ in groups['review']],
        'watch': [{'who': who, 'text': text} for who, text in groups['watch']],
    }


def company_overview(conn: sqlite3.Connection, code: str, *, history=None) -> dict:
    try:
        code = stock_codes.normalize_key(code)
    except ValueError as exc:
        raise research_queries.RequestError(str(exc)) from exc
    with _read_transaction(conn):
        state = _account_state(conn, code)
        if history is None:
            history = research_queries.ScanHistory(conn)
        valuations, _ = state.valuations(conn, history)
        return state.company(conn, code, history, valuations) | {'account': state.account, 'account_gaps': state.gaps}


def portfolio_overview(conn: sqlite3.Connection) -> dict:
    with _read_transaction(conn):
        state = _account_state(conn)
        saved = state.saved if state.monitor_current else None
        active_acks = (stop_acknowledgements.active_for_snapshot(conn, state.account['account_id'], saved.snapshot)
                       if saved is not None and state.account else {})
        return _portfolio(conn, state) | {'attention': attention(saved, active_acks=active_acks)}


def home_overview(conn: sqlite3.Connection) -> dict:
    """The portfolio lined up with the latest capital decision."""
    with _read_transaction(conn):
        state = _account_state(conn)
        capital = _capital_recommendation(conn, bound_scope(conn), state.activation)
        recommendation = capital['recommendation']
        # Decisions saved before review items existed have nothing to line current alerts up with.
        decision_at = (research_queries.aware_shanghai(recommendation['created_at'])
                       if recommendation is not None and 'review_items' in recommendation else None)
        if decision_at and state.account and (receipt := state.account['latest_receipt']) and receipt['status'] != 'posted':
            if research_queries.aware_shanghai(receipt['created_at']) > decision_at:
                receipt['after_decision'] = True
        view = _portfolio(conn, state, decision_at=decision_at)
        if recommendation is not None:
            view['recommendation'] = recommendation
        if capital['task'] is not None:
            view['task'] = capital['task']
        saved = state.saved if state.monitor_current else None
        active_acks = (stop_acknowledgements.active_for_snapshot(conn, state.account['account_id'], saved.snapshot)
                       if saved is not None and state.account else {})
        if saved is not None:
            flagged = models.thesis_listed_codes(saved.snapshot)
            for company in view['holdings'] or []:
                if company['code'] in flagged:
                    company['gaps'] = [g for g in company['gaps'] if g != _NO_THESIS]
        if decision_at is None:
            return view | {'attention': attention(saved, active_acks=active_acks)}
        alerts, remaining = _decision_attention(saved, recommendation, decision_at, active_acks=active_acks)
        if remaining:
            view['remaining_review_items'] = remaining
        return view | {'attention': alerts}


def research_available_at_trade(conn: sqlite3.Connection, account_id: str) -> list[dict]:
    """Return the latest available formal report separately from the trade's explicit basis."""
    rows = conn.execute(f"""
        WITH trades AS (
            SELECT j.id AS event_id, j.company_key, j.occurred_at,
                   json_extract(j.event, '$.kind') AS event_type,
                   json_extract(j.event, '$.report_id') AS stated_report_id
              FROM account_journal j
             WHERE j.account_id = ?
               AND json_extract(j.event, '$.kind') IN ('buy', 'sell')
               AND NOT EXISTS (SELECT 1 FROM account_voids v WHERE v.event_id = j.id)
        )
        SELECT t.*, substr(t.occurred_at, 1, 10) AS event_date,
               available.id AS available_report_id, substr(available.created_at, 1, 10) AS available_report_date,
               substr(available.created_at, 1, 10) = substr(t.occurred_at, 1, 10) AS same_day
          FROM trades t LEFT JOIN reports available ON available.id = (
               {research_queries.blind_report_at('t.company_key', 't.occurred_at')})
         ORDER BY t.occurred_at, t.event_id
    """, (account_id,))
    return [dict(row) for row in rows]
