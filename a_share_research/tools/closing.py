"""The evening after a close: disclosures, one evaluation of the holdings, reviews of those in question, a capital
decision when something it rests on is new, then one message.

Each call moves the run as far as finished work allows. Facts stay in their own tables; the run keeps only how far it
got, so pages never read it.
"""
from collections.abc import Callable
from datetime import date, datetime, timedelta
import json
import logging
import os
from urllib.parse import urlsplit

from a_share_research import (
    capital_execution, capital_recommendations, capital_snapshot, daily_review, db, market, overview, ready_set, research_queries, scans,
    service,
)
from a_share_research.account import LedgerError, position_store
from a_share_research.core.market_data import MarketDataError
from a_share_research.policy import account_view, domain, models, registry
from a_share_research.report import BlindSecondCheckRun
from a_share_research.tools import advisor_text

log = logging.getLogger(__name__)

# Past these the message goes out and names what is missing. The last trigger of the evening comes after both.
SCAN_WAIT = timedelta(minutes=30)
REVIEW_WAIT = timedelta(minutes=60)
DECISION_WAIT = timedelta(minutes=90)
EVALUATION_ATTEMPTS = 3
# Reminders that ask whether a holding is still worth owning. They stand for weeks, so each company is researched
# again only after this many closes without any blind run.
REVIEW_SIGNALS = {'price_stop_1', 'price_stop_2', 'l3_review_due', 'alert_review_due'}
REVIEW_COOLDOWN = 10


def _closes(conn) -> list[str]:
    account = account_view.bound_account_id(conn)
    opened, = conn.execute('SELECT opened_at FROM account_books WHERE account_id=?', (account,)).fetchone()
    days = capital_snapshot.trading_days(opened, datetime.fromisoformat(db.now()), market.CloseHistory())
    return [day.isoformat() for day in sorted(days)]


def _trade_days(conn, account: str) -> list[str]:
    events = (json.loads(row['event']) for row in position_store.active_journal(conn, account))
    return sorted(e['occurred_at'][:10] for e in events if e['kind'] in ('buy', 'sell'))


def ledger_reminder(conn, day: str) -> str:
    """Ask before the evening message for trades the ledger may lack, only on a day that had advice to act on."""
    if _closes(conn)[-1] != day:
        return ''
    account = account_view.bound_account_id(conn)
    unposted = conn.execute("SELECT id, status, created_at FROM account_batches WHERE account_id=? ORDER BY id DESC LIMIT 1", (account,)).fetchone()
    if unposted is not None and unposted['status'] != 'posted' and unposted['created_at'][:10] == day:
        return f"🧾 对账回执 #{unposted['id']} 还没入账。21:00 前补好，今晚的收盘复盘才会按最新持仓计算。\n"
    if day in _trade_days(conn, account):
        return ''
    scope = overview.bound_scope(conn)
    records = [rec for _, rec in capital_execution.changes(conn, scope)]
    advice = next((rec for rec in reversed(records) if rec['close_day'] < day
                   and any(leg['valid_until'] >= day for leg in rec['executable_legs'])), None)
    if not advice:
        return ''
    text = '🧾 账本里没有今天的成交。如果今天买卖过，请在 21:00 前入账，今晚的收盘复盘才会按最新持仓计算；没有就不用管。'
    matches = capital_execution.match(conn, scope, records)
    done = {f['code'] for f in matches.fills(advice) if f['filled'] >= f['shares']}
    answered = capital_recommendations.latest_responses(conn, advice['id'])
    codes = [leg['code'] for leg in advice['executable_legs']
             if leg['valid_until'] >= day and leg['code'] not in done and leg['code'] not in answered]
    if codes:
        text += f"若未按建议 #{advice['id']} 操作，可按证券代码回复原因（{'、'.join(codes)}）。"
    return text + '\n'


def _held(conn) -> set[str]:
    try:
        return set(account_view.current_holding_codes(conn, allow_unconfigured=True))
    except registry.PolicyError:
        return set()


def _in_question(signals) -> list[models.Escalation]:
    return [e for e in signals if e.reason_code in REVIEW_SIGNALS]


