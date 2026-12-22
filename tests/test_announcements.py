"""Parsing of real cninfo periodic reports, flash reports and event announcements."""

import fcntl
import json
import multiprocessing
from pathlib import Path
import subprocess
from unittest.mock import patch

import pytest

from a_share_research import announcement_labels as labels, db, fast_mcp, runner_process, sources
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
        [f"{item['code']} 公告检索超过60条，仅返回部分目录。"] if truncated else [])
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


META = {'step': labels.STAGE, 'usage': None, 'seconds': 1.0, 'error_kind': None, 'identity': {'pi_version': '1.9.1'}, 'stop_reason': 'toolUse'}
TITLES = ['关于控股股东部分股份被司法冻结的公告', '关于召开股东大会的通知', '关于计提资产减值准备的公告']


def _expected_call(meta=META, *, active=None, code_commit=None, created_at=None):
    import hashlib
    from a_share_research import model_profile, prompts

    active = model_profile.load_active() if active is None else active
    system = prompts.render_prompt(f'{labels.STAGE}_system.j2')
    return meta | {
        'created_at': created_at,
        'identity': meta['identity'] | {
            'profile_sha256': active.sha256,
            'code_commit': code_commit,
            'instruction': {
                'source': labels.INSTRUCTION_SOURCE,
                'version': labels.INSTRUCTION_VERSION,
                'sha256': hashlib.sha256(system.encode('utf-8')).hexdigest(),
            },
        },
    }


def label(scan_id, titles, calls, *, run):
    from a_share_research import model_profile

    return labels.label(scan_id, titles, calls.append, active_profile=model_profile.load_active(),
                        pi_runtime=runner_process.resolve_pi_runtime(), run=run)


def runner(*submissions, record=True):
    """A fake runner: one audited model call, then the given submission(s) through the session's tools."""
    seen = []

    def run(session):
        seen.append(session.titles)
        if record:
            session._record(META)
        for submission in submissions:
            session._submit(submission(session.titles) if callable(submission) else submission)
    return run, seen


def test_label_batches_pin_runtime_and_preserve_usage_on_mismatch(pi_pointer, monkeypatch):
    calls = []
    monkeypatch.setattr(labels, "BATCH_SIZE", 1)

    def upgrade(session):
        assert session.pi_runtime.version == "1.9.1"
        pi_pointer.write_text("1.10.0")
        session._record(META)
        session._submit({"labels": [{"id": 1, "label": "none"}]})

    assert label(7, TITLES, calls, run=upgrade) == ["none"] * 3

    def upgrade_with_stale_receipt(session):
        assert session.pi_runtime.version == "1.10.0"
        session._record(META | {"usage": {"input": 17}})

    with pytest.raises(runner_process.RunnerError, match="Pi 版本"):
        label(8, TITLES, calls, run=upgrade_with_stale_receipt)

    assert calls[-1]["usage"] == {"input": 17}


def test_labels_return_in_title_order_and_keep_the_audit(monkeypatch):
    monkeypatch.setenv('GIT_COMMIT', 'label-audit-commit')
    monkeypatch.setattr(db, 'now', lambda: '2026-10-30T20:37:09+08:00')
    forged = META | {
        'identity': META['identity'] | {
            'profile_sha256': 'forged',
            'code_commit': 'forged',
            'instruction': {'source': 'forged'},
        },
    }
    seen = []

    def run(session):
        seen.append(session.titles)
        session._record(forged)
        session._submit({'labels': [{'id': 3, 'label': 'impairment'}, {'id': 1, 'label': 'forced_stake_loss'},
                                    {'id': 2, 'label': 'none'}]})

    calls = []
    assert label(7, TITLES, calls, run=run) == ['forced_stake_loss', 'none', 'impairment']
    assert calls == [_expected_call(code_commit='label-audit-commit', created_at='2026-10-30T20:37:09+08:00')]
    serialized = json.dumps(calls, ensure_ascii=False)
    assert 'forged' not in serialized and all(title not in serialized for title in TITLES)


@pytest.mark.parametrize(('submitted', 'problem'), [
    ([{'id': 1, 'label': 'none'}, {'id': 2, 'label': 'scandal'}, {'id': 3, 'label': 'none'}], "标题 2 的标签 'scandal' 不在枚举内"),
    ([{'id': 1, 'label': 'none'}, {'id': 3, 'label': 'none'}], '缺少标题编号 [2] 的标注'),
    ([{'id': 1, 'label': 'none'}, {'id': 2, 'label': 'none'}, {'id': 3, 'label': 'none'}, {'id': 4, 'label': 'none'}],
     '未知标题编号 4'),
    ([{'id': 1, 'label': 'none'}, {'id': 1, 'label': 'none'}, {'id': 3, 'label': 'none'}], '标题 1 重复标注'),
    ([{'id': '1', 'label': 'none'}], "未知标题编号 '1'"),
    ([{'id': 1, 'label': 'none', 'reason': 'x'}], '标注须为 {labels: [{id, label}]}'),
])
def test_invalid_labels_fail_the_whole_batch(submitted, problem, monkeypatch):
    monkeypatch.setattr(db, 'now', lambda: '2026-10-30T20:37:10+08:00')
    run, _ = runner({'labels': submitted})
    calls = []
    with pytest.raises(labels.LabelError, match=problem.replace('[', r'\[').replace(']', r'\]')):
        label(7, TITLES, calls, run=run)
    assert calls == [_expected_call(created_at='2026-10-30T20:37:10+08:00')]


