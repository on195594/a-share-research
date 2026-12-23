"""HTTP contracts for CNINFO disclosures and GitHub sign-in."""

from contextlib import contextmanager
import json
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from a_share_research.core.market_data import ProviderTransportError
from a_share_research.core.providers import cninfo_disclosures as cninfo
from a_share_research.core.providers import github_oauth

DATA = Path(__file__).resolve().parents[1] / "data"
ANNOUNCEMENT = json.loads((DATA / "periodic-announcements.json").read_text())["items"][0]["raw"]
URL = cninfo.PDF_BASE + ANNOUNCEMENT["adjunctUrl"]


def json_reply(value, status=200):
    return httpx.Response(status, request=httpx.Request("POST", "https://example.org"), content=json.dumps(value).encode())


def pdf_reply(body, *, length=None, status=200):
    headers = {"Content-Length": length} if length is not None else {}
    return httpx.Response(status, request=httpx.Request("GET", "https://example.org"), content=body, headers=headers)


def _stream_returning(side_effect):
    items = iter(side_effect) if isinstance(side_effect, list) else None

    @contextmanager
    def stream(method, url, **kwargs):
        item = next(items) if items is not None else side_effect
        if isinstance(item, Exception):
            raise item
        try:
            yield item
        finally:
            item.close()

    return Mock(side_effect=stream)


def test_stock_directory_retains_a_share_identities(monkeypatch):
    # Build the directory row from a captured CNINFO identity and add a non-A-share variant.
    row = {"code": ANNOUNCEMENT["secCode"], "zwjc": ANNOUNCEMENT["secName"],
           "orgId": ANNOUNCEMENT["orgId"], "category": "A股"}
    get = Mock(return_value=json_reply({"stockList": [row, row | {"code": "200001", "category": "B股"}]}))
    monkeypatch.setattr(cninfo._CLIENT, "get", get)
    assert cninfo.fetch_stock_list() == {row["code"]: row}
    assert get.call_args.args == ("https://www.cninfo.com.cn/new/data/szse_stock.json",)


def test_company_search_pages_keep_filters_and_coverage(monkeypatch):
    from a_share_research import sources

    post = Mock(side_effect=[json_reply({"announcements": [ANNOUNCEMENT], "hasMore": True}),
                             json_reply({"announcements": None, "hasMore": False})])
    monkeypatch.setattr(cninfo._CLIENT, "post", post)
    monkeypatch.setattr(sources, "company", lambda code: {"orgId": ANNOUNCEMENT["orgId"]})
    code = ANNOUNCEMENT["secCode"]
    rows, coverage = sources._query_announcements(code, 7, "季度报告", sources.PERIODIC_CATEGORY, 5)
    assert rows == [ANNOUNCEMENT]
    assert coverage["scanned"] == 1 and coverage["truncated"] is False
    forms = [call.kwargs["data"] for call in post.call_args_list]
    assert [form["pageNum"] for form in forms] == ["1", "2"]
    for form in forms:
        assert form["stock"] == f"{code},{ANNOUNCEMENT['orgId']}"
        assert form["seDate"] == f"{coverage['since']}~{coverage['until']}"
        assert form["searchkey"] == coverage["query"] == "季度报告"
        assert form["category"] == sources.PERIODIC_CATEGORY