def _review_holdings(conn, day: str, closes: list[str], evaluation_id: int) -> list[int]:
    """Only the initial monitor can dispatch a review. Never pass a position or reminder to the researcher."""
    saved = account_view.current_monitor(conn)
    if saved is None or saved['id'] != evaluation_id or saved.snapshot is None:
        return []
    signals = list(models.reminded_escalations(saved.snapshot))
    names = {h.code: h.name for h in saved.snapshot.holdings if h.code != domain.BENCHMARK}
    codes = {e.code for e in _in_question(signals)} | models.thesis_alert_codes(signals)
    recent, since = research_queries.recent_blind_run_days(conn), closes[-REVIEW_COOLDOWN:][0]
    return [research_queries.enqueue_blind_run(conn, f'{db.HOLDING_REVIEW}{day}-{code}', code=code, name=names[code],
                                               run_request=BlindSecondCheckRun())
            for code in sorted(names.keys() & codes) if recent.get(code, '') < since]


def _unchanged_since(conn, day: str) -> int | None:
    """The last decision when nothing it rests on is new: research on a holding, a reminder that questions one, or cash
    moved in or out. A price that only moved is not new, or every evening would reopen the same decision."""
    last = conn.execute('SELECT id, snapshot FROM capital_recommendations WHERE account_scope=? ORDER BY id DESC LIMIT 1',
                        (overview.bound_scope(conn),)).fetchone()
    saved = account_view.closing_evaluation(conn, day)
    if last is None or saved is None or saved.snapshot is None:
        return None  # Without this evening's reminders nobody can say that nothing is new.
    snapshot = json.loads(last['snapshot'])
    answered = {tuple(item['dedup_key']) for item in snapshot.get('review_items') or ()}
    if {e.dedup_key for e in _in_question(models.reminded_escalations(saved.snapshot))} - answered:
        return None
    if _held(conn) & _unread(conn, last['id']).keys():
        return None
    posted = snapshot.get('posted_batch_id') or 0
    if any(row['batch_id'] > posted and json.loads(row['event'])['kind'] in ('deposit', 'withdrawal')
           for row in position_store.active_journal(conn, account_view.bound_account_id(conn))):
        return None
    return last['id']


def advance(ctx, row, progress: dict, evaluate: Callable) -> tuple[str, dict] | None:
    """Return the message and delivery state, or None while a queued step is still running."""
    conn, day = ctx.connection, row['slot']
    waited = datetime.fromisoformat(db.now()) - datetime.fromisoformat(row['created_at'])

    def note(**values):
        progress.update(values)
        service.save_schedule_result(conn, row['id'], progress)

    if service.scheduled_scan(conn, ctx.principal, row) is None and waited < SCAN_WAIT:
        return None
    closes = _closes(conn)
    trading = closes[-1] == day
    if trading and 'decision_requested' not in progress:
        # The evaluation and the decision both read research, so a holding under review is settled before either.
        def reviewing():
            return waited < REVIEW_WAIT and _held(conn) & research_queries.active_blind_codes(conn)

        if reviewing():
            return None
        if 'evaluation_id' not in progress and progress.get('attempts', 0) < EVALUATION_ATTEMPTS:
            try:
                note(evaluation_id=evaluate(row)['id'], evaluation_error=None)
            except (registry.PolicyError, LedgerError, MarketDataError) as exc:
                note(attempts=progress.get('attempts', 0) + 1, evaluation_error=market.redact_error(exc))
                if progress['attempts'] < EVALUATION_ATTEMPTS:
                    return None
        if 'evaluation_id' in progress and 'reviews' not in progress:
            with db.transaction(conn):
                initial = progress['evaluation_id']
                note(review_evaluation_id=initial, reviews=_review_holdings(conn, day, closes, initial))
        if reviewing():
            return None
        if 'evaluation_id' in progress and 'refreshed' not in progress:
            # Otherwise the evaluation, the decision and the message would rest on different reports.
            refreshed = False
            saved = account_view.closing_evaluation(conn, day)
            if saved is not None and saved.blind_report_ids != research_queries.blind_report_ids(conn):
                try:
                    note(evaluation_id=evaluate(row, again=True)['id'])
                    refreshed = True
                except (registry.PolicyError, LedgerError, MarketDataError) as exc:
                    log.warning('Closing %s kept its first evaluation: %s', day, market.redact_error(exc))
            note(refreshed=refreshed)
        if (unchanged := _unchanged_since(conn, day)) is not None:
            note(decision_requested=False, unchanged_since=unchanged)
        else:
            # Asked once an evening: a failed decision is reported, not paid for again until the next one.
            error = None
            try:
                service.request_capital_decision(conn, ctx.principal)
            except (registry.PolicyError, LedgerError, service.RequestError, MarketDataError) as exc:
                error = market.redact_error(exc)
            note(decision_requested=True, decision_error=error)
    if trading:
        with db.transaction(conn, immediate=False):
            task = capital_recommendations.latest_task(conn, overview.bound_scope(conn), day)
        if task is not None and task['status'] in ('queued', 'running') and waited < DECISION_WAIT:
            return None
    if waited < REVIEW_WAIT and any(r['status'] in ('queued', 'running') for r in scans.untold_reviews(conn)):
        return None
    with db.transaction(conn):
        if row['scan_id'] is None:
            row = service.scheduled_run(conn, ctx.principal, row['id'])
        # What this message covers is settled here; reading it again needs neither the market calendar nor a scan.
        # A review that ends later belongs to the next message, whoever reads this one again.
        progress.update(scans=service.undelivered_scans(conn, ctx.principal, row),
                        owed={str(r['id']): r['status'] in ('done', 'failed') for r in scans.untold_reviews(conn)},
                        earlier=daily_review.streak_closes(conn, closes[:-1]) if trading else None)
        if scans.completed_view(conn, row['scan_id']) is None:
            # Leave it for the next message instead of marking it delivered with this one.
            conn.execute('UPDATE scheduled_runs SET scan_id=NULL WHERE id=?', (row['id'],))
            row = service.scheduled_run(conn, ctx.principal, row['id'])
    return _message(ctx, row, progress)