def test_no_submission_fails_and_submission_needs_the_single_audited_call():
    with pytest.raises(labels.LabelError, match='模型未提交公告标注'):
        label(7, TITLES, [], run=runner()[0])
    with pytest.raises(ValueError, match='唯一一次模型调用'):
        label(7, TITLES, [], run=runner({'labels': []}, record=False)[0])

    def twice(session):
        session._record(META)
        session._record(META)
    with pytest.raises(ValueError, match='只允许一次模型调用'):
        label(7, TITLES, [], run=twice)


def test_batches_split_and_the_schema_closes_ids_and_labels(monkeypatch):
    monkeypatch.setattr(labels, 'BATCH_SIZE', 2)
    run, seen = runner(lambda titles: {'labels': [{'id': i, 'label': 'none'} for i in range(1, len(titles) + 1)]})
    calls = []
    assert label(7, TITLES, calls, run=run) == ['none'] * 3
    assert seen == [TITLES[:2], TITLES[2:]] and len(calls) == 2
    item = labels.submit_schema(2)['properties']['labels']['items']
    assert item['properties']['id'] == {'enum': [1, 2]}
    assert item['properties']['label'] == {'enum': list(labels.SEVERITY)}


def test_label_session_mcp_wire_isolates_tools_and_enforces_audit():
    import anyio
    from jsonschema import ValidationError as SchemaValidationError
    from mcp.client.session import ClientSession
    from mcp.shared.exceptions import MCPError
    from mcp.shared.memory import create_client_server_memory_streams
    from a_share_research import model_profile

    active = model_profile.load_active()

    async def roundtrip():
        calls = []
        session = labels.LabelSession(7, TITLES[:2], active, calls.append, pi_runtime=runner_process.resolve_pi_runtime())
        async with create_client_server_memory_streams() as (client_io, server_io), anyio.create_task_group() as group:
            group.start_soon(session.serve, *server_io)
            async with ClientSession(*client_io) as client:
                await client.initialize()
                resources = (await client.list_resources()).resources
                assert [str(r.uri) for r in resources] == [fast_mcp.CONTEXT_URI]
                with pytest.raises(MCPError):
                    await client.read_resource('research://run/context')
                ctx = json.loads((await client.read_resource(fast_mcp.CONTEXT_URI)).contents[0].text)
                assert set(ctx) == {'task_id', 'step', 'role', 'budget', 'submit', 'max_attempts', 'tools',
                                    'profile_sha256', 'remaining_ms', 'system_prompt', 'prompt'}
                assert (ctx['task_id'], ctx['max_attempts'], ctx['submit'], ctx['tools']) == (7, 1, 'submit_labels', ['submit_labels'])
                assert {t.name for t in (await client.list_tools()).tools} == {'submit_labels', 'record_call'}
                assert (await client.call_tool('record_call', META)).structured_content == {'attempt': 1}
                bad = await client.call_tool('submit_labels', {'labels': [{'id': 1, 'label': 'none'}]})
                assert bad.is_error and '缺少标题编号' in bad.structured_content['error']
                ok = await client.call_tool('submit_labels', {'labels': [
                    {'id': 2, 'label': 'none'}, {'id': 1, 'label': 'forced_stake_loss'},
                ]})
                assert not ok.is_error and ok.structured_content == {'status': 'accepted'}
            await client_io[1].aclose()
        assert session.labels == ['forced_stake_loss', 'none']
        assert len(calls) == 1 and calls == [_expected_call(active=active, created_at=calls[0]['created_at'])]

    anyio.run(roundtrip)

    for bad_tool, bad_args, expected_exc in (
        ('read_disclosure', {'source': 'D0'}, MCPError),
        ('submit_labels', {'labels': []}, ValueError),
        ('record_call', META | {'step': 'author'}, SchemaValidationError),
        ('record_call', META | {'messages': []}, SchemaValidationError),
    ):
        async def reject():
            calls = []
            session = labels.LabelSession(7, TITLES[:1], active, calls.append, pi_runtime=runner_process.resolve_pi_runtime())
            with pytest.RaisesGroup(expected_exc):
                async with create_client_server_memory_streams() as (client_io, server_io), anyio.create_task_group() as group:
                    group.start_soon(session.serve, *server_io)
                    async with ClientSession(*client_io) as client:
                        await client.initialize()
                        with pytest.raises(MCPError):
                            await client.call_tool(bad_tool, bad_args)
                    await client_io[1].aclose()
            assert isinstance(session.failure, expected_exc)
            assert session.labels is None and calls == []

        anyio.run(reject)


def test_label_prompt_covers_exact_enum_without_leaking_host_severity():
    import re
    from a_share_research import model_profile

    ctx = labels.LabelSession(1, TITLES[:1], model_profile.load_active(), [].append,
                              pi_runtime=runner_process.resolve_pi_runtime())._context()
    documented = re.findall(r'^- ([a-z_]+)：', ctx['system_prompt'], flags=re.M)
    assert len(documented) == len(set(documented))
    assert set(documented) == set(labels.SEVERITY)
    # Severity scores (2 / 3) and scan dispatch rules stay in host code, not in the semantic labeling prompt.
    assert 'SEVERITY' not in ctx['system_prompt'] and 'severity' not in ctx['system_prompt'].lower()
