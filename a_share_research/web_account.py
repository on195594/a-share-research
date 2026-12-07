"""Browser account forms and in-process access to the shared account tools."""
import hashlib
import logging
import re
import uuid
from contextlib import contextmanager, nullcontext
from urllib.parse import urlencode

from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData, UploadFile
from starlette.responses import RedirectResponse

from a_share_research import api_keys, db
from a_share_research.account import evidence
from a_share_research.tools import validation_message
from a_share_research.tools.control import ControlError

logger = logging.getLogger(__name__)


def principal(conn) -> api_keys.Principal | None:
    actor = api_keys.web_proxy_principal(conn)
    if actor is None:
        return None
    from a_share_research.policy import account_view, registry as policies

    try:
        account_view.bound_account_id(conn)
    except policies.PolicyError:
        return None
    return actor


def _require_principal(conn) -> api_keys.Principal:
    from a_share_research.tools.registry import ToolError

    actor = principal(conn)
    if actor is None:
        raise ToolError('forbidden', 'Web 账户未启用，请核对网页授权与账本绑定。', 403)
    return actor


@contextmanager
def _connection(request, name, *, request_id=None):
    from a_share_research.tools.registry import TOOLS, ToolError

    state = request.app.state
    tool = TOOLS[name]
    writing = tool.access == 'write'
    try:
        with state.gate.acquire(limited=writing or tool.collects), state.connection('rw' if writing else 'ro') as conn:
            # Read the upload list and the Web grant and ledger binding from one snapshot.
            with db.transaction(conn, immediate=False) if name == 'account_evidence_recent' else nullcontext():
                yield conn
    except ToolError:
        raise
    except ControlError as exc:
        raise ToolError(exc.code, '写入或采集名额已满，请稍后用原请求重试。', 503) from exc
    except Exception:
        logger.exception('Web account operation %s failed (request %s)', name, request_id)
        message = '未取得账户操作回执，请稍后用原请求重试。' if writing else '暂时无法读取账户数据，请稍后重试。'
        raise ToolError('service_failure', message, 503) from None


def _invoke(request, name, arguments, request_id):
    from a_share_research.tools import registry

    with _connection(request, name, request_id=request_id) as conn:
        ctx = registry.Context(conn, request.app.state.database, _require_principal(conn))
        return registry.invoke(ctx, name, arguments)['data']


async def invoke(request, name, arguments, *, request_id=None):
    return await run_in_threadpool(_invoke, request, name, arguments, request_id)


def _upload(request, file: UploadFile, label: str) -> dict:
    from a_share_research.tools.registry import EvidenceMetadata, ToolError

    row = {"filename": file.filename, "status": "上传失败"}
    too_large = "文件超过单份大小上限，请缩小后重新选择。"
    if file.size is not None and file.size > evidence.MAX_BYTES:
        return row | {"message": too_large}
    try:
        metadata = EvidenceMetadata(filename=file.filename, label=label or None)
    except ValidationError as exc:
        return row | {"message": validation_message(exc.errors(include_input=False))}
    try:
        with _connection(request, 'account_evidence') as conn:
            digest = hashlib.sha256()
            buf = bytearray()
            while chunk := file.file.read(64 * 1024):
                if len(buf) + len(chunk) > evidence.MAX_BYTES:
                    return row | {"message": too_large}
                buf.extend(chunk)
                digest.update(chunk)
            if not buf:
                return row | {"message": "文件为空，请重新选择。"}
            data = bytes(buf)
            del buf
            row["sha256"] = digest.hexdigest()
            with db.transaction(conn):
                actor = _require_principal(conn)
                try:
                    sha = evidence.store(request.app.state.database.parent / 'account-evidence', data)
                except evidence.EvidenceError as exc:
                    return row | {"message": str(exc)}
                if sha != row["sha256"]:
                    return row | {"status": "结果未知", "message": "回执与原文件的指纹不一致，请核对最近上传。"}
                evidence.record_upload(conn, sha, actor.key_id, metadata.filename, metadata.label)
    except ToolError as exc:
        if exc.code == 'service_failure':
            return row | {"status": "结果未知", "message": "请先在最近上传中核对文件指纹，再决定是否重传。"}
        return row | {"message": str(exc)}
    return row | {"status": "上传成功"}


async def evidence_page(request, session, enabled: bool, render, form=None):
    from a_share_research.tools.registry import ToolError

    rows, items = [], []
    error = recent_error = label = ""
    if enabled and form is not None:
        label = str(form.get("label", "")).strip()
        files = [file for file in form.getlist("files") if isinstance(file, UploadFile) and file.filename]
        if not files:
            error = "请选择至少一份图片或 PDF。"
        for file in files:
            rows.append(await run_in_threadpool(_upload, request, file, label))
    if enabled:
        try:
            items = (await invoke(request, 'account_evidence_recent', {}))['evidence']
        except ToolError as exc:
            recent_error = str(exc)
            if exc.code == 'forbidden':
                enabled = False
    return render(request, "account_evidence.html", session, enabled=enabled, max_bytes=evidence.MAX_BYTES,
                  max_mib=evidence.MAX_BYTES // (1024 * 1024), label=label, rows=rows, recent=items,
                  error=error, recent_error=recent_error)


