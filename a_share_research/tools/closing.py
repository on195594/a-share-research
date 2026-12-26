"""The evening after a close: disclosures, one evaluation of the holdings, the capital decision, then one message.

Each call moves the run as far as finished work allows. Facts stay in their own tables; the run keeps only how far it
got, so pages never read it.
"""
from collections.abc import Callable
from datetime import datetime, timedelta
import os
from urllib.parse import urlsplit

from a_share_research import capital_recommendations, capital_snapshot, daily_review, db, market, overview, scans, service
from a_share_research.account import LedgerError
from a_share_research.core.market_data import MarketDataError
from a_share_research.policy import account_view, registry
from a_share_research.tools import advisor_text

# Past these the message goes out and names what is missing. The last trigger of the evening comes after both.
SCAN_WAIT = timedelta(minutes=30)
DECISION_WAIT = timedelta(minutes=90)
EVALUATION_ATTEMPTS = 3


def _closes(conn) -> list[str]:
    account = account_view.bound_account_id(conn)
    opened, = conn.execute('SELECT opened_at FROM account_books WHERE account_id=?', (account,)).fetchone()
    days = capital_snapshot.trading_days(opened, datetime.fromisoformat(db.now()), market.CloseHistory())
    return [day.isoformat() for day in sorted(days)]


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
    if trading:
        if 'evaluation_id' not in progress and progress.get('attempts', 0) < EVALUATION_ATTEMPTS:
            try:
                note(evaluation_id=evaluate(row)['id'], evaluation_error=None)
            except (registry.PolicyError, LedgerError, MarketDataError) as exc:
                note(attempts=progress.get('attempts', 0) + 1, evaluation_error=market.redact_error(exc))
                if progress['attempts'] < EVALUATION_ATTEMPTS:
                    return None
        if 'decision_requested' not in progress:
            # Asked once an evening: a failed decision is reported, not paid for again.
            error = None
            try:
                service.request_capital_decision(conn, ctx.principal)
            except (registry.PolicyError, LedgerError, service.RequestError, MarketDataError) as exc:
                error = market.redact_error(exc)
            note(decision_requested=True, decision_error=error)
        with db.transaction(conn, immediate=False):
            task = capital_recommendations.latest_task(conn, overview.bound_scope(conn), day)
        if task is not None and task['status'] in ('queued', 'running') and waited < DECISION_WAIT:
            return None
    return _message(ctx, row, progress, closes if trading else None)


def _origin() -> str:
    url = urlsplit(os.environ.get('PUBLIC_BASE_URL', ''))
    return f'https://{url.netloc}' if url.scheme == 'https' and url.hostname and url.username is None else ''


def _message(ctx, row, progress, closes) -> tuple[str, dict]:
    conn, day = ctx.connection, row['slot']
    with db.transaction(conn):
        if row['scan_id'] is None:
            row = service.scheduled_run(conn, ctx.principal, row['id'])
        unfinished = scans.completed_view(conn, row['scan_id']) is None
        found = [scans.view(conn, scan) for scan in service.undelivered_scans(conn, ctx.principal, row)]
        if unfinished:
            # Leave it for the next message instead of marking it delivered with this one.
            conn.execute('UPDATE scheduled_runs SET scan_id=NULL WHERE id=?', (row['id'],))
    try:
        held = set(account_view.current(conn, ctx.principal)['codes'])
    except registry.PolicyError:
        held = None
    with db.transaction(conn, immediate=False):
        state = service.previous_schedule_state(conn, row)
        sections = []
        if closes:
            scope, account = overview.bound_scope(conn), account_view.bound_account_id(conn)
            review = daily_review.read(conn, scope, account, day, closes[:-1])
            names = overview.code_names(conn, account, review['codes'])
            sections += [advisor_text.decision_text(review['decision'], names, progress.get('decision_error')),
                         advisor_text.reminder_text(review['evaluation'], names, progress.get('evaluation_error'))]
        disclosures = advisor_text.scan_text(found, held)
        if unfinished:
            disclosures = '\n'.join(filter(None, (disclosures, '- 今晚的公告扫描未完成，结果并入下次消息')))
        if disclosures:
            sections.append('公告与研究：\n' + disclosures)
        if progress.get('evaluation_id'):
            prompts = {'|'.join(str(v) for v in (p['code'], *(p['evidence'].get(k) for k in ('report_id', 'stance_action', 'v2_zone')))): p
                       for p in registry.evaluation(conn, ctx.principal, progress['evaluation_id'])['result']['review_prompts']
                       if p['kind'] == 'research_opportunity'}
            seen = set(state.get('seen', []))
            state = {'seen': sorted(prompts)}
            if new := [p['detail'] for key, p in prompts.items() if key not in seen]:
                # The first sentence carries the signal; its caveats and checkpoints stay on the research page.
                sections.append('建仓机会（研究信号，不等于资金决定采纳）：\n' + '\n'.join(f"- {detail.split('。')[0]}" for detail in new))
    if not sections:
        return '', state
    if origin := _origin():
        sections.append(f'复盘：{origin}/account/nav?day={day}#daily' if closes else f'研究：{origin}/research-library')
    return '\n\n'.join([f'📊 {"收盘复盘" if closes else "公告更新"} {day[5:]}', *sections]) + '\n', state
