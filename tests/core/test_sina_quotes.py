"""Sina quote parsing against real captured responses.

Captures live in ``fixtures/sina`` (hq.sinajs.cn, GBK decoded, stored as UTF-8). Malformed inputs are
minimal, named edits of a captured line, never new quote rows.
"""

from pathlib import Path
from unittest.mock import MagicMock

import httpx

from a_share_research.core.providers import sina_quotes

CAPTURES = Path(__file__).parents[1] / "policy" / "fixtures" / "sina"
PREOPEN = (CAPTURES / "20261119-0904-preopen.txt").read_text(encoding="utf-8")
INTRADAY = (CAPTURES / "20261119-0931-intraday.txt").read_text(encoding="utf-8")
CODES = ["600036", "000001", "920189", "600900"]


def _reply(text, status=200):
    return httpx.Response(status, request=httpx.Request("GET", "https://example.org"), content=text.encode("gbk"))


def _serve(monkeypatch, text):
    request = MagicMock(return_value=_reply(text))
    monkeypatch.setattr(sina_quotes._CLIENT, "get", request)
    monkeypatch.setattr("a_share_research.core.providers.http_common.time.sleep", lambda _: None)
    return request


def _line(text, code):
    return next(line for line in text.splitlines() if f"{code}=" in line)


def test_intraday_capture_parses_price_timestamp_and_previous_close(monkeypatch):
    request = _serve(monkeypatch, INTRADAY)
    quotes = sina_quotes.fetch_current_price_quotes(CODES)
    assert "sh600036,sz000001,bj920189,sh600900" in request.call_args.args[0]
    assert {code: (q.price, q.quote_as_of, q.previous_close, q.source) for code, q in quotes.items()} == {
        "600036": (43.33, "2026-11-19T09:30:58", 43.12, "sina"),
        "000001": (12.21, "2026-11-19T09:31:03", 12.2, "sina"),
        "920189": (14.69, "2026-11-19T09:30:54", 14.87, "sina"),
        "600900": (30.84, "2026-11-19T09:31:00", 30.68, "sina"),
    }


def test_malformed_fields_of_a_captured_line():
    def parse(line):
        code, values = sina_quotes.sina_fields(line, {"600036"})
        assert code == "600036"
        return sina_quotes.quote_from_fields(values)

    fields = _line(INTRADAY, "600036").split(",")
    for previous_close, expected in (("bad", None), ("", None)):
        variant = ",".join([*fields[:2], previous_close, *fields[3:]])
        assert parse(variant).previous_close == expected
    for bad_price in ("bad", "-1", "nan", "inf"):
        assert parse(",".join([*fields[:3], bad_price, *fields[4:]])) is None
    # Truncated before the date/time columns: the price survives, the timestamp does not.
    truncated = ",".join(fields[:6]) + '";'
    quote = parse(truncated)
    assert (quote.price, quote.quote_date, quote.quote_time, quote.previous_close, quote.suspended) == (
        43.33, None, None, 43.12, None)


def test_missing_symbol_and_network_failure_leave_no_quote(monkeypatch):
    only_one = _line(INTRADAY, "600036")
    request = _serve(monkeypatch, only_one)
    quotes = sina_quotes.fetch_current_price_quotes(["600036", "000001"])
    assert quotes["600036"].price == 43.33 and quotes["000001"] is None
    request.side_effect = httpx.ConnectError("network down")
    assert sina_quotes.fetch_current_price_quotes(["600036", "000001"]) == dict.fromkeys(["600036", "000001"])
    assert request.call_count == 3


def test_batches_split_at_the_size_limit_and_fail_independently(monkeypatch):
    # The monitor's holdings plus industry members exceed one request (899 symbols on 2026-11-20).
    monkeypatch.setattr(sina_quotes, "SINA_BATCH_SIZE", 3)
    request = _serve(monkeypatch, INTRADAY)
    quotes = sina_quotes.fetch_current_price_quotes(CODES)
    assert [call.args[0].split("list=")[1] for call in request.call_args_list] == [
        "sh600036,sz000001,bj920189", "sh600900"]
    assert all(quotes[code] is not None for code in CODES)
    request.side_effect = [_reply(INTRADAY), httpx.ConnectError("network down"), httpx.ConnectError("network down")]
    quotes = sina_quotes.fetch_current_price_quotes(CODES)
    assert quotes["600036"] is not None and quotes["600900"] is None


def test_http_error_discards_the_batch_even_if_it_contains_quote_lines(monkeypatch):
    monkeypatch.setattr(sina_quotes._CLIENT, "get", MagicMock(return_value=_reply(INTRADAY, status=503)))
    monkeypatch.setattr("a_share_research.core.providers.http_common.time.sleep", lambda _: None)
    assert sina_quotes.fetch_current_price_quotes(CODES) == dict.fromkeys(CODES)


def test_pre_open_zero_price_is_no_quote(monkeypatch):
    # Before the first trade Sina sends 0.000 as the current price next to a real previous close.
    assert _line(PREOPEN, "600036").split(",")[2:4] == ["43.120", "0.000"]
    request = _serve(monkeypatch, PREOPEN)
    assert sina_quotes.fetch_current_price_quotes(CODES) == dict.fromkeys(CODES)
    assert "sh600036,sz000001,bj920189,sh600900" in request.call_args.args[0]


def test_empty_batch_does_not_fetch(monkeypatch):
    request = _serve(monkeypatch, PREOPEN)
    assert sina_quotes.fetch_current_price_quotes([]) == {}
    request.assert_not_called()


def test_redirect_response_is_rejected(monkeypatch, caplog):
    monkeypatch.setattr(sina_quotes._CLIENT, "get", MagicMock(return_value=_reply(INTRADAY, status=302)))
    monkeypatch.setattr("a_share_research.core.providers.http_common.time.sleep", lambda _: None)
    with caplog.at_level("WARNING"):
        assert sina_quotes.fetch_current_price_quotes(CODES) == dict.fromkeys(CODES)
    assert any("HTTP 302" in record.message for record in caplog.records)
