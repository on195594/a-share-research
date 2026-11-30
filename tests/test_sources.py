"""Concurrent page extraction of the captured 工业富联 buyback announcement."""

import fcntl
import multiprocessing
import subprocess
from unittest.mock import patch

from a_share_research import db, sources
from support.backup import PDF, SHA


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
