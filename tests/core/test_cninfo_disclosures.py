"""HTTP contracts for CNINFO disclosures and GitHub sign-in."""

import io
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

from a_share_research.core.market_data import ProviderTransportError
from a_share_research.core.providers import cninfo_disclosures as cninfo
from a_share_research.core.providers import github_oauth

DATA = Path(__file__).resolve().parents[1] / "data"
ANNOUNCEMENT = json.loads((DATA / "periodic-announcements.json").read_text())["items"][0]["raw"]
URL = cninfo.PDF_BASE + ANNOUNCEMENT["adjunctUrl"]


def json_reply(value):
    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps(value).encode()
    return response


def pdf_reply(body, *, length=None, status=200):
    response = requests.Response()
    response.status_code = status
    response.raw = io.BytesIO(body)
    if length is not None:
        response.headers["Content-Length"] = length
    return response


def test_stock_directory_retains_a_share_identities(monkeypatch):
    # Build the directory row from a captured CNINFO identity and add a non-A-share variant.
    row = {"code": ANNOUNCEMENT["secCode"], "zwjc": ANNOUNCEMENT["secName"],
           "orgId": ANNOUNCEMENT["orgId"], "category": "A股"}
    get = Mock(return_value=json_reply({"stockList": [row, row | {"code": "200001", "category": "B股"}]}))
    monkeypatch.setattr(requests.Session, "get", get)
    assert cninfo.fetch_stock_list() == {row["code"]: row}
    assert get.call_args.args == ("https://www.cninfo.com.cn/new/data/szse_stock.json",)


def test_stock_directory_transport_failure_is_safe(monkeypatch):
    monkeypatch.setattr(requests.Session, "get", Mock(side_effect=requests.Timeout("private-proxy-detail")))
    with pytest.raises(ProviderTransportError, match="巨潮公司目录") as failure:
        cninfo.fetch_stock_list()
    assert "private-proxy-detail" not in str(failure.value)


def test_company_search_pages_keep_filters_and_coverage(monkeypatch):
    from a_share_research import sources

    post = Mock(side_effect=[json_reply({"announcements": [ANNOUNCEMENT], "hasMore": True}),
                             json_reply({"announcements": None, "hasMore": False})])
    monkeypatch.setattr(requests.Session, "post", post)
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


def test_discovery_rejects_malformed_announcement_rows():
    from a_share_research import companies, event_discovery

    # A captured row in place of the expected list must never be iterated as a sequence of keys.
    session = Mock()
    session.post.return_value = json_reply({"announcements": ANNOUNCEMENT, "hasMore": False})
    with pytest.raises(companies.SourceError, match="格式异常"):
        event_discovery.fetch_cninfo_periodic("2026-10-29", session=session)


def test_pdf_exact_limit_preserves_original_bytes(monkeypatch):
    body = (DATA / "601138-buyback-announcement.pdf").read_bytes()
    get = Mock(return_value=pdf_reply(body, length=str(len(body))))
    monkeypatch.setattr(requests.Session, "get", get)
    assert cninfo.download_pdf(URL, max_bytes=len(body)) == body
    assert get.call_args.kwargs["stream"] is True
    assert get.call_args.kwargs["allow_redirects"] is False


@pytest.mark.parametrize("length", [None, "1", "malformed"])
def test_pdf_actual_size_limit_survives_missing_or_false_content_length(monkeypatch, length):
    body = (DATA / "601138-buyback-announcement.pdf").read_bytes()
    response = pdf_reply(body, length=length)
    monkeypatch.setattr(requests.Session, "get", Mock(return_value=response))
    with pytest.raises(ValueError, match="字节上限"):
        cninfo.download_pdf(URL, max_bytes=len(body) - 1)
    assert response.raw.closed


def test_pdf_rejects_declared_oversize_before_read(monkeypatch):
    response = pdf_reply(b"", length="100")
    response.iter_content = Mock(side_effect=AssertionError("oversize body opened"))
    monkeypatch.setattr(requests.Session, "get", Mock(return_value=response))
    with pytest.raises(ValueError, match="字节上限"):
        cninfo.download_pdf(URL, max_bytes=99)
    assert response.raw.closed


