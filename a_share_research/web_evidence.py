"""Store original multipart account evidence and display per-file receipts."""
import hashlib

from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from a_share_research import db, web_account_tools
from a_share_research.account import evidence
from a_share_research.tools import validation_message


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
        with web_account_tools.connection(request, 'account_evidence') as conn:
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
                actor = web_account_tools.require_principal(conn)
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


def _recent(request):
    from a_share_research.tools.registry import RecentEvidence, ToolError

    with web_account_tools.connection(request, 'account_evidence_recent') as conn, db.transaction(conn, immediate=False):
        web_account_tools.require_principal(conn)
        directory = request.app.state.database.parent / 'account-evidence'
        try:
            return evidence.recent_uploads(conn, directory, RecentEvidence().limit)
        except evidence.EvidenceError as exc:
            raise ToolError('unavailable', '账户证据暂不可用，请核对证据目录与文件权限', 503) from exc


async def page(request, session, enabled: bool, render, form=None):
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
            items = await run_in_threadpool(_recent, request)
        except ToolError as exc:
            recent_error = str(exc)
            if exc.code == 'forbidden':
                enabled = False
    return render(request, "account_evidence.html", session, enabled=enabled, max_bytes=evidence.MAX_BYTES,
                  max_mib=evidence.MAX_BYTES // (1024 * 1024), label=label, rows=rows, recent=items,
                  error=error, recent_error=recent_error)
