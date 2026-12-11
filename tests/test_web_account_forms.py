"""Owner routes, original multipart evidence and the installed Skill over ASGI."""
import asyncio
import hashlib
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient

from a_share_research import api_keys, skill_bundle
from a_share_research.account import evidence
from support.mcp import rpc
from support.web import legacy_web_proxy, page_request

CAPTURES = sorted((Path(__file__).parent / "data").glob("*-announcement.pdf"))


@pytest.fixture
def upload(web, book, bind_account):
    bind_account(web.conn, 'a')
    return api_keys.enable_web_proxy(web.conn)


@pytest.fixture
def browser(web, owner_request):
    request = owner_request("/account/evidence")
    with TestClient(web.app, base_url=web.settings.base_url, headers={'Origin': web.settings.base_url},
                    follow_redirects=False) as client:
        client.cookies.update(request.cookies)
        yield client, {"csrf": web.csrf_token(web.current_session(request))}


def test_multipart_preserves_files_labels_and_individual_results(web, browser, upload):
    client, fields = browser
    fields = fields | {"label": "收盘核对"}
    files = [("files", (p.name, p.read_bytes(), "application/pdf")) for p in CAPTURES]
    files.insert(1, ('files', ('x' * 201 + '.pdf', CAPTURES[0].read_bytes(), 'application/pdf')))
    path = "/account/evidence"
    assert client.post(path, headers={"Origin": "https://other.example"}, data=fields, files=files).status_code == 403
    result = client.post(path, data=fields, files=files)
    body = result.text
    assert result.status_code == 200 and body.count("上传成功") == len(CAPTURES) == 2
    assert "filename:" in body and "上传失败" in body
    invalid = client.post(path, data=fields | {"label": "长" * 81}, files=files[:1])
    assert 'label:' in invalid.text and "上传失败" in invalid.text
    records = list(web.conn.execute("SELECT * FROM account_evidence_uploads ORDER BY id"))
    assert [row["filename"] for row in records] == [p.name for p in CAPTURES]
    assert all(row["key_id"] == upload and row["label"] == "收盘核对" for row in records)
    for row, p in zip(records, CAPTURES, strict=True):
        sha = hashlib.sha256(p.read_bytes()).hexdigest()
        assert row["sha256"] == sha and body.count(sha[:12]) >= 2
        assert evidence.verify(web.app.state.database.parent / 'account-evidence', sha) is True
        assert (web.app.state.database.parent / 'account-evidence' / sha).read_bytes() == p.read_bytes()


def test_twenty_mib_pdf_reaches_store_and_larger_or_empty_files_leave_no_record(web, upload, browser):
    client, fields = browser
    capture = CAPTURES[0].read_bytes()
    # Pad the whitespace before startxref so all original PDF byte offsets stay valid.
    before, marker, after = capture.rpartition(b'startxref')
    assert marker
    large = before + b' ' * (evidence.MAX_BYTES - len(capture)) + marker + after
    sha = hashlib.sha256(large).hexdigest()
    path = "/account/evidence"
    result = client.post(path, data=fields, files={'files': ('boundary.pdf', large, 'application/pdf')})
    assert result.status_code == 200 and '上传成功' in result.text and sha[:12] in result.text
    assert evidence.verify(web.app.state.database.parent / 'account-evidence', sha) is True
    assert (web.app.state.database.parent / 'account-evidence' / sha).read_bytes() == large
    for data, message in ((large + b'\n', '超过单份大小上限'), (b'', '文件为空')):
        failed = client.post(path, data=fields, files={'files': ('invalid.pdf', data, 'application/pdf')})
        assert '上传失败' in failed.text and message in failed.text
    assert web.conn.execute("SELECT count(*) FROM account_evidence_uploads").fetchone()[0] == 1


