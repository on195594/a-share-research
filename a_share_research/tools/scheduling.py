"""Principal-scoped scheduled captures and delivery acknowledgements."""
from datetime import date, datetime, timedelta
import fcntl
import json
import logging
import os
from urllib.parse import urlsplit

from a_share_research import batches, db, gate, judgment_scoring, scans, service
from a_share_research.account.ledger import LedgerError
from a_share_research.core.market_data import ProviderTransportError
from a_share_research.market import redact_error
from a_share_research.policy import account_view, registry, service as policy_service
from a_share_research.tools import Context, ToolError, advisor_text, domain_error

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
    'stop_alert': 'YYYY-MM-DDTHH:MM（5 分钟整点）', 'daily_brief': 'YYYY-MM-DD',
    'advisor_scan': 'YYYY-MM-DD', 'capital_decide': 'YYYY-MM-DD', 'advisor_weekly': 'GGGG-Www',
    'judgment_scoring': 'GGGG-Www',
    'annual_submit': 'YYYY-MM-DD', 'annual_status': 'YYYY-MM-DDTHH',
}


WEEKLY = ('advisor_weekly', 'judgment_scoring')


def _slot_start(job, slot, now):
    try:
        if job in ('stop_alert', 'annual_status'):
            start = datetime.fromisoformat(slot)
            canonical = start.isoformat(timespec='hours' if job == 'annual_status' else 'minutes')
            if start.tzinfo is not None or start.minute % 5:
                raise ValueError
        else:
            day = date.fromisoformat(slot)
            start = datetime.combine(day, datetime.min.time())
            if job in WEEKLY:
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
    if row['status'] == 'ready' or (job == 'advisor_scan' and row['scan_id'] is not None):
        return False
    if job == 'advisor_weekly':
        return now >= start + timedelta(weeks=1) and 'weekly' not in json.loads(row['result'] or '{}')
    if job == 'judgment_scoring':
        return now >= start + timedelta(weeks=1)
    return job in ('daily_brief', 'advisor_scan', 'capital_decide', 'annual_submit') and start.date() != now.date()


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
        registry._authorize(conn, ctx.principal)
        if job == 'advisor_scan':
            slot = service.advisor_scan_slot(conn, ctx.principal, slot)
        start = _slot_start(job, slot, now)
        row = service.open_scheduled_run(conn, ctx.principal, job, slot, now)
        if row['status'] not in ('acked', 'expired'):
            if _expired(row, start, now):
                row = service.expire_scheduled_run(conn, row)
            elif row['status'] == 'failed':
                row = service.retry_failed_schedule(conn, row)
        return row, start


def _evaluate(ctx, row):
    try:
        return _evaluate_current(ctx, row)
    except registry.PolicyError as exc:
        if exc.code != 'policy_activation_changed':
            raise
    # This rejection guarantees no receipt was written under the old activation.
    return _evaluate_current(ctx, row)


def _evaluate_current(ctx, row):
    conn = ctx.connection
    job = row['job']
    request, activation_id, previous = service.prepare_scheduled_evaluation(conn, ctx.principal, row)
    args = (conn, ctx.principal, ctx.database, request, activation_id)
    if job == 'stop_alert':
        return policy_service.evaluate_stop_alert(*args, previous)
    if job == 'daily_brief':
        return policy_service.evaluate_daily_brief(*args)
    return policy_service.evaluate_monitor(*args)


def _opportunity_key(prompt):
    evidence = prompt['evidence']
    if prompt['kind'] == 'research_opportunity':
        return f"{prompt['code']}|{evidence.get('report_id')}|{evidence.get('stance_action')}|{evidence.get('v2_zone')}"
    # Weekly comparisons group the candidate with every compared holding.
    pairs = sorted((item['candidate']['report_id'], item['holding']['code'], item['holding']['report_id'])
                   for item in evidence['comparisons'])
    return gate.canonical([prompt['code'], pairs])


def _failure(exc):
    if isinstance(exc, registry.PolicyError) and exc.code:
        return exc.code, redact_error(exc)
    if isinstance(exc, (registry.PolicyError, service.RequestError, LedgerError)):
        exc = domain_error(exc)
    if isinstance(exc, ToolError):
        return exc.code, redact_error(exc)
    code = 'unavailable' if isinstance(exc, ProviderTransportError) else 'service_failure'
    return code, redact_error(exc) or type(exc).__name__


def _advisor_inputs(ctx, row, result):
    conn = ctx.connection
    if row['job'] == 'advisor_weekly':
        result.update(json.loads(row['result'] or '{}'))
        if 'weekly' not in result:
            result.update(weekly=scans.weekly(conn), opportunity_costs=[])
            service.save_schedule_result(conn, row['id'], result)
        return True
    scan = service.scheduled_scan(conn, ctx.principal, row)
    if scan is None:
        return False
    result.update(scan=scan, held_codes=None, holding_note='', opportunities=[])
    if scan['notify']:
        try:
            result['held_codes'] = account_view.current(conn, ctx.principal)['codes']
        except registry.PolicyError as exc:
            result['holding_note'] = redact_error(exc)
            raise
    return True