def _integer(value):
    # HTML submits strings. Let the tool report its own field path for invalid values.
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def _arguments(form):
    code = form.get('code', '')
    event = {key: form.get(key, '') for key in ('kind', 'code', 'occurred_at', 'price', 'fees')}
    event['shares'] = _integer(form.get('shares'))
    positions = {key.removeprefix('ending.'): _integer(form[key]) for key in form if key.startswith('ending.')}
    market_values = {stock: form.get('value.' + stock, '') for stock in positions}
    positions[code] = _integer(form.get('trade_ending'))
    market_values[code] = form.get('trade_value', '')
    snapshot = dict(positions=positions, market_values=market_values,
                    cash=form.get('cash', ''), total_assets=form.get('total_assets', ''))
    if stamp := form.get('as_of'):
        snapshot['portfolio_value_as_of'] = stamp + '+08:00'
    batch = dict(expected_version=_integer(form.get('expected_version')), events=[event], snapshot=snapshot,
                 evidence_hashes=sorted(form.getlist('evidence_hashes')))
    if form.get('kind') == 'buy' and 'opening.' + code not in form:
        # A new cycle may open without v0 context; never submit an empty entry.
        entry = {key: form[key] for key in ('policy_identity', 'framework') if form.get(key)}
        if entry:
            batch['position_entries'] = {'0': entry}
    return {'account_id': form.get('account_id', ''), 'batch': batch}


def _initial(state):
    fields = {'account_id': state['account_id'], 'expected_version': str(state['version']),
              'opening_cash': state['projection']['cash'], 'cost_basis': str(int(state['cost_basis_configured'])),
              'request_id': uuid.uuid4().hex, 'kind': 'buy', 'fees': '0'}
    for code, shares in state['projection']['positions'].items():
        fields['opening.' + code] = fields['ending.' + code] = str(shares)
    return FormData(fields)


async def ledger_page(request, session, enabled: bool, render, form=None, *, connection):
    from a_share_research.tools.registry import ToolError

    fields = form if form is not None else FormData()
    restored = fields.get('intent') == 'restore'
    errors, recent = [], []
    receipt = None
    fresh_version = None
    awaiting_reply = fields.get('awaiting_reply') == '1'
    retry_only = (restored or not enabled) and awaiting_reply
    configured = enabled
    if enabled and (form is None or restored):
        try:
            arguments = {'account_id': fields.get('account_id', '')} if restored else {}
            state = await invoke(request, 'account_state', arguments)
            fresh_version = str(state['version'])
            if form is None:
                fields = _initial(state)
        except ToolError as exc:
            errors.append(str(exc))
            enabled = False
            if exc.code == 'forbidden':
                configured = False
    elif enabled:
        request_id = fields.get('request_id', '')
        if not re.fullmatch(r'[a-f0-9]{32}', request_id):
            errors.append('请求编号无效，请重新打开记账表单。')
        else:
            try:
                result = await invoke(request, 'account_submit', _arguments(fields), request_id=request_id)
                receipt_id = result.get('receipt_id')
                if (type(receipt_id) is not int or receipt_id <= 0 or
                        result.get('status') not in ('posted', 'conflict', 'missing_material', 'service_failure')):
                    raise ToolError('service_failure', '未收到完整对账回执，结果未知。请用原编号和原内容重试。', 503)
                receipt = result
            except ToolError as exc:
                errors.append(str(exc))
                if exc.code == 'forbidden':
                    enabled = configured = False
                retry_only = (exc.code in ('service_failure', 'timeout', 'unavailable')
                              or (awaiting_reply and exc.code in ('busy', 'forbidden')))
            else:
                if receipt['status'] == 'posted':
                    url = f"/account/receipts/{receipt['receipt_id']}?" + urlencode({'request': request_id})
                    return RedirectResponse(url, status_code=303)
    if enabled and not retry_only:
        try:
            recent = (await invoke(request, 'account_evidence_recent', {}))['evidence']
        except ToolError as exc:
            errors.append(str(exc))
            if exc.code == 'forbidden':
                enabled = configured = False
    selected = fields.getlist('evidence_hashes')
    recent_shas = {item['sha256'] for item in recent}
    recent.extend({'sha256': sha} for sha in selected if sha not in recent_shas)
    holdings = {key.removeprefix('opening.'): fields[key] for key in fields if key.startswith('opening.')}
    from a_share_research import overview

    names = overview.code_names(connection, fields.get('account_id', ''), holdings) if holdings else {}
    profiles = []
    if enabled and fields.get('cost_basis') == '1':
        from a_share_research.policy import presentation

        profiles = presentation.registered_profiles(connection)
    return render(request, 'ledger_new.html', session, profiles=profiles, enabled=enabled, configured=configured,
                  fields=fields, holdings=holdings, names=names, selected=selected, recent=recent, errors=errors,
                  receipt=receipt, fresh_version=fresh_version, restored=restored, fresh=form is None,
                  retry_only=retry_only)