def test_web_audit_grant_can_be_revoked_and_enabled_without_restoring_bearer(web, book, bind_account, browser):
    bind_account(web.conn, 'a')
    old_token = 'legacy-upload-web-pat'
    actor = legacy_web_proxy(web.conn, old_token)
    client, fields = browser
    files = {'files': (CAPTURES[0].name, CAPTURES[0].read_bytes(), 'application/pdf')}
    path = '/account/evidence'
    assert "Web 账户写入未启用" in client.post(path, data=fields, files=files).text
    assert api_keys.strip_token(web.conn, actor.key_id)
    assert rpc(client, old_token, 'tools/list').status_code == 401
    assert '上传成功' in client.post(path, data=fields, files=files).text
    assert api_keys.revoke(web.conn, actor.key_id)
    for route in (path, '/account/ledger/new'):
        assert "Web 账户写入未启用" in client.get(route).text
        assert "Web 账户写入未启用" in client.post(route, data=fields, files=files).text
    assert web.conn.execute("SELECT count(*) FROM account_evidence_uploads").fetchone()[0] == 1
    assert api_keys.enable_web_proxy(web.conn) == actor.key_id
    assert '上传成功' in client.post(path, data=fields, files=files).text
    rows = web.conn.execute("SELECT key_id FROM account_evidence_uploads ORDER BY id")
    assert [row[0] for row in rows] == [actor.key_id] * 2
    assert rpc(client, old_token, 'tools/list').status_code == 401


def test_writes_and_collectors_share_capacity_while_forms_can_still_read(web, browser, upload):
    client, fields = browser
    files = {'files': (CAPTURES[0].name, CAPTURES[0].read_bytes(), 'application/pdf')}
    with web.app.state.gate.slot(), web.app.state.gate.slot():
        result = client.post('/account/evidence', data=fields, files=files)
        assert '写入或采集名额已满' in result.text and '上传失败' in result.text
        assert '账户 a · 账本版本 0' in client.get('/account/ledger/new').text
        assert '写入或采集名额已满' in client.get('/account/nav').text
    assert web.conn.execute("SELECT count(*) FROM account_evidence_uploads").fetchone()[0] == 0


def test_account_forms_require_owner_session_csrf_and_bound_ledger(web, browser):
    api_keys.enable_web_proxy(web.conn)
    client, _ = browser
    for path in ("/account/evidence", "/account/ledger/new"):
        page = client.get(path)
        assert "Web 账户写入未启用" in page.text and " disabled" in page.text
        assert client.post(path, data={"csrf": "wrong"}).status_code == 403
    client.cookies.clear()
    for path in ("/account/evidence", "/account/ledger/new"):
        assert client.get(path).headers["location"] == "/login"


def test_expired_ledger_session_returns_to_the_draft_after_login(web):
    request = page_request("/account/ledger/new")
    response = asyncio.run(web.ledger_new(request))
    cookie = response.headers["set-cookie"].split(";", 1)[0]
    resumed = web.auth.start_session(page_request("/auth/dev", cookie=cookie))
    assert resumed.headers["location"] == "/account/ledger/new"


def test_skill_download_matches_the_mcp_version_and_repository_contents(web, owner_request, browser):
    assert web.download_skill(page_request("/connections/skill.zip")).headers["location"] == "/login"
    assert '/connections/skill.zip' in web.connections(owner_request("/connections")).body.decode()
    reply = web.download_skill(owner_request("/connections/skill.zip"))
    with ZipFile(BytesIO(reply.body)) as package:
        files = {p.relative_to(skill_bundle.SKILL_DIR.parent).as_posix(): p.read_bytes()
                 for p in skill_bundle.SKILL_DIR.rglob("*") if p.is_file()}
        assert {name: package.read(name) for name in package.namelist()} == files
        version = hashlib.sha256(package.read("a-share/SKILL.md")).hexdigest()[:12]
    assert reply.media_type == "application/zip"
    assert reply.headers["content-disposition"] == f'attachment; filename="a-share-{version}.zip"'
    client, _ = browser
    token = api_keys.create(web.conn, 'structural-skill-reader')
    instructions = rpc(client, token, "server/discover").json()["result"]["instructions"]
    assert f"a-share Skill 版本 {version}。" in instructions
