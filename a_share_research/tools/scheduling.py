"""Principal-scoped scheduled captures and delivery acknowledgements."""
from datetime import date, datetime, time, timedelta
from functools import partial
import json
import logging

from a_share_research import batches, db, event_discovery, fs_atomic, gate, scans, service, stop_acknowledgements
from a_share_research.account.ledger import LedgerError
from a_share_research.core.market_data import ProviderTransportError
from a_share_research.market import redact_error
from a_share_research.policy import account_view, models, registry, service as policy_service
from a_share_research.tools import Context, ToolError, advisor_text, closing, domain_error

log = logging.getLogger(__name__)


def _describe_batch(batch):
    status = batch['status']
    return f"批次 #{batch['id']}（{batches.STATUS_LABELS.get(status, status)}）"


def _batch_event(batch, now):
    status = batch['status']
    if status == 'failed':
        return 'failed'
    if status in ('frozen', 'tracking', 'closed'):
        return 'completed_with_gaps' if batch['error'] or batch['research_gaps'] else None
    if now - datetime.fromisoformat(batch['created_at']) > timedelta(hours=48):
        return 'stuck'
    return None


def _annual_message(year, event, batch):
    head = f"【年度初筛】{year} {_describe_batch(batch)}"
    if event == 'failed':
        lines = [f"{head}失败：{batch['error'] or '未记录原因'}。可通过研究工具手动重开年度批次。"]
    elif event == 'stuck':
        lines = [f"{head}创建超过 48 小时仍未完成，请查看 Research 服务。"]
    else:
        lines = [f"{head}冻结于 {batch['frozen_at'][:16]}，基准日 {batch['as_of']}。"]
        if batch['error']:
            lines.append(f"批次备注：{batch['error']}")
    lines.extend(f"盲研缺口：{gap}" for gap in batch['research_gaps'])
    lines.append('详情见批次页。')
    return '\n'.join(lines) + '\n'


def _annual_status(conn, slot, previous):
    year = slot[:4]
    batch = service.annual_batch(conn, year)['batch']
    if batch is None:
        return '', previous
    event = _batch_event(batch, datetime.fromisoformat(db.now()))
    if event is None:
        return '', previous
    key = f"{batch['id']}:{event}"
    seen = previous.get('seen', [])
    if key in seen:
        return '', previous
    return _annual_message(year, event, batch), {'seen': [*seen, key]}


_SLOT_FORMAT = {
    'stop_alert': 'YYYY-MM-DDTHH:MM（5 分钟整点）', 'ledger_check': 'YYYY-MM-DD',
    'closing': 'YYYY-MM-DD（当日 21:00 起受理）', 'advisor_weekly': 'GGGG-Www',
    'annual_submit': 'YYYY-MM-DD', 'annual_status': 'YYYY-MM-DDTHH',
}


def _slot_start(job, slot, now):
    try:
        if job in ('stop_alert', 'annual_status'):
            start = datetime.fromisoformat(slot)
            canonical = start.isoformat(timespec='hours' if job == 'annual_status' else 'minutes')
            if start.tzinfo is not None or start.minute % 5:
                raise ValueError
        else:
            day = date.fromisoformat(slot)
            # An earlier call would scan before the evening's announcements and start the waits for them.
            start = datetime.combine(day, time(21) if job == 'closing' else time())
            if job == 'advisor_weekly':
                year, week, _ = day.isocalendar()
                canonical = f'{year:04d}-W{week:02d}'
            else:
                canonical = day.isoformat()
        if canonical != slot:
            raise ValueError
    except ValueError:
        raise ToolError('invalid_arguments', f'{job} 的 slot 须为上海时间 {_SLOT_FORMAT[job]}', 422) from None
    start = start.replace(tzinfo=db.SHANGHAI)
    if start > now:
        raise ToolError('invalid_arguments', 'slot 不能是未来的上海时段', 422)
    return start


def _expired(row, start, now):
    job = row['job']
    if job == 'stop_alert':
        return now - start > timedelta(minutes=15)
    if row['status'] == 'ready':
        return False
    if job == 'advisor_weekly':
        return now >= start + timedelta(weeks=1) and 'weekly' not in json.loads(row['result'] or '{}')
    return job in ('ledger_check', 'closing', 'annual_submit') and start.date() != now.date()


def _view(row):
    data = dict(row)
    data['run_id'] = data.pop('id')
    del data['principal_key_id']
    for field in ('result', 'state'):
        if data[field] is not None:
            data[field] = json.loads(data[field])
    return data


def _accept(ctx, job, slot, now):
    conn = ctx.connection
    with db.transaction(conn):
        registry.authorize(conn, ctx.principal)
        start = _slot_start(job, slot, now)
        row = service.open_scheduled_run(conn, ctx.principal, job, slot, now)
        if row['status'] not in ('acked', 'expired'):
            if _expired(row, start, now):
                row = service.expire_scheduled_run(conn, row)
            elif row['status'] == 'failed':
                row = service.retry_failed_schedule(conn, row)
        return row, start


def _evaluate(ctx, row, *, again=False):
    try:
        return _evaluate_current(ctx, row, again)
    except registry.PolicyError as exc:
        if exc.code != 'policy_activation_changed':
            raise
    # This rejection guarantees no receipt was written under the old activation.
    return _evaluate_current(ctx, row, again)


def _evaluate_current(ctx, row, again):
    conn = ctx.connection
    job = row['job']
    request, activation_id, previous = service.prepare_scheduled_evaluation(conn, ctx.principal, row, again=again)
    args = (conn, ctx.principal, ctx.database, request, activation_id)
    if job == 'stop_alert':
        return policy_service.evaluate_stop_alert(*args, previous)
    return policy_service.evaluate_monitor(*args)