def refresh(ctx, row) -> tuple[str, dict] | None:
    """Word an undelivered message again from local records: what it said may have stopped applying since."""
    progress = json.loads(row['result'] or '{}')
    # A message from before 2026-12-28 did not record what it covers and stays as it was worded.
    return _message(ctx, row, progress) if 'earlier' in progress else None


def _unread(conn, recommendation_id: int) -> dict[str, int]:
    """Companies whose newest report was published after everything the decision could cite."""
    as_of, raw = conn.execute("SELECT snapshot ->> '$.as_of', snapshot -> '$.evidence_refs' FROM capital_recommendations "
                              "WHERE id=?", (recommendation_id,)).fetchone()
    refs = json.loads(raw)
    # Report numbers follow publication, so they order a report against the freeze where clocks can tie or cross.
    last = max((*refs.get('report_ids', ()), *refs.get('candidate_report_ids', ())), default=None)
    since = '9999' if last is not None else as_of[:10]  # It cited nothing, so no report of that day was in it.
    return dict(conn.execute(
        "SELECT r.company_key, max(r.id) FROM reports r JOIN runs u ON u.id=r.run_id "
        f"WHERE {research_queries.BLIND_FORMAL_REPORT} AND (r.id > ? OR COALESCE(u.finished_at, r.created_at) >= ?) "
        "GROUP BY r.company_key", (last, since)))


def _still_current(conn, prompt: dict) -> bool:
    card = research_queries.card_or_none(conn, prompt['code'])
    return card is not None and card['report_id'] == prompt['evidence']['report_id'] and card['status'] == '有效'


def _confidence(conn, prompt: dict, day: str) -> str:
    card = dict(code=prompt['code'], report_id=prompt['evidence']['report_id'])
    return ready_set.period_evidence(conn, card, date.fromisoformat(day)).confidence(prompt['evidence']['close'])


def _origin() -> str:
    url = urlsplit(os.environ.get('PUBLIC_BASE_URL', ''))
    return f'https://{url.netloc}' if url.scheme == 'https' and url.hostname and url.username is None else ''


