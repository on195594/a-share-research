"""Company identity regressions on captured reports and real TuShare daily bars.

Code-form and review-status changes below are isolated test variants of those records.
"""

from datetime import date
import json
from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient
import pytest

from a_share_research import reading, research_queries
from a_share_research.companies import due_report

COVERAGE_REPORTS = {
    r["id"]: r
    for r in json.loads((Path(__file__).resolve().parents[1] / "tests/data/report-coverage.json").read_text())["reports"]
}


@pytest.fixture
def conn(web):
    return web.conn


@pytest.fixture
def client(web):
    url = web.settings.base_url
    with TestClient(web.app, base_url=url, follow_redirects=False) as browser:
        assert browser.post("/auth/dev", headers={"Origin": url}).status_code == 303
        yield browser


@pytest.mark.parametrize("code", ["603606", "603606.SH"])
def test_stock_page_finds_company_history(client, code):
    response = client.get(f"/stock/{code}")
    assert response.status_code == 200
    assert "东方电缆" in response.text
    for report_id in (37, 39):
        assert f'href="/reports/{report_id}"' in response.text


@pytest.mark.parametrize("code", ["603606.SS", "abc"])
def test_stock_page_rejects_invalid_codes(client, code):
    assert client.get(f"/stock/{code}").status_code == 404


@pytest.fixture(params=[("603606.SH", "603606"), ("603606", "603606.SH")])
def mixed_codes(conn, request):
    old, new = request.param
    conn.executemany("UPDATE reports SET code = ? WHERE id = ?", [(old, 37), (new, 39)])
    return old, new


def test_latest_reports_deduplicate_mixed_codes(conn, mixed_codes):
    for code in ("603606", "603606.SH"):
        assert [r["id"] for r in reading.latest_reports(conn, codes=[code])] == [39]
    latest = reading.latest_reports(conn)
    assert [r["id"] for r in latest if r["code"][:6] == "603606"] == [39]
    # Other captured companies still retain their latest formal reports.
    assert {(r["code"][:6], r["id"]) for r in latest} == {
        ("603606", 39), ("600519", 11), ("000651", 25),
    }


def test_historical_report_links_to_latest_formal_report(client, mixed_codes):
    response = client.get("/reports/37")
    assert response.status_code == 200
    assert "正在阅读历史报告" in response.text
    assert 'href="/reports/39"' in response.text
    assert "最新正式研究（复核通过）" in response.text


def test_failed_latest_report_stays_off_shortlist_and_links_to_last_passed_on_company_page(client, conn, mixed_codes):
    # Status-only variant: preserve the captured report content and historical passed report.
    conn.execute("UPDATE reports SET passed = 0 WHERE id = 39")
    conn.execute("UPDATE runs SET status = 'failed' WHERE id = (SELECT run_id FROM reports WHERE id = 39)")
    home = client.get("/")
    assert home.status_code == 200
    research = client.get("/research")
    assert research.status_code == 200
    cards = [c for c in research.context["companies"] if c["code"][:6] == "603606"]
    assert len(cards) == 1 and cards[0]["id"] == 39 and not cards[0]["passed"]
    card_id = f'id="card-{cards[0]["code"]}"'
    assert card_id not in home.text
    assert card_id not in research.text
    response = client.get(f"/stock/{cards[0]['code']}")
    assert response.status_code == 200
    card = response.context["card"]
    assert card["id"] == 39 and card["last_passed"]["id"] == 37 and card["last_passed"]["passed"] == 1
    assert card["summary"] == "" and card["verdict"] is None
    assert "上次通过的判断：" in response.text
    assert 'href="/reports/37"' in response.text


def _coverage(report: dict) -> str:
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE reports (period TEXT, body TEXT)")
    connection.execute("INSERT INTO reports VALUES (?, ?)", (report["period"], json.dumps({"table": report["table"]})))
    return connection.execute(f"SELECT {research_queries.COVERAGE} FROM reports r").fetchone()[0]


def test_early_reports_cover_their_newer_financial_table():
    # 茅台, 五粮液 and 比亚迪 recorded the prior annual report as period while their tables held the half year.
    for report_id in (5, 6, 7):
        assert COVERAGE_REPORTS[report_id]["period"] == "2025-12-31"
        assert _coverage(COVERAGE_REPORTS[report_id]) == "2026-06-30"
    assert _coverage(COVERAGE_REPORTS[37]) == "2026-06-30"
    assert _coverage(COVERAGE_REPORTS[35]) == "2026-09-30"


def test_due_report_follows_statutory_deadlines():
    assert due_report(date(2026, 10, 27)) == ("2026-06-30", "2026 年半年报")
    assert due_report(date(2026, 10, 31)) == ("2026-06-30", "2026 年半年报")  # the deadline day itself is allowed
    assert due_report(date(2026, 11, 1)) == ("2026-09-30", "2026 年三季报")
    # Annual and first-quarter reports share 04-30; until then the third quarter stays the latest due.
    assert due_report(date(2027, 4, 30)) == ("2026-09-30", "2026 年三季报")
    assert due_report(date(2027, 5, 1)) == ("2027-03-31", "2027 年一季报")
    assert due_report(date(2027, 9, 1)) == ("2027-06-30", "2027 年半年报")