def test_announcement_search_recovers_from_a_body_cut_off_mid_response(monkeypatch):
    # Scan 26 (2026-12) lost 300750 to "Response ended prematurely" on the old requests path; the httpx
    # equivalent is RemoteProtocolError, which the bounded retry must absorb rather than fail the code.
    from a_share_research import sources
    from a_share_research.core.providers import http_common

    cut = httpx.RemoteProtocolError("peer closed connection without sending complete message body")
    post = Mock(side_effect=[cut, json_reply({"announcements": [ANNOUNCEMENT], "hasMore": False})])
    monkeypatch.setattr(cninfo._CLIENT, "post", post)
    monkeypatch.setattr(http_common.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(sources, "company", lambda code: {"orgId": ANNOUNCEMENT["orgId"]})
    rows, coverage = sources._query_announcements(ANNOUNCEMENT["secCode"], 7, "", "", 100)
    assert rows == [ANNOUNCEMENT] and coverage["truncated"] is False
    assert post.call_count == 2

    post = Mock(side_effect=[cut] * 3)
    monkeypatch.setattr(cninfo._CLIENT, "post", post)
    with pytest.raises(ProviderTransportError, match="巨潮公告目录: RemoteProtocolError"):
        sources._query_announcements(ANNOUNCEMENT["secCode"], 7, "", "", 100)
    assert post.call_count == 3


def test_source_rejects_non_pdf_before_extraction(monkeypatch):
    from a_share_research import sources

    body = (DATA / "601138-buyback-announcement.pdf").read_bytes()
    # Damage only the captured signature; the remaining original bytes include valid PDF data.
    monkeypatch.setattr(httpx.Client, "stream", _stream_returning(pdf_reply(b"HTML" + body[4:])))
    doc = sources.announcement_document(ANNOUNCEMENT, ANNOUNCEMENT["secCode"])
    with pytest.raises(sources.SourceError, match="PDF"):
        sources.fetch(doc)
    assert doc.sha256 == ""


def test_pdf_stays_on_official_origin(monkeypatch):
    called = []

    def handler(request):
        called.append(request.url)
        return httpx.Response(302, headers={"Location": "https://elsewhere.invalid/document.pdf"}, content=b"redirect")

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    monkeypatch.setattr(cninfo, "_CLIENT", client)
    with pytest.raises(ValueError, match="地址无效"):
        cninfo.download_pdf(URL.replace("cninfo.com.cn/", "cninfo.com.cn.example/"))
    assert called == []
    with pytest.raises(ProviderTransportError, match="302"):
        cninfo.download_pdf(URL)
    assert len(called) == 1
    client.close()


def test_pdf_stream_truncation_retries_from_scratch_and_closes_each_response(monkeypatch):
    from a_share_research.core.providers import http_common

    body = (DATA / "601138-buyback-announcement.pdf").read_bytes()
    waits = []
    monkeypatch.setattr(http_common.time, "sleep", waits.append)

    def truncated_chunks(chunk_size=65536):
        yield body[:256]
        raise httpx.RemoteProtocolError("peer closed mid-stream")

    first = Mock(status_code=200, is_success=True, headers={})
    first.iter_bytes = Mock(side_effect=truncated_chunks)
    first.close = Mock()
    second = pdf_reply(body, length=str(len(body)))
    monkeypatch.setattr(httpx.Client, "stream", _stream_returning([first, second]))

    assert cninfo.download_pdf(URL, max_bytes=len(body)) == body
    first.close.assert_called_once()
    assert second.is_closed
    assert waits == [http_common.RETRY_BACKOFFS[0]]


def test_github_oauth_exchanges_code_then_looks_up_user(monkeypatch):
    grant = dict(client_id="client", client_secret="test-secret", code="test-code",
                 redirect_uri="https://client.example/oauth_callback")
    user = {"id": 123, "login": "owner"}
    seen = []

    def handler(request):
        seen.append((request.method, str(request.url), dict(request.headers), request.content.decode()))
        if request.url.host == "github.com":
            return json_reply({"access_token": "test-token"})
        return json_reply(user)

    monkeypatch.setattr(github_oauth, "make_client",
                        lambda **kw: httpx.Client(transport=httpx.MockTransport(handler), **kw))
    token = github_oauth.exchange_code(**grant)
    assert github_oauth.fetch_user(token) == user
    assert seen[0][:2] == ("POST", "https://github.com/login/oauth/access_token")
    assert "code=test-code" in seen[0][3] and "client_secret=test-secret" in seen[0][3]
    assert seen[1][:2] == ("GET", "https://api.github.com/user")
    assert seen[1][2]["authorization"] == "Bearer test-token"


def test_stock_list_refreshes_across_shanghai_days(monkeypatch):
    from datetime import datetime as real_datetime
    from a_share_research import companies

    days = iter(["2026-12-10", "2026-12-10", "2026-12-11"])
    fetches = 0

    class FakeDate:
        @classmethod
        def now(cls, tz=None):
            return real_datetime.fromisoformat(next(days) + "T10:00:00+08:00")

    def fake_fetch():
        nonlocal fetches
        fetches += 1
        return {"600519": {"code": "600519", "zwjc": f"贵州茅台{fetches}"}}

    monkeypatch.setattr(companies, "_STOCK_LIST_CACHE", None)
    monkeypatch.setattr(companies, "datetime", FakeDate)
    monkeypatch.setattr(cninfo, "fetch_stock_list", fake_fetch)
    first = companies.stock_list()
    second = companies.stock_list()
    third = companies.stock_list()
    assert first == second and fetches == 2 and third["600519"]["zwjc"] == "贵州茅台2"
