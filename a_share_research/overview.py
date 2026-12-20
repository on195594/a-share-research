"""Compact read models shared by authenticated owner and assistant entry points."""
from collections import Counter, defaultdict
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import sqlite3

from a_share_research import capital_recommendations, db, reading, report, research_queries, stance
from a_share_research.core import stock_codes
from a_share_research.account import cycle_store
from a_share_research.account.reconciliation import money
from a_share_research.evidence import safe_url
from a_share_research.policy import account_view, models, registry as policies, research_cards, risk


def bound_scope(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT account_scope FROM account_books WHERE is_bound=1").fetchone()
    return row[0] if row else None


def holding_names(conn: sqlite3.Connection, account_id: str) -> dict:
    return dict(conn.execute("""
        SELECT c.value ->> '$.code', c.value ->> '$.name'
        FROM account_books p, json_each(p.cost_projection, '$.cycles') c
        WHERE p.account_id=? AND c.value ->> '$.name' != ''
    """, (account_id,)))


def _capital_names(conn, account_id, refs):
    names = holding_names(conn, account_id)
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
        parameters = research_queries.read_policy_version(conn, identity)['parameters']
    except research_queries.RequestError as exc:
        if exc.status == 404:
            return None
        raise
    if 'drawdown_halt_amount' not in parameters:
        return None
    drawdown = money(raw_drawdown)
    if risk.drawdown_halted(drawdown, parameters):
        limit = money(parameters['drawdown_halt_amount'])
        return f'已触发回撤停买线（资金池回落 {drawdown:.2f} 元 ≥ {limit:g} 元）：当时政策禁止新增买入，现有持仓不强迫卖出。'
    return None


def capital_recommendation(conn: sqlite3.Connection, account_scope: str | None, recommendation_id: int | None = None) -> dict:
    """Project a frozen recommendation and later ledger activity in the caller's read transaction."""
    return _capital_recommendation(conn, account_scope, account_view.active_activation(conn), recommendation_id)


def _capital_recommendation(conn: sqlite3.Connection, account_scope: str | None, activation: dict | None,
                            recommendation_id: int | None = None) -> dict:
    row = conn.execute("""
        SELECT r.id, r.request_id, r.close_day, r.created_at,
               r.snapshot, r.proposal, r.ruling,
               s.result AS simulation, s.error AS simulation_error,
               (SELECT account_id FROM account_books
                WHERE is_bound=1 AND account_scope=r.account_scope) AS account_id
        FROM capital_recommendations r LEFT JOIN capital_simulations s ON s.recommendation_id=r.id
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
    if count:
        trade_notice = f'快照后已入账 {count} 笔成交，本建议未计入，下次资金决定按最新账本计算'
    elif ledger_updated:
        trade_notice = '快照后账本有新入账变动，本建议未计入，下次资金决定按最新账本计算'
    else:
        trade_notice = None
    if ledger_updated:
        applicability = dict(status='ledger_changed', reason=trade_notice)
    elif changes and all(change['expired'] for change in changes):
        applicability = dict(status='expired', reason='这份建议的所有改变都已过有效期。')
    elif not snapshot.get('identity') or not snapshot.get('activation_id') or activation is None:
        applicability = dict(status='policy_unavailable', reason='无法核实原建议与当前生效政策，请先核对政策。')
    elif activation['id'] != snapshot['activation_id'] or activation['identity'] != snapshot['identity']:
        applicability = dict(status='policy_changed', reason='建议生成后政策已切换或重新启用，原裁决仅供复盘。')
    elif any(change['expired'] for change in changes):
        applicability = dict(status='partially_expired', reason='部分改变已过有效期。')
    else:
        applicability = dict(status='current', reason=None)
    result['recommendation'] = dict(
        id=row['id'], close_day=row['close_day'], created_at=row['created_at'], decision=proposal['decision'],
        keep_reason=proposal.get('keep_reason'), changes=changes, simulation=simulation,
        holdings=sorted(holdings, key=lambda h: h['action'] == 'keep'),
        cash_after=ruling['cash_after'], total_stop_risk_pct=ruling['total_stop_risk_pct'],
        policy_notice=_policy_notice(conn, snapshot),
        comparison=comparison, alternatives=alternatives, unknowns=unknowns,
        trade_notice=trade_notice, applicability=applicability, versus_previous=previous)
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
    '次日开盘价滑点与盘中实际成交价差',
)


def _executable_legs(legs: list[dict], changes: list[dict]) -> list[dict]:
    expiry = dict(enumerate(change['valid_until'] for change in changes for _ in change['legs']))
    counts = Counter()
    executable = []
    for leg in legs:
        if not leg['executed_shares']:
            continue
        signature = (leg['side'], leg['code'], int(leg['executed_shares']))
        occurrence = counts[signature]
        counts[signature] += 1
        executable.append(dict(side=leg['side'], code=leg['code'], shares=signature[2],
                               valid_until=expiry[leg['index']], occurrence=occurrence))
    return executable


def _owner_activity(conn: sqlite3.Connection, account_scope: str | None, records: list[dict],
                    nav_view: dict | None = None) -> tuple[dict, dict]:
    empty = dict(missing_reason='未绑定账本', latest_trade_date=None,
                 unmatched_trades=dict(count=0, total_amount=Decimal('0.00'), items=[]),
                 unexecuted_legs_count=0, pending_legs_count=0, execution_basis_gap=None, execution_basis_gap_reason=None)
    if not records:
        return empty | dict(missing_reason=None), {}
    account_row = conn.execute(
        "SELECT account_id FROM account_books WHERE is_bound=1 AND account_scope=?", (account_scope,),
    ).fetchone()
    if account_row is None or account_row[0] is None:
        return empty, {}
    account_id = account_row[0]

    earliest_as_of = min(datetime.fromisoformat(rec['as_of']).astimezone(db.SHANGHAI) for rec in records)
    trades = []
    for tr in conn.execute("""
        SELECT j.id, j.occurred_at, j.event
        FROM account_journal j
        JOIN account_batches b ON b.id = j.batch_id
        WHERE j.account_id = ?
          AND b.status = 'posted'
          AND j.event ->> '$.kind' IN ('buy', 'sell')
          AND NOT EXISTS (SELECT 1 FROM account_voids v WHERE v.event_id = j.id)
        ORDER BY j.occurred_at, j.id
    """, (account_id,)):
        occurred = datetime.fromisoformat(tr['occurred_at']).astimezone(db.SHANGHAI)
        if occurred <= earliest_as_of:
            continue
        event = json.loads(tr['event'])
        shares = int(event['shares'])
        price = Decimal(str(event['price']))
        trades.append(dict(occurred_at=occurred, date=occurred.date().isoformat(), side=event['kind'],
                           code=event['code'], price=price, remaining_shares=shares, matched_rec_ids=set()))

    root_legs = []
    root_index = {}
    for rec in records:
        as_of = datetime.fromisoformat(rec['as_of']).astimezone(db.SHANGHAI)
        for leg in rec['executable_legs']:
            valid_until = date.fromisoformat(leg['valid_until'])
            key = (rec['root_id'], leg['side'], leg['code'], leg['shares'], leg['occurrence'])
            if rec['repeat_of'] is None:
                entry = dict(rec_id=rec['id'], as_of=as_of, valid_until=valid_until, side=leg['side'],
                             code=leg['code'], shares=leg['shares'], remaining_shares=leg['shares'])
                root_legs.append(entry)
                root_index[key] = entry
            else:
                target = root_index[key]
                target['valid_until'] = max(target['valid_until'], valid_until)

    for leg in root_legs:
        for trade in trades:
            if leg['remaining_shares'] <= 0:
                break
            if trade['remaining_shares'] <= 0:
                continue
            if (trade['side'] == leg['side'] and trade['code'] == leg['code']
                    and leg['as_of'] < trade['occurred_at']
                    and trade['occurred_at'].date() <= leg['valid_until']):
                matched = min(leg['remaining_shares'], trade['remaining_shares'])
                leg['remaining_shares'] -= matched
                trade['remaining_shares'] -= matched
                trade['matched_rec_ids'].add(leg['rec_id'])

    unmatched = []
    for trade in trades:
        rem = trade['remaining_shares']
        if rem <= 0:
            continue
        amount = (Decimal(rem) * trade['price']).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        unmatched.append(dict(date=trade['date'], side=trade['side'], code=trade['code'], shares=rem, amount=amount))
    today = date.fromisoformat(db.now()[:10])
    pending_legs_count = sum(1 for leg in root_legs if leg['remaining_shares'] > 0 and leg['valid_until'] >= today)
    unexecuted_legs_count = sum(1 for leg in root_legs if leg['remaining_shares'] > 0 and leg['valid_until'] < today)
    if not trades:
        # Preserve the unmatched leg counts even when recommendation-level execution is unknown.
        return empty | dict(missing_reason='首份改变建议后缺少已入账成交记录',
                            pending_legs_count=pending_legs_count, unexecuted_legs_count=unexecuted_legs_count), {}

    by_root = defaultdict(list)
    for leg in root_legs:
        by_root[leg['rec_id']].append(leg)
    executions = {}
    for rec_id, legs in by_root.items():
        total = sum(leg['shares'] for leg in legs)
        matched = total - sum(leg['remaining_shares'] for leg in legs)
        if matched:
            status = 'executed' if matched == total else 'partial'
        else:
            status = 'pending' if any(leg['valid_until'] >= today for leg in legs) else 'unexecuted'
        executions[rec_id] = dict(status=status, matched_shares=matched, total_shares=total)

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
                latest_as_of = datetime.fromisoformat(latest_sim['as_of']).astimezone(db.SHANGHAI)
                legs_followed = executions.get(latest_sim['id'], {}).get('status') == 'executed'
                window_unmatched = any(
                    (trade['remaining_shares'] > 0 or trade['matched_rec_ids'] != {latest_sim['id']})
                    and latest_as_of < trade['occurred_at']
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
    return dict(missing_reason=None, latest_trade_date=trades[-1]['date'],
                unmatched_trades=unmatched_trades, unexecuted_legs_count=unexecuted_legs_count,
                pending_legs_count=pending_legs_count, execution_basis_gap=execution_basis_gap,
                execution_basis_gap_reason=execution_basis_gap_reason), executions


def _simulation_status(simulation: dict | None, executable: bool) -> str:
    if not executable:
        return '无可执行交易'
    if simulation is None or 'mark' not in simulation:
        return '待计值'
    counts = Counter(leg['status'] for leg in simulation['legs'])
    return '、'.join(f'{counts[key]} 笔{label}' for key, label in (
        ('filled', '已成交'), ('pending', '待成交'), ('unfilled', '未成交')) if counts[key])


def capital_scores(conn: sqlite3.Connection, account_scope: str | None, *, nav_view: dict | None = None) -> dict:
    """Sum each frozen book once: later changes on the same origin, shares and book cash are shown but not summed.

    Changes the owner left unexecuted are alternatives for one sum of money; adding each day's simulated
    difference would count the same holdings switch several times. Owner trade matching (including extended
    windows) also requires identical executable quantities. Historical selection and book totals do not.
    """
    rows, records = [], []
    seen_trades, seen_selection, books = {}, set(), {}
    totals = {'host': defaultdict(Decimal), 'ai': defaultdict(Decimal)}
    weighted_totals = {'host': defaultdict(Decimal), 'ai': defaultdict(Decimal)}
    bases = {'host': defaultdict(Decimal), 'ai': defaultdict(Decimal)}
    for row in conn.execute(f"""
        SELECT r.id, r.close_day, r.snapshot ->> '$.as_of' AS as_of,
               r.proposal -> '$.changes' AS changes, r.ruling -> '$.legs' AS legs,
               r.ruling -> '$.origin' AS origin_json,
               r.ruling -> '$.reductions' AS reductions, r.snapshot -> '$.holdings' AS holdings,
               r.snapshot ->> '$.total_assets' AS total_assets, r.snapshot ->> '$.cash' AS cash, s.result, s.error
        FROM capital_recommendations r LEFT JOIN capital_simulations s ON s.recommendation_id=r.id
        WHERE r.account_scope=? AND r.proposal ->> '$.decision'='change'
          AND {capital_recommendations.LATEST_PER_CLOSE_DAY}
        ORDER BY r.close_day, r.id
    """, (account_scope,)):
        legs = json.loads(row['legs'])
        changes = json.loads(row['changes'])
        holdings = json.loads(row['holdings'])
        ruling_for_origin = (
            {'origin': json.loads(row['origin_json'])}
            if row['origin_json'] is not None
            else {'legs': legs, 'reductions': json.loads(row['reductions'] or '{}')}
        )
        origin = capital_recommendations.recommendation_origin(ruling_for_origin)
        executable = _executable_legs(legs, changes)
        picks, trades = [], []
        for leg in executable:
            position = (leg['side'], leg['code'], holdings.get(leg['code'], {}).get('shares', 0))
            picks.append(position)
            trades.append((position, leg['shares']))
        selection_key = tuple(sorted(picks))
        trade_key = tuple(sorted(trades))
        trade_repeat, root_id = seen_trades.get(trade_key, (None, row['id']))
        if trade_key and trade_repeat is None:
            seen_trades[trade_key] = (row['close_day'], root_id)
        simulation = json.loads(row['result']) if row['result'] is not None else None
        selection_repeat = selection_key in seen_selection
        repeat_of = same_book_as = None
        # Only a valued executable change claims money. Selection and trade links span books.
        if selection_key and simulation is not None:
            seen_selection.add(selection_key)
            book = (origin, *capital_recommendations.book_key(dict(cash=row['cash'], holdings=holdings)))
            plans = books.setdefault(book, {})
            repeat_of = plans.get(selection_key)
            if plans and repeat_of is None:
                same_book_as = next(iter(plans.values()))
            plans.setdefault(selection_key, row['close_day'])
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
        rows.append(dict(id=row['id'], counted=counted, close_day=row['close_day'], legs=legs,
                         status=status, simulation=simulation, error=row['error'],
                         origin=origin, repeat_of=repeat_of, same_book_as=same_book_as, selection=selection))
        records.append(dict(id=row['id'], root_id=root_id, close_day=row['close_day'], as_of=row['as_of'],
                            repeat_of=trade_repeat, total_assets=row['total_assets'], simulation=simulation,
                            executable_legs=executable))
    owner_activity, executions = _owner_activity(conn, account_scope, records, nav_view=nav_view)
    execution_counts = Counter()
    execution_totals = defaultdict(lambda: defaultdict(Decimal))
    for item, rec in zip(rows, records, strict=True):
        if not rec['executable_legs']:
            execution = dict(status='no_trade')
        elif owner_activity['missing_reason']:
            execution = dict(status='unknown', reason=owner_activity['missing_reason'])
        else:
            execution = executions[rec['root_id']]
        item['execution'] = execution | dict(repeat_of=rec['repeat_of'])
        group = execution['status']
        execution_counts[group] += 1
        simulation = item['simulation']
        base_assets = Decimal(rec['total_assets'] or 0)
        item['share'] = Decimal(simulation['mark']['difference']) / base_assets * 100 if simulation and base_assets > 0 else None
        if not item['counted']:
            continue
        origin = item['origin']
        for horizon, mark in (simulation['checkpoints'] | {'latest': simulation['mark']}).items():
            diff = Decimal(mark['difference'])
            totals[origin][horizon] += diff
            execution_totals[group][horizon] += diff
            if base_assets > 0:
                weighted_totals[origin][horizon] += diff
                bases[origin][horizon] += base_assets
    weighted_mean_pct = {}
    for origin in ('host', 'ai'):
        means = {
            horizon: weighted_totals[origin][horizon] / bases[origin][horizon] * 100
            for horizon in weighted_totals[origin]
            if bases[origin][horizon] > 0
        }
        if means:
            weighted_mean_pct[origin] = means
    rows.reverse()
    return dict(rows=rows, totals={k: dict(v) for k, v in totals.items() if v},
                weighted_mean_pct=weighted_mean_pct,
                horizons=sorted({h for v in totals.values() for h in v} - {'latest'}),
                selection=[item for row in rows for item in row['selection']],
                owner_activity=owner_activity, execution_counts=dict(execution_counts),
                execution_totals={key: dict(amounts) for key, amounts in execution_totals.items()})


def _capital_research(conn, recommendation, decision_at):
    refs = recommendation.get('evidence_refs', {})
    adopted = set(refs.get('report_ids', ())) | set(refs.get('candidate_report_ids', ()))
    codes = dict.fromkeys(leg['code'] for change in recommendation['changes'] for leg in change['legs'])
    codes.update(dict.fromkeys(h['code'] for h in recommendation['holdings']))
    companies = {code: dict(code=code, reports=[], later_reports=[], disclosures=[]) for code in codes}
    for row in conn.execute(f"""
        SELECT r.id, r.company_key, r.name, r.verdict, COALESCE(u.finished_at, r.created_at) AS completed_at
        FROM reports r JOIN runs u ON u.id=r.run_id
        WHERE r.company_key IN (SELECT value FROM json_each(?)) AND {research_queries.BLIND_FORMAL_REPORT}
        ORDER BY completed_at DESC, r.id DESC
    """, (json.dumps(list(codes)),)):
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
        status = row['status']
    else:
        executable = any(leg['executed_shares'] for change in recommendation['changes'] for leg in change['legs'])
        execution = (dict(status='unknown', reason='已被同一收盘日的后续建议替代，未参与成交匹配')
                     if executable else dict(status='no_trade'))
        status = _simulation_status(recommendation['simulation'], executable)
    return dict(recommendation=recommendation, remaining_review_items=list(_reviewed_items(recommendation).values()),
                execution=execution,
                latest_trade_date=scores['owner_activity']['latest_trade_date'], simulation_status=status,
                companies=_capital_research(conn, recommendation, decision_at))


def _positions(conn, source, code: str | None = None):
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


def _saved_monitor(conn, evaluation_id=None):
    if evaluation_id is None:
        return account_view.latest_saved_monitor(conn)
    return account_view.saved_monitor(conn, evaluation_id)


def monitor_detail(conn, evaluation_id):
    try:
        saved = _saved_monitor(conn, evaluation_id)
    except policies.PolicyError as exc:
        raise research_queries.RequestError(str(exc), 409) from exc
    if saved is None:
        if conn.execute('SELECT 1 FROM policy_evaluations WHERE id=?', (evaluation_id,)).fetchone():
            raise research_queries.RequestError('绑定账户没有这份监控评估', 404)
        return {'id': evaluation_id, 'archived': True}
    return saved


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
    names = {k: v for k, v in holding_names(conn, account_id).items() if k in codes}
    if missing := sorted(codes - names.keys()):
        names.update(conn.execute(f"""SELECT company_key, max(name) FROM reports
            WHERE company_key IN ({','.join('?' * len(missing))}) AND name != '' GROUP BY company_key""", missing))
    return names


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


def _policy(saved, holding=None, *, current=False, stale_reason=None):
    if saved is None:
        return None
    result = saved['result']
    reference = {k: saved[k] for k in ('id', 'identity', 'activation_id', 'created_at')}
    reference.update(as_of=result['as_of'], account_version=saved['capture_context']['source']['account_version'],
                     path=f"/policy/evaluations/{saved['id']}", policy_path='/policy',
                     current=current, stale_reason=None if current else stale_reason)
    def issues(code):
        return {key: [item for item in result[key] if item['code'] == code] for key in ('escalations', 'data_gaps')}

    if holding is None:
        if not current:
            return reference | {'action_status': None, 'review_status': None, 'data_status': None,
                                'status_text': None, 'escalations': [], 'data_gaps': [], 'figures': None}
        return reference | {k: result[k] for k in ('action_status', 'review_status', 'data_status')} | {
            'status_text': models.monitor_status(saved.snapshot),
            **issues(None),
            'figures': account_figures(result['account'])}
    captured = next((h for h in result['holdings'] if h['cycle_id'] == holding['cycle_id']), None)
    if captured is None:
        return None
    if not current:
        return reference | {'stop_risk_pct': None, 'weight_pct': None, 'gain_pct': None,
                            'market_value': None, 'price': None, 'gain': None,
                            'stop_price': None, 'stop_distance_pct': None,
                            'escalations': [], 'data_gaps': []}
    value, shares, cost = captured['market_value'], captured['shares'], captured['cost_price']
    basis = shares * Decimal(str(cost)) if None not in (shares, cost) and cost else None
    price = Decimal(str(value)) / shares if value is not None and shares else None
    # A zero line is the benchmark sleeve's placeholder, not a price to watch.
    stop = Decimal(str(captured.get('stop_loss_15') or 0)) or None
    return reference | {'stop_risk_pct': captured['stop_risk_pct'],
                        'weight_pct': captured['portfolio_weight_pct'],
                        'market_value': value,
                        'price': price,
                        'stop_price': stop,
                        'stop_distance_pct': _pct(price, stop) - 100 if price and stop else None,
                        'gain': Decimal(str(value)) - basis if value is not None and basis is not None else None,
                        'gain_pct': _pct(value, basis) - 100 if value is not None and basis is not None else None,
                        **issues(captured['code'])}


def _pct(part, whole):
    return float(Decimal(str(part)) / Decimal(str(whole)) * 100)


def account_figures(account):
    """The evaluation's own valuation of the account; None where it could not value it."""
    # Evaluations saved before the ledger valued cash carry neither ledger_cash nor always a risk policy.
    total, cash = account['portfolio_value'], account.get('ledger_cash')
    return {'total_assets': total, 'cash': cash,
            'cash_pct': _pct(cash, total) if None not in (total, cash) and Decimal(str(total)) > 0 else None,
            'stock_value': account.get('stock_market_value'), 'stock_pct': account.get('stock_weight_pct'),
            'stop_risk': account.get('total_stop_risk'), 'stop_risk_pct': account['total_stop_risk_pct'],
            'stop_risk_limit_pct': (account.get('risk_policy') or {}).get('max_portfolio_risk_pct'),
            'priced_at': account['portfolio_value_as_of']}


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


def _company(conn, code, held, position, saved, history, *, monitor_current=False, stale_reason=None, decision_at=None):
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
        gaps.append('暂无通过复核的研究报告')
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

    policy = _policy(saved, position, current=monitor_current, stale_reason=stale_reason) if position else None
    if research:
        # The evaluation's price keeps both distances on one quote; the line is the one an add must reach.
        threshold = stance.add_threshold(card, date.fromisoformat(db.now()[:10]))
        price = policy and policy.get('price')
        research.update(add_threshold=threshold,
                        add_distance_pct=_pct(price, threshold) - 100 if price and threshold else None)
    if position and not position['theses'] and not benchmark:
        gaps.append('本次持仓周期缺少在仓论点')
    if held and policy is None and not benchmark:
        gaps.append('本次持仓周期暂无可引用的监控评估')
    return dict(code=code, name=card['name'] if card else (position or {}).get('name'), path=path,
                evidence_path=f'{path}#evidence-{code}',
                held=held, position=position, research=research, holdings_research=holdings_research,
                announcements=_announcements(events, reviews, path, decision_at=decision_at),
                policy=policy, gaps=gaps)


@dataclass(frozen=True)
class _AccountState:
    activation: dict | None
    current: dict | None
    account: dict | None
    gaps: list[str]
    positions: dict
    saved: policies.Evaluation | None
    monitor_current: bool
    stale_reason: str | None

    def company(self, conn, code, history, *, decision_at=None):
        held = code in self.current['codes'] if self.current else None
        return _company(conn, code, held, self.positions.get(code), self.saved, history,
                        monitor_current=self.monitor_current, stale_reason=self.stale_reason, decision_at=decision_at)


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
        return _AccountState(activation, None, None, [str(exc)], {}, None, False, None)
    gaps.extend(current['policy_gaps'])
    source = current['source']
    if not source:
        return _AccountState(activation, current, None, gaps, {}, None, False, None)
    account_id = source['account_id']
    opening = conn.execute('SELECT opened_at FROM account_books WHERE account_id=?', (account_id,)).fetchone()
    account = dict(path='/policy#policy-source', opened_at=opening['opened_at'],
                   **_account_context(conn, source), **_receipt_refs(conn, account_id))
    positions = _positions(conn, source, code)
    saved, monitor_current, stale_reason = None, False, None
    try:
        saved = _saved_monitor(conn)
    except policies.PolicyError as exc:
        gaps.append(str(exc))
    else:
        if saved is None:
            gaps.append('暂无绑定账户的已保存监控评估')
        else:
            monitor_current = account_view.is_current_monitor(saved, watermarks=source, activation=activation)
            stale_reason = account_view.monitor_stale_reason(saved, watermarks=source, activation=activation)
    return _AccountState(activation, current, account, gaps, positions, saved, monitor_current, stale_reason)


def _portfolio(conn, state, *, decision_at=None):
    codes = state.current['codes'] if state.current else None
    history = research_queries.ScanHistory(conn) if codes else None
    holdings = None if codes is None else [state.company(conn, code, history, decision_at=decision_at) for code in codes]
    if holdings:
        # Largest position first; holdings the evaluation could not weigh go last, by code.
        holdings.sort(key=lambda c: (
            -Decimal(str(weight)) if (c['policy'] or {}).get('current') and (weight := c['policy'].get('weight_pct')) is not None else 1,
            c['code']))
    return dict(account=state.account,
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


def _decision_attention(saved, reviewed, decision_at):
    """Current alerts annotated with the decision's responses, and the review items no alert matches."""
    if saved is None:
        return None, list(reviewed.values())
    snapshot = saved.snapshot
    assert snapshot is not None
    groups = models.monitor_attention_groups(snapshot)
    after_decision = research_queries.aware_shanghai(snapshot.as_of) > decision_at
    matched = set()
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
                elif after_decision and not isinstance(signal, models.DataGap):
                    notes.append(dict(who=subject, after_decision=True))
            if notes:
                row['decision_notes'] = notes
            alerts[group].append(row)
    return alerts, [item for key, item in reviewed.items() if key not in matched]


def attention(saved):
    """The saved evaluation's alerts grouped by urgency, worded as the evaluation page words them."""
    if saved is None:
        return None
    snapshot = saved.snapshot if isinstance(saved, policies.Evaluation) else models.MonitorSnapshot.model_validate(saved['result'])
    groups = models.monitor_attention(snapshot)
    return {k: [{'who': who, 'text': text} for who, text in groups[k]] for k in ('urgent', 'review', 'watch')}


def company_overview(conn: sqlite3.Connection, code: str, *, history=None) -> dict:
    try:
        code = stock_codes.normalize_key(code)
    except ValueError as exc:
        raise research_queries.RequestError(str(exc)) from exc
    with _read_transaction(conn):
        state = _account_state(conn, code)
        if history is None:
            history = research_queries.ScanHistory(conn)
        return state.company(conn, code, history) | {'account': state.account, 'account_gaps': state.gaps}


def portfolio_overview(conn: sqlite3.Connection) -> dict:
    with _read_transaction(conn):
        state = _account_state(conn)
        return _portfolio(conn, state) | {'attention': attention(state.saved if state.monitor_current else None)}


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
        if decision_at is None:
            return view | {'attention': attention(saved)}
        alerts, remaining = _decision_attention(saved, _reviewed_items(recommendation), decision_at)
        if remaining:
            view['remaining_review_items'] = remaining
        return view | {'attention': alerts}


def _account_context(conn, source):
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
            raise policies.PolicyError('同一记录时点的资产观察与入账快照金额冲突')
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


def holdings_snapshot(conn: sqlite3.Connection, code: str, *, frozen_at: str) -> dict:
    """Project the accepted position from stored records. Both held and unheld require a verified ledger binding."""
    code = stock_codes.normalize_key(code)
    snapshot = {'code': code, 'frozen_at': frozen_at}
    try:
        current = account_view.verified_current(conn, gap_code=code)
    except policies.PolicyError as exc:
        return snapshot | {'status': 'unverified', 'reason': str(exc)}
    source = current['source']
    account = _account_context(conn, source)
    snapshot |= {'account': account, 'policy_gaps': current['policy_gaps']}
    if code not in current['codes']:
        return snapshot | {'status': 'unheld'}
    position = _positions(conn, source, code).get(code)
    if position is None:
        return snapshot | {'status': 'unverified', 'reason': '账本显示在仓，但持仓周期投影缺少该公司'}
    try:
        held_days = (datetime.fromisoformat(frozen_at).date() - date.fromisoformat(str(position['buy_date'])[:10])).days
    except (TypeError, ValueError):
        held_days = None
    gaps = [] if position['theses'] else ['本次持仓周期缺少在仓论点']
    try:
        current_saved = account_view.current_monitor(conn, watermarks=source)
        monitor = _policy(current_saved, position, current=True)
    except policies.PolicyError as exc:
        monitor, gaps = None, gaps + [str(exc)]
    if monitor is None:
        gaps.append('本次持仓周期暂无可引用的监控评估')
    close = research_queries.closing_prices(conn, codes=[code]).get(code) or {'last_close': None, 'last_close_date': None}
    try:
        asset = _latest_asset(conn, account['account_id'])
    except policies.PolicyError as exc:
        return snapshot | {'status': 'unverified', 'reason': str(exc)}
    weight = _weight(position, close, asset)
    if weight['weight_pct'] is None:
        gaps.append(f"仓位权重缺失：{weight['reason']}")
    return snapshot | {
        'status': 'held',
        'position': {k: position[k] for k in ('cycle_id', 'name', 'shares', 'cost_price', 'buy_date')}
                    | {'holding_days': held_days, 'revision_version': position['revision_version'], 'theses': position['theses']},
        'monitor': {'evaluation_id': monitor['id'], 'as_of': monitor['as_of'],
                    'stop_risk_pct': monitor['stop_risk_pct']} if monitor else None,
        'weight': weight, 'gaps': gaps}
