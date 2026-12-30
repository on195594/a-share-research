"""Parsing of real cninfo periodic reports, flash reports and event announcements."""

import json
from pathlib import Path

import pytest

from a_share_research import announcement_labels as labels, db
from a_share_research.sources import announcement_document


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


META = {'step': labels.STAGE, 'usage': None, 'seconds': 1.0, 'error_kind': None, 'identity': {'pi_version': '1.9.1'}, 'stop_reason': 'toolUse'}
TITLES = ['关于控股股东部分股份被司法冻结的公告', '关于召开股东大会的通知', '关于计提资产减值准备的公告']


def _expected_call(meta=META, *, active=None, code_commit=None, created_at=None):
    import hashlib
    from a_share_research import model_profile, prompts

    active = model_profile.load_active() if active is None else active
    system = labels.system_prompt()
    return meta | {
        'created_at': created_at,
        'identity': meta['identity'] | {
            'profile_sha256': active.sha256,
            'code_commit': code_commit,
            'instruction': {
                'source': 'a_share_research/prompts/announcement/system.j2',
                'version': prompts.wording_version('announcement'),
                'sha256': hashlib.sha256(system.encode('utf-8')).hexdigest(),
            },
        },
    }


def label(scan_id, titles, calls, *, run):
    from a_share_research import model_profile

    return labels.label(scan_id, titles, calls.append, active_profile=model_profile.load_active(), run=run)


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


def test_label_instructions_match_the_submit_contract(tmp_path, monkeypatch):
    from a_share_research import prompts

    resource = 'announcement/labels.json'
    keys = labels.submit_schema(1)['properties']['labels']['items']['properties']['label']['enum']
    meanings = json.loads((prompts._ROOT / resource).read_text())
    system = labels.system_prompt()
    assert all(f'{key}：{meanings[key]}' in system for key in keys)

    monkeypatch.setattr(prompts, '_ROOT', tmp_path)
    path = tmp_path / resource
    path.parent.mkdir()
    for changed in ({k: v for k, v in meanings.items() if k != keys[0]}, meanings | {'unregistered': '新类别'}):
        path.write_text(json.dumps(changed))
        with pytest.raises(ValueError, match='labels.json'):
            labels.system_prompt()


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


def test_batches_split_and_the_schema_closes_ids_and_labels(monkeypatch):
    monkeypatch.setattr(labels, 'BATCH_SIZE', 2)
    run, seen = runner(lambda titles: {'labels': [{'id': i, 'label': 'none'} for i in range(1, len(titles) + 1)]})
    calls = []
    assert label(7, TITLES, calls, run=run) == ['none'] * 3
    assert seen == [TITLES[:2], TITLES[2:]] and len(calls) == 2
    item = labels.submit_schema(2)['properties']['labels']['items']
    assert item['properties']['id'] == {'enum': [1, 2]}
    assert item['properties']['label'] == {'enum': list(labels.SEVERITY)}