def _message(ctx, row, progress) -> tuple[str, dict]:
    conn, day = ctx.connection, row['slot']
    trading, unfinished = progress['earlier'] is not None, row['scan_id'] is None
    found = [scans.view(conn, scan) for scan in progress['scans']]
    try:
        held = set(account_view.current(conn, ctx.principal)['codes'])
    except registry.PolicyError:
        held = None
    with db.transaction(conn, immediate=False):
        state = service.previous_schedule_state(conn, row)
        owed = progress.get('owed', {})
        # Worded as they stand now, but only what had finished when this message was first ready counts as told: if an
        # earlier wording is the one that went out, a result is repeated the next evening rather than lost.
        outcomes = [scans.review_outcome(conn, scans.retried_as(conn, int(run))) for run in owed]
        sections, opportunities = [], None
        if trading:
            scope, account = overview.bound_scope(conn), account_view.bound_account_id(conn)
            review = daily_review.read(conn, scope, account, day, progress['earlier'])
            names = overview.code_names(conn, account, review['codes'])
            # The review is a record of the day; whether it still holds is asked of the rules every page uses.
            decision, stale, outside, behind = review['decision'], None, [], []
            if 'id' in decision:
                advice = overview.capital_recommendation(conn, scope, decision['id'])['recommendation']
                # The ruling lists sales first; the live legs (including fills) follow proposal order.
                legs = [leg for change in advice['changes'] for leg in change['legs']]
                decision = decision | dict(stale_reason=advice['applicability']['reason'],
                                           legs=[legs[leg['index']] for leg in decision['legs']])
                unread = _unread(conn, decision['id'])
                # Research still running matters where the decision holds or buys.
                running = ((held or set()) | {leg['code'] for leg in decision['legs'] if leg['side'] == 'buy'}
                           ) & research_queries.active_blind_codes(conn)
                named = overview.code_names(conn, account, unread.keys() | running)
                for code in sorted(unread.keys() | running):
                    marks = ([f'报告 #{unread[code]}'] if code in unread else []) + (['研究中'] if code in running else [])
                    outside.append(f"{named.get(code, code)}（{'，'.join(marks)}）")
            elif (unchanged := progress.get('unchanged_since')) is not None:
                advice = overview.capital_recommendation(conn, scope, unchanged)['recommendation']
                reason = '无法核实原建议，请先核对。' if advice is None else advice['applicability']['reason']
                decision = decision | dict(stale_reason=reason)
            if (saved := account_view.closing_evaluation(conn, day)) is not None:
                stale = account_view.monitor_stale_reason(saved, watermarks=account_view.account_watermarks(conn),
                                                          activation=account_view.active_activation(conn))
                # The fast worker may have replaced a stale monitor while the decision waited in the queue.
                if 'review_evaluation_id' in progress:
                    progress.update(evaluation_id=saved['id'], refreshed=saved['id'] != progress['review_evaluation_id'])
                latest = research_queries.blind_report_ids(conn)
                late = {item['code'] for item in (saved.monitoring.get('research') or {}).get('holdings', ())
                        if item['report_id'] != latest.get(item['code'])}
                named = overview.code_names(conn, account, late)
                behind = [named.get(code, code) for code in sorted(late)]
                if stale is None:
                    # A newer report has withdrawn the one this signal was read from.
                    opportunities = [p for p in saved.monitoring['review_prompts'] if p['kind'] == 'research_opportunity'
                                     and _still_current(conn, p)]
            sections += [advisor_text.decision_text(decision, names, progress.get('decision_error'), outside,
                                                    progress.get('unchanged_since'))
                         + '\n' + advisor_text.ledger_line(_trade_days(conn, account), day, decided='id' in decision),
                         advisor_text.reminder_text(review['evaluation'] | dict(stale_reason=stale), names,
                                                    progress.get('evaluation_error'), behind)]
        disclosures = advisor_text.scan_text(found, held, outcomes)
        if unfinished:
            disclosures = '\n'.join(filter(None, (disclosures, '- 今晚的公告扫描未完成，结果并入下次消息')))
        if disclosures:
            sections.append('公告与研究：\n' + disclosures)
        if opportunities is not None:
            prompts = {'|'.join(str(v) for v in (p['code'], *(p['evidence'].get(k) for k in ('report_id', 'stance_action', 'v2_zone')))): p
                       for p in opportunities}
            seen = set(state.get('seen', []))
            state = state | {'seen': sorted(prompts)}
            if new := [p for key, p in prompts.items() if key not in seen]:
                # The first sentence carries the signal; its caveats and checkpoints stay on the research page.
                sections.append('建仓机会（研究信号，不等于资金决定采纳）：\n' + '\n'.join(
                    f"- {p['detail'].split('。')[0]}；{_confidence(conn, p, day)}" for p in new))
    # Recorded as told once this message is acknowledged; until then the next message still owes them.
    state = state | {'reviews': [int(run) for run, finished in owed.items() if finished]}
    if not sections:
        return '', state
    if origin := _origin():
        sections.append(f'复盘：{origin}/account/nav?day={day}#daily' if trading else f'研究：{origin}/research-library')
    return '\n\n'.join([f'📊 {"收盘复盘" if trading else "公告更新"} {day[5:]}', *sections]) + '\n', state