def test_source_rejects_non_pdf_before_extraction(monkeypatch):
    from a_share_research import sources

    body = (DATA / "601138-buyback-announcement.pdf").read_bytes()
    # Damage only the captured signature; the remaining original bytes include valid PDF data.
    monkeypatch.setattr(requests.Session, "get", Mock(return_value=pdf_reply(b"HTML" + body[4:])))
    doc = sources.announcement_document(ANNOUNCEMENT, ANNOUNCEMENT["secCode"])
    with pytest.raises(sources.SourceError, match="PDF"):
        sources.fetch(doc)
    assert doc.sha256 == ""


def test_pdf_stays_on_official_origin(monkeypatch):
    response = pdf_reply(b"", status=302)
    response.headers["Location"] = "https://elsewhere.invalid/document.pdf"
    response.raw = Mock(spec=io.BytesIO, wraps=response.raw)
    response.raw.read.side_effect = AssertionError("redirect body should stay unread")
    # Keep Session's real redirect handling, including preparation of Response.next.
    send = Mock(return_value=response)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    with pytest.raises(ValueError, match="地址无效"):
        cninfo.download_pdf(URL.replace("cninfo.com.cn/", "cninfo.com.cn.example/"))
    send.assert_not_called()
    with pytest.raises(ProviderTransportError, match="302"):
        cninfo.download_pdf(URL)
    send.assert_called_once()
    response.raw.read.assert_not_called()
    response.raw.close.assert_called_once()


def test_pdf_http_error_and_interrupted_stream_are_transport_failures(monkeypatch):
    unavailable = pdf_reply(b"", status=503)
    unavailable.url = URL + "?token=private-detail"
    interrupted = pdf_reply(b"")
    interrupted.iter_content = Mock(side_effect=requests.exceptions.ChunkedEncodingError("private-detail"))
    monkeypatch.setattr(requests.Session, "get", Mock(side_effect=[unavailable, interrupted]))
    for response, detail in [(unavailable, "503"), (interrupted, "巨潮公告附件")]:
        with pytest.raises(ProviderTransportError, match=detail) as failure:
            cninfo.download_pdf(URL)
        assert "private-detail" not in str(failure.value)
        assert response.raw.closed


def test_github_oauth_exchanges_code_then_looks_up_user(monkeypatch):
    grant = dict(client_id="client", client_secret="test-secret", code="test-code",
                 redirect_uri="https://client.example/oauth_callback")
    user = {"id": 123, "login": "owner"}
    post = Mock(return_value=json_reply({"access_token": "test-token"}))
    get = Mock(return_value=json_reply(user))
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(requests.Session, "get", get)
    token = github_oauth.exchange_code(**grant)
    assert github_oauth.fetch_user(token) == user
    assert post.call_args.args == ("https://github.com/login/oauth/access_token",)
    assert post.call_args.kwargs["data"] == grant
    assert get.call_args.args == ("https://api.github.com/user",)
    assert get.call_args.kwargs["headers"]["Authorization"] == "Bearer test-token"
    for call in (post.call_args, get.call_args):
        assert call.kwargs["allow_redirects"] is False and call.kwargs["timeout"] > 0


def test_github_exchange_rejects_error_payload_and_hides_connection_details(monkeypatch):
    post = Mock(side_effect=[json_reply({"error": "bad_verification_code", "error_description": "private-code"}),
                             requests.ConnectionError("private-code")])
    monkeypatch.setattr(requests, "post", post)
    for detail in ("access token", "ConnectionError"):
        with pytest.raises(ProviderTransportError, match=detail) as failure:
            github_oauth.exchange_code(client_id="client", client_secret="secret", code="private-code",
                                       redirect_uri="https://client.example/oauth_callback")
        assert "private-code" not in str(failure.value)


@pytest.mark.parametrize("status, body", [(401, b""), (307, b""), (200, b"bad JSON"), (200, b"{}")])
def test_github_user_rejects_http_and_json_failures(monkeypatch, status, body):
    response = requests.Response()
    response.status_code = status
    response.url = "https://api.github.com/user?private-detail"
    response._content = body
    monkeypatch.setattr(requests.Session, "get", Mock(return_value=response))
    with pytest.raises(ProviderTransportError) as failure:
        github_oauth.fetch_user("private-detail")
    assert "private-detail" not in str(failure.value)
