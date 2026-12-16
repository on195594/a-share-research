"""Parsing of real cninfo periodic reports, flash reports and event announcements."""

import fcntl
import json
import multiprocessing
from pathlib import Path
import subprocess
from unittest.mock import patch

import pytest

from a_share_research import db, sources
from a_share_research.sources import announcement_document
from support.backup import PDF, SHA


@pytest.mark.parametrize("item", json.loads(
    (Path(__file__).parent / "data/periodic-announcements.json").read_text()
)["items"], ids=lambda item: item["raw"]["announcementTitle"])
def test_periodic_report_titles_with_and_without_ordinal_marker(item):
    doc = announcement_document(item["raw"], item["code"])
    assert doc is not None and doc.period == item["period"]
    assert doc.title == item["raw"]["announcementTitle"]
    assert doc.url == "https://static.cninfo.com.cn/" + item["raw"]["adjunctUrl"]


def test_official_event_date_is_not_a_financial_period():
    captured = json.loads((Path(__file__).parent / "data/announcements.json").read_text())
    for item in captured["items"]:
        doc = announcement_document(item["raw"], item["code"])
        assert doc.code.startswith(item["code"])
        assert doc.title and doc.announced.startswith("2026-")
        assert doc.period == ""
        assert doc.url.startswith("https://static.cninfo.com.cn/finalpage/")
        assert announcement_document(item["raw"], "000001") is None


@pytest.mark.parametrize("truncated", [True, False])
def test_announcement_page_cap_reaches_the_query_and_the_gap_text(monkeypatch, truncated):
    """A real captured row; only the cninfo transport is replaced, keeping the suite offline."""
    from copy import deepcopy

    from a_share_research import sources
    from a_share_research.research_tools import ResearchTools
    from support.reports import MATERIAL

    item = json.loads((Path(__file__).parent / "data/announcements.json").read_text())["items"][0]
    pages = []

    def query(code, days, text, category, max_pages):
        pages.append(max_pages)
        return [item["raw"]], {"since": "2026-05-10", "until": "2026-11-06", "query": text,
                               "truncated": truncated, "scanned": 1}

    monkeypatch.setattr(sources, "_query_announcements", query)
    # Not the production value, so a hard-coded page count or row count in the gap fails here.
    monkeypatch.setattr(sources, "ANNOUNCEMENT_MAX_PAGES", 2)
    material = deepcopy(MATERIAL)
    material.extra = {"catalog": {}, "gaps": []}
    result = ResearchTools(material, None).announcements(item["code"])
    assert pages == [2]
    assert result["documents"] and result["coverage"]["truncated"] is truncated
    assert material.extra["gaps"] == (
        [f"{item['code']} 公告检索超过60条，仅返回部分目录；请缩小关键词或时间范围。"] if truncated else [])
    assert material.extra["announcement_searches"][-1] == {"code": item["code"], **result["coverage"]}


def extract_pdf(data, pdf, contenders, extractions):
    db.DATA = data
    flock = fcntl.flock

    def acquire(fd, operation):
        assert operation == fcntl.LOCK_EX
        # Both processes have missed the unlocked cache before either can extract.
        contenders.wait(timeout=20)
        flock(fd, operation)

    with patch.object(fcntl, "flock", side_effect=acquire) as lock, patch.object(subprocess, "run", wraps=subprocess.run) as run:
        pages = sources._pages(pdf, SHA, "-layout")
    lock.assert_called_once()
    assert "100,000.52万元" in pages[0]
    with extractions.get_lock():
        extractions.value += sum(call.args[0][:2] == ["pdftotext", "-layout"] for call in run.call_args_list)


def test_concurrent_cache_misses_extract_once(tmp_path, monkeypatch):
    pdf = sources.store_pdf(tmp_path / "pdf", PDF.read_bytes(), SHA)
    data = tmp_path / "data"
    ctx = multiprocessing.get_context("spawn")
    contenders = ctx.Barrier(2)
    extractions = ctx.Value("i", 0)
    processes = [ctx.Process(target=extract_pdf, args=(data, pdf, contenders, extractions)) for _ in range(2)]
    for process in processes:
        process.start()
    try:
        for process in processes:
            process.join(30)
            assert process.exitcode == 0
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join()
    assert extractions.value == 1
    assert (data / ".pdf-extract.lock").is_file()
    monkeypatch.setattr(db, "DATA", data)
    with patch.object(fcntl, "flock", side_effect=AssertionError("缓存命中不应加锁")):
        assert "100,000.52万元" in sources._pages(pdf, SHA, "-layout")[0]
