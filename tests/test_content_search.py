"""K6 content search over real saved reports: scope, latest-report rule, literal matching and paging."""
import json

import pytest

from a_share_research import reading, research_queries, service
from support.continuation import BODY, RECORDS


def text_of(report_id, section="risks", index=0):
    return BODY[report_id][section][index]["text"]


def eligible(conn, code):
    return conn.execute(
        "SELECT r.id FROM reports r JOIN runs u ON u.id = r.run_id WHERE substr(r.code,1,6) = ? AND r.passed = 1"
        " AND u.status = 'done' AND u.kind = 'research' AND u.replay_of IS NULL"
        " AND json_extract(COALESCE(u.request,'{}'),'$.feedback') IS NULL ORDER BY r.created_at DESC, r.id DESC",
        (code,)).fetchall()


def test_default_scope_is_the_company_cards_report(conn):
    latest = research_queries.company_card(conn, "603606")["report_id"]
    phrase = text_of(latest)[:12]
    hits, _ = reading.search_items(conn, phrase, code="603606")
    assert hits and {h["report_id"] for h in hits} == {latest}
    assert hits[0]["location"].startswith("risks[") and hits[0]["period"] and phrase in hits[0]["text"]


def test_a_term_only_in_an_older_report_needs_history(conn):
    latest, older = 39, 37
    newer_text = json.dumps(BODY[latest], ensure_ascii=False)
    term = next(item["text"][:14] for item in BODY[older]["risks"] if item["text"][:14] not in newer_text)
    assert reading.search_items(conn, term, code="603606")[0] == []
    assert {h["report_id"] for h in reading.search_items(conn, term, code="603606", history=True)[0]} == {older}


def test_corrections_and_replays_never_appear_even_with_history(conn):
    ids = {r["report"]["id"] for r in RECORDS}
    assert {12, 143} <= ids  # 12 is a correction, 143 a replay of captured records
    # Each term is the excluded report's own searchable text, so only eligibility can keep it out.
    for report_id in (12, 143):
        term = BODY[report_id]["risks"][0]["text"][:14]
        hits, _ = reading.search_items(conn, term, history=True)
        assert report_id not in {h["report_id"] for h in hits}
        allowed = {row["id"] for row in eligible(conn, "600519")}
        assert {h["report_id"] for h in hits if h["code"].startswith("600519")} <= allowed


def test_every_term_must_match_and_case_is_ignored(conn):
    phrase = text_of(39)
    first, second = phrase[:6], phrase[-6:]
    assert reading.search_items(conn, f"{first} {second}", code="603606")[0]
    assert reading.search_items(conn, f"{first} 绝不会出现的词", code="603606")[0] == []


def test_section_filter_and_stance_text_are_supported(conn):
    hits, _ = reading.search_items(conn, text_of(39)[:12], code="603606", section="business")
    assert all(h["location"].startswith("business[") for h in hits)
    body = json.loads(conn.execute("SELECT body FROM reports WHERE id = 39").fetchone()["body"])
    body["stance"] = {"action": "等价格", "text": "立场说明里的独特短语甲乙丙", "cites": []}
    conn.execute("UPDATE reports SET body = ? WHERE id = 39", (json.dumps(body, ensure_ascii=False),))
    assert [h["location"] for h in reading.search_items(conn, "独特短语甲乙丙")[0]] == ["stance"]


def test_results_never_carry_the_verdict(conn):
    hits, _ = reading.search_items(conn, text_of(39)[:12], code="603606")
    assert set(hits[0]) == {"report_id", "code", "name", "created_at", "period", "location", "text"}


@pytest.mark.parametrize("query", ["的", "现金流", "不存在的搜索词XYZ"])
@pytest.mark.parametrize("history", [False, True])
def test_batch_boundaries_preserve_results_and_pagination(conn, monkeypatch, query, history):
    monkeypatch.setattr(reading, "SEARCH_REPORT_BATCH_SIZE", 1000)
    expected = [reading.search_items(conn, query, history=history, page=p, page_size=3)
                for p in (1, 2, 10)]
    monkeypatch.setattr(reading, "SEARCH_REPORT_BATCH_SIZE", 1)
    assert [reading.search_items(conn, query, history=history, page=p, page_size=3)
            for p in (1, 2, 10)] == expected


def test_scope_needs_one_named_company_and_ignores_fragments(conn):
    company, rest = reading.search_scope(conn, "东方电缆 现金流")
    assert company["code"] == "603606.SH" and rest == ["现金流"]
    company, rest = reading.search_scope(conn, "现金流 603606 下降")
    assert company["code"] == "603606.SH" and rest == ["现金流", "下降"]
    company, rest = reading.search_scope(conn, "东方电缆 603606 现金流")
    assert company["code"] == "603606.SH" and rest == ["现金流"]
    for query in ("东方电缆", "东方电缆 603606", "茅台 格力 现金流", "现金流 下降", "6036 现金流", "东 现金流", "1 2 3 4 5 东方电缆"):
        assert reading.search_scope(conn, query) is None, query


def test_library_answers_one_query_from_both_sides(conn):
    named = reading.library_results(conn, "茅台")
    assert [c["code"] for c in named["companies"]] == ["600519.SH"] and named["scope_company"] is None
    word = "现金流"
    content = reading.library_results(conn, word)
    assert content["companies"] == [] and content["hits"]
    hit = content["hits"][0]
    assert hit["label"] in reading.SEARCH_SECTIONS.values() and hit["url"].startswith(f"/reports/{hit['report_id']}")
    assert hit["latest"]["code"][:6] == hit["code"][:6]
    browse = reading.library_results(conn, "")
    assert len(browse["companies"]) == 3 and browse["hits"] == [] and not browse["error"]
    too_many = reading.library_results(conn, "一 二 三 四 五 六")
    assert "最多 5 个词" in too_many["error"] and too_many["hits"] == []


def test_tool_search_recognizes_the_same_company_and_links_to_its_matching_claim(conn):
    library = service.research_search(conn, "东方电缆 现金流")
    assert [company["report_id"] for company in library["companies"]] == [39]
    assert library["items"] and {item["code"] for item in library["items"]} == {"603606.SH"}
    hits, _ = reading.search_items(conn, "现金流", code="603606")
    for item, hit in zip(library["items"], hits, strict=True):
        assert item["path"] == reading.item_link(hit["report_id"], hit["location"])
        assert hit["text"].startswith(item["excerpt"].removesuffix("…"))
    assert library["path"] == "/research-library?q=%E4%B8%9C%E6%96%B9%E7%94%B5%E7%BC%86+%E7%8E%B0%E9%87%91%E6%B5%81&page=1"
    filtered = service.research_search(conn, "现金流", code="603606")
    assert filtered["items"] and "path" not in filtered
