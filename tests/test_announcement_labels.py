"""Code-side validation of the model's announcement-title labels; titles are fictional."""
import pytest

from a_share_research import announcement_labels as labels

META = {'step': labels.STAGE, 'usage': None, 'seconds': 1.0, 'error_kind': None, 'identity': {}, 'stop_reason': 'toolUse'}
TITLES = ['关于控股股东部分股份被司法冻结的公告', '关于召开股东大会的通知', '关于计提资产减值准备的公告']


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


def test_labels_return_in_title_order_and_keep_the_audit():
    run, _ = runner({'labels': [{'id': 3, 'label': 'impairment'}, {'id': 1, 'label': 'forced_stake_loss'},
                                {'id': 2, 'label': 'none'}]})
    calls = []
    assert labels.label(7, TITLES, calls, run=run) == ['forced_stake_loss', 'none', 'impairment']
    assert calls == [META]


@pytest.mark.parametrize(('submitted', 'problem'), [
    ([{'id': 1, 'label': 'none'}, {'id': 2, 'label': 'scandal'}, {'id': 3, 'label': 'none'}], "标题 2 的标签 'scandal' 不在枚举内"),
    ([{'id': 1, 'label': 'none'}, {'id': 3, 'label': 'none'}], '缺少标题编号 [2] 的标注'),
    ([{'id': 1, 'label': 'none'}, {'id': 2, 'label': 'none'}, {'id': 3, 'label': 'none'}, {'id': 4, 'label': 'none'}],
     '未知标题编号 4'),
    ([{'id': 1, 'label': 'none'}, {'id': 1, 'label': 'none'}, {'id': 3, 'label': 'none'}], '标题 1 重复标注'),
    ([{'id': '1', 'label': 'none'}], "未知标题编号 '1'"),
    ([{'id': 1, 'label': 'none', 'reason': 'x'}], '标注须为 {labels: [{id, label}]}'),
])
def test_invalid_labels_fail_the_whole_batch(submitted, problem):
    run, _ = runner({'labels': submitted})
    calls = []
    with pytest.raises(labels.LabelError, match=problem.replace('[', r'\[').replace(']', r'\]')):
        labels.label(7, TITLES, calls, run=run)
    assert calls == [META]


def test_no_submission_fails_and_submission_needs_the_single_audited_call():
    with pytest.raises(labels.LabelError, match='模型未提交公告标注'):
        labels.label(7, TITLES, [], run=runner()[0])
    with pytest.raises(ValueError, match='唯一一次模型调用'):
        labels.label(7, TITLES, [], run=runner({'labels': []}, record=False)[0])

    def twice(session):
        session._record(META)
        session._record(META)
    with pytest.raises(ValueError, match='只允许一次模型调用'):
        labels.label(7, TITLES, [], run=twice)


def test_batches_split_and_the_schema_closes_ids_and_labels(monkeypatch):
    monkeypatch.setattr(labels, 'BATCH_SIZE', 2)
    run, seen = runner(lambda titles: {'labels': [{'id': i, 'label': 'none'} for i in range(1, len(titles) + 1)]})
    calls = []
    assert labels.label(7, TITLES, calls, run=run) == ['none'] * 3
    assert seen == [TITLES[:2], TITLES[2:]] and len(calls) == 2
    item = labels.submit_schema(2)['properties']['labels']['items']
    assert item['properties']['id'] == {'enum': [1, 2]}
    assert item['properties']['label'] == {'enum': list(labels.SEVERITY)}