def _advisor_opportunities(ctx, row, result):
    scan = row['job'] == 'advisor_scan'
    if scan and row['slot'] < db.now()[:10]:
        return None, service.previous_schedule_state(ctx.connection, row)
    receipt = _evaluate(ctx, row)
    previous = service.previous_schedule_state(ctx.connection, row)
    if not scan:
        result['monitor_text'] = advisor_text.weekly_monitor_text(receipt['result'])
    if scan and row['slot'] < db.now()[:10]:
        # Collection itself can cross midnight.
        return receipt['id'], previous
    kind, field = ('research_opportunity', 'opportunities') if scan else ('opportunity_cost', 'opportunity_costs')
    seen = set(previous.get('seen', []))
    current = [(_opportunity_key(p), p) for p in receipt['result']['review_prompts'] if p['kind'] == kind]
    result[field] = [p for key, p in current if key not in seen]
    return receipt['id'], {'seen': sorted(key for key, _ in current)}


def _advisor_body(job, result):
    if job == 'advisor_scan':
        url = urlsplit(os.environ.get('PUBLIC_BASE_URL', ''))
        origin = f'https://{url.netloc}' if url.scheme == 'https' and url.hostname and url.username is None else ''
        body = advisor_text.scan_text(result, origin, date.fromisoformat(db.now()[:10]))
    else:
        body = advisor_text.render_weekly(result['weekly'], result['opportunity_costs'])
        if monitor := result.get('monitor_text'):
            body += '\n' + monitor
    return body + '\n' if body else ''


def _complete(ctx, row, start):
    conn = ctx.connection
    job = row['job']
    if job == judgment_scoring.JOB:
        return  # The slow worker scores and finishes the row.
    state, result, text = {}, {}, ''
    error_code = error = evaluation_id = None
    try:
        if job in ('advisor_scan', 'advisor_weekly'):
            try:
                if not _advisor_inputs(ctx, row, result):
                    return
                evaluation_id, state = _advisor_opportunities(ctx, row, result)
            finally:
                # Even a failed account lookup or monitor can leave disclosures or a weekly digest.
                if result:
                    text = _advisor_body(job, result)
        elif job == 'annual_submit':
            result = service.annual_batch(conn, row['slot'][:4], submit=True, principal=ctx.principal)
        elif job == 'annual_status':
            text, state = _annual_status(conn, row['slot'], service.previous_schedule_state(conn, row))
        elif job == 'capital_decide':
            result = service.request_capital_decision(conn, ctx.principal)
        else:
            receipt = _evaluate(ctx, row)
            evaluation_id = receipt['id']
            evaluated = receipt['result']
            if job == 'stop_alert' and evaluated['status'] == 'unavailable':
                error_code, error = 'unavailable', evaluated['text'].strip()
            else:
                text = evaluated['text']
                if job == 'stop_alert':
                    state = evaluated['state']
    except Exception as exc:
        error_code, error = _failure(exc)
        log.error('Scheduled run %s (%s) failed: %s (%s)', row['id'], job, error_code, type(exc).__name__)
    with db.transaction(conn):
        finished = db.now()
        status = 'failed' if error_code else 'ready'
        if error_code and job == 'advisor_scan' and row['slot'] < finished[:10]:
            # A failed catch-up is terminal so future scans can proceed. Keep its partial disclosures and error.
            status = 'expired'
            if result:
                result['has_body'] = bool(text)
            text += _scan_failure_text(row['slot'], error_code, error)
        service.finish_scheduled_run(conn, row['id'], status=status, evaluation_id=evaluation_id, finished_at=finished,
                                     error_code=error_code, error=error, state=state, result=result, text=text)
        if not error_code and job in ('daily_brief', 'stop_alert') and _expired(row, start, datetime.fromisoformat(finished)):
            service.expire_scheduled_run(conn, row)


def _replay(conn, row):
    data = _view(row)
    result = data['result']
    if data['job'] not in ('advisor_scan', 'advisor_weekly') or not result:
        return data
    if data['status'] == 'ready':
        # v26 rows may predate server rendering. A scan can also cross midnight before delivery.
        text = _advisor_body(data['job'], result)
    elif data['status'] == 'expired' and data['error_code'] and 'has_body' not in result:
        body = _advisor_body(data['job'], result)
        result['has_body'] = bool(body)
        text = body + _scan_failure_text(data['slot'], data['error_code'], data['error'])
    else:
        return data
    if text != data['text'] or data['status'] == 'expired':
        service.save_schedule_result(conn, data['run_id'], result, text=text)
        data['text'] = text
    return data


def _scan_failure_text(slot, code, error):
    reason = ' '.join(error.split())[:160]
    return f"{slot} 的扫描补回失败：{code}，{reason}\n"


def run(ctx: Context, job: str, slot: str) -> dict:
    _slot_start(job, slot, datetime.fromisoformat(db.now()))
    # No SQLite write lock across collection. flock also releases on process death.
    lock = ctx.database.parent / f'.schedule-{ctx.principal.key_id}-{job}.lock'
    with lock.open('a') as stream:
        if ctx.nonblocking_schedule_lock:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ToolError('busy', '该定时任务正在执行，请稍后按原时段重试', 503) from None
        else:
            fcntl.flock(stream, fcntl.LOCK_EX)
        row, start = _accept(ctx, job, slot, datetime.fromisoformat(db.now()))
        replay = row['status'] != 'running'
        if not replay:
            _complete(ctx, row, start)
        conn = ctx.connection
        with db.transaction(conn):
            registry._authorize(conn, ctx.principal)
            row = service.scheduled_run(conn, ctx.principal, row['id'])
            return _replay(conn, row) if replay else _view(row)


def ack(ctx: Context, run_id: int) -> dict:
    conn = ctx.connection
    with db.transaction(conn):
        registry._authorize(conn, ctx.principal)
        try:
            row = service.ack_scheduled_run(conn, ctx.principal, run_id)
        except service.RequestError as exc:
            raise domain_error(exc) from None
        return _view(row)