def _failure(exc):
    if isinstance(exc, registry.PolicyError) and exc.code:
        return exc.code, redact_error(exc)
    if isinstance(exc, (registry.PolicyError, service.RequestError, LedgerError)):
        exc = domain_error(exc)
    if isinstance(exc, ToolError):
        return exc.code, redact_error(exc)
    code = 'unavailable' if isinstance(exc, ProviderTransportError) else 'service_failure'
    return code, redact_error(exc) or type(exc).__name__


def _switch_key(prompt):
    # Weekly comparisons group the candidate with every compared holding.
    pairs = sorted((item['candidate']['report_id'], item['holding']['code'], item['holding']['report_id'])
                   for item in prompt['evidence']['comparisons'])
    return gate.canonical([prompt['code'], pairs])


def _weekly(ctx, row, result):
    conn = ctx.connection
    result.update(json.loads(row['result'] or '{}'))
    if 'weekly' not in result:
        result.update(weekly=scans.weekly(conn), discovery=event_discovery.weekly_activity(conn), opportunity_costs=[])
        service.save_schedule_result(conn, row['id'], result)
    receipt = _evaluate(ctx, row)
    seen = set(service.previous_schedule_state(conn, row).get('seen', []))
    account_id = None
    try:
        account_id = account_view.bound_account_id(conn)
    except registry.PolicyError:
        pass
    active_acks = stop_acknowledgements.active_for_snapshot(
        conn, account_id, models.MonitorSnapshot.model_validate(receipt['result']))
    result['monitor_text'] = advisor_text.weekly_monitor_text(receipt['result'], active_acks=active_acks)
    current = [(_switch_key(p), p) for p in receipt['result']['review_prompts'] if p['kind'] == 'opportunity_cost']
    result['opportunity_costs'] = [p for key, p in current if key not in seen]
    return receipt['id'], {'seen': sorted(key for key, _ in current)}


def _weekly_body(result):
    body = advisor_text.render_weekly(result['weekly'], result['opportunity_costs'], result.get('discovery'))
    if monitor := result.get('monitor_text'):
        body += '\n' + monitor
    return body + '\n'


def _complete(ctx, row, start):
    conn = ctx.connection
    job = row['job']
    state, result, text = {}, {}, ''
    error_code = error = evaluation_id = None
    try:
        if job == 'advisor_weekly':
            try:
                evaluation_id, state = _weekly(ctx, row, result)
            finally:
                # A failed evaluation still leaves the digest.
                if result:
                    text = _weekly_body(result)
        elif job == 'closing':
            result.update(json.loads(row['result'] or '{}'))
            message = closing.advance(ctx, row, result, partial(_evaluate, ctx))
            if message is None:
                return
            text, state = message
            evaluation_id = result.get('evaluation_id')
        elif job == 'ledger_check':
            text = closing.ledger_reminder(conn, row['slot'])
        elif job == 'annual_submit':
            result = service.annual_batch(conn, row['slot'][:4], submit=True, principal=ctx.principal)
        elif job == 'annual_status':
            text, state = _annual_status(conn, row['slot'], service.previous_schedule_state(conn, row))
        else:
            receipt = _evaluate(ctx, row)
            evaluation_id = receipt['id']
            evaluated = receipt['result']
            if evaluated['status'] == 'unavailable':
                error_code, error = 'unavailable', evaluated['text'].strip()
            else:
                account_id = None
                try:
                    account_id = account_view.bound_account_id(conn)
                except registry.PolicyError:
                    pass
                if receipt.get('input'):
                    text, state = stop_acknowledgements.filter_stop_alert(conn, account_id, receipt['input'], evaluated)
                else:
                    text, state = evaluated['text'], evaluated['state']
    except Exception as exc:
        error_code, error = _failure(exc)
        log.error('Scheduled run %s (%s) failed: %s (%s)', row['id'], job, error_code, type(exc).__name__)
    with db.transaction(conn):
        finished = db.now()
        status = 'failed' if error_code else 'ready'
        service.finish_scheduled_run(conn, row['id'], status=status, evaluation_id=evaluation_id, finished_at=finished,
                                     error_code=error_code, error=error, state=state, result=result, text=text)
        if not error_code and job == 'stop_alert' and _expired(row, start, datetime.fromisoformat(finished)):
            service.expire_scheduled_run(conn, row)


def run(ctx: Context, job: str, slot: str) -> dict:
    _slot_start(job, slot, datetime.fromisoformat(db.now()))
    # No SQLite write lock across collection. flock also releases on process death.
    lock = ctx.database.parent / f'.schedule-{ctx.principal.key_id}-{job}.lock'
    try:
        with fs_atomic.file_lock(lock, blocking=not ctx.nonblocking_schedule_lock):
            row, start = _accept(ctx, job, slot, datetime.fromisoformat(db.now()))
            if row['status'] == 'running':
                _complete(ctx, row, start)
            refreshed = closing.refresh(ctx, row) if job == 'closing' and row['status'] == 'ready' else None
            conn = ctx.connection
            with db.transaction(conn):
                registry.authorize(conn, ctx.principal)
                if refreshed is not None:
                    service.reword_scheduled_run(conn, row['id'], *refreshed)
                row = service.scheduled_run(conn, ctx.principal, row['id'])
                return _view(row)
    except BlockingIOError:
        raise ToolError('busy', '该定时任务正在执行，请稍后按原时段重试', 503) from None


def ack(ctx: Context, run_id: int) -> dict:
    conn = ctx.connection
    with db.transaction(conn):
        registry.authorize(conn, ctx.principal)
        try:
            row = service.ack_scheduled_run(conn, ctx.principal, run_id)
        except service.RequestError as exc:
            raise domain_error(exc) from None
        return _view(row)
