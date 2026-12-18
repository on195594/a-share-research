"""Scheduled CLI delivery, through the ashare subprocess boundary."""
from datetime import datetime
import importlib.util
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'ops/hermes'


def _load_hermes(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), SOURCE / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sys.path.insert(0, str(SOURCE))
import ashare_schedule as schedule


@pytest.fixture
def ashare_cli(tmp_path, monkeypatch):
    """A real subprocess boundary with scripted MCP data and exit statuses."""
    config = tmp_path / "hermes-assistant.json"
    config.write_text(json.dumps({"url": "https://stock.test/mcp", "token": "fixture-assistant"}))
    config.chmod(0o600)
    monkeypatch.setenv("ASHARE_HERMES_CONFIG", str(config))
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    program = tmp_path / "ashare"
    program.write_text(f"#!{sys.executable}\n" + """\
import json
from pathlib import Path
import sys

root = Path(__file__).parent
config_flag, config, verb, name, json_flag, raw = sys.argv[1:]
assert (config_flag, config, verb, json_flag) == ('--config', str(root / 'hermes-assistant.json'), 'call', '--json')
args = json.loads(raw)
with (root / 'calls.jsonl').open('a') as calls:
    print(json.dumps([name, args]), file=calls)
reply = json.loads((root / (name + '.reply')).read_text())
if reply['delay']:
    import time
    time.sleep(reply['delay'])

def echo_inputs(value):
    if isinstance(value, dict):
        return {k: echo_inputs(v) for k, v in value.items()}
    if isinstance(value, list):
        return [echo_inputs(v) for v in value]
    if isinstance(value, str) and value in ('$request_id', '$expected_activation_id', '$slot', '$job', '$run_id'):
        return args[value[1:]]
    return value

print(json.dumps({'ok': True, 'result': {'data': echo_inputs(reply['data'])}}))
print(reply['stderr'], file=sys.stderr)
sys.exit(reply['code'])
""")
    program.chmod(0o700)

    class Client:
        def reply(self, name, data=None, *, code=0, stderr="", delay=0):
            (tmp_path / (name + ".reply")).write_text(json.dumps(dict(data=data, code=code, stderr=stderr, delay=delay)))

        @property
        def calls(self):
            log = tmp_path / "calls.jsonl"
            return [(name, args) for name, args in map(json.loads, log.read_text().splitlines())] if log.exists() else []

    return Client()


@pytest.fixture
def client(monkeypatch, tmp_path, ashare_cli):
    # All cron entry points run under this isolated HOME.
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    return ashare_cli


SCRIPTS = {
    'stop_alert': ['a-stock-stop-alert.sh'],
    'daily_brief': ['a-stock-daily-brief.sh'],
    'advisor_scan': ['a-share-advisor.sh'],
    'advisor_weekly': ['a-share-advisor-weekly.sh'],
    'capital_decide': ['a-share-capital-decide.sh'],
}


def invoke(job):
    script, *args = SCRIPTS[job]
    return subprocess.run([str(SOURCE / script), *args], text=True, capture_output=True, timeout=10)


def reply(client, job, status, *, text='', result=None, **fields):
    client.reply('schedule_run', dict(job=job, slot='$slot', status=status, run_id=41,
                                     text=text, result=result, **fields))


@pytest.mark.parametrize('job', SCRIPTS)
@pytest.mark.parametrize('ack_fails', [False, True])
def test_entry_points_preserve_body_after_failed_ack(client, tmp_path, job, ack_fails):
    expected = '时段正文\n'
    reply(client, job, 'ready', text=expected, result={})
    client.reply('schedule_ack', {'run_id': '$run_id', 'status': 'acked'}, code=1 if ack_fails else 0,
                 stderr='private diagnostic')
    run = invoke(job)
    assert run.returncode == 0, run.stderr
    if ack_fails:
        assert run.stdout.startswith(expected) and '送达确认失败' in run.stdout[len(expected):]
        assert len(run.stdout[len(expected):].splitlines()) == 1
    else:
        assert run.stdout == expected
    assert 'private' not in run.stdout + run.stderr
    (tool, args), ack = client.calls
    assert tool == 'schedule_run' and args['job'] == job and set(args) == {'job', 'slot'}
    assert ack == ('schedule_ack', {'run_id': 41})
    assert [p.suffix for p in (tmp_path/'home').rglob('*') if p.is_file()] == ['.lock']


@pytest.mark.parametrize('job,slot', [
    ('stop_alert', '2027-01-01T00:00'), ('daily_brief', '2027-01-01'), ('advisor_scan', '2027-01-01'),
    ('advisor_weekly', '2026-W53'),
])
def test_slot_uses_shanghai_and_iso_week(monkeypatch, job, slot):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls.fromisoformat('2026-12-31T16:04:59+00:00').astimezone(tz)
    monkeypatch.setattr(schedule, 'datetime', Clock)
    assert schedule.current_slot(job) == slot


@pytest.mark.parametrize('status,output,code', [('acked', '', 0), ('expired', '时段已过期\n', 0), ('failed', '', 1)])
def test_finished_receipts_only_ready_can_ack(client, status, output, code):
    reply(client, 'daily_brief', status, text='时段已过期\n' if status == 'expired' else '', error_code='policy', error='采集失败')
    run = invoke('daily_brief')
    assert (run.returncode, run.stdout) == (code, output)
    assert ('policy：采集失败' in run.stderr) == (status == 'failed')
    assert len(client.calls) == 1


def test_reject_wrong_slot_and_wrong_ack(client):
    client.reply('schedule_run', dict(status='ready', job='stop_alert', slot='2026-01', text='wrong', run_id=41))
    run = invoke('daily_brief')
    assert run.returncode == 1 and not run.stdout and '时段不符' in run.stderr and len(client.calls) == 1
    reply(client, 'daily_brief', 'ready', text='正确正文')
    client.reply('schedule_ack', dict(run_id=42, status='acked'))
    run = invoke('daily_brief')
    assert run.returncode == 0 and run.stdout.splitlines()[0] == '正确正文' and '确认失败' in run.stdout.splitlines()[1]


def test_flush_completes_before_ack(monkeypatch):
    events = []
    class Output(StringIO):
        def flush(self):
            events.append(('flush', self.getvalue()))
    def call(name, args, *, timeout):
        events.append((name, args))
        return dict(job='daily_brief', slot='2026-11-20', run_id=41,
                    status='ready' if name == 'schedule_run' else 'acked', text='正文')
    monkeypatch.setattr(schedule, 'tool', call)
    schedule.deliver('daily_brief', '2026-11-20', stdout=Output())
    assert events == [('schedule_run', dict(job='daily_brief', slot='2026-11-20')),
                      ('flush', '正文'), ('schedule_ack', {'run_id': 41})]


@pytest.mark.parametrize('recover', [False, True])
def test_exit_21_retries_same_slot_every_twenty_seconds_for_at_most_240(client, tmp_path, monkeypatch, capsys, recover):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls.fromisoformat('2026-11-23T10:30:00+08:00')
    monkeypatch.setattr(schedule, 'datetime', Clock)
    now = 0
    waits = []
    def sleep(seconds):
        nonlocal now
        now += seconds
        waits.append(seconds)
        if now >= 260:
            pytest.fail('retry exceeded 240 seconds')
        if recover and now == 240:
            reply(client, 'stop_alert', 'ready', text='恢复\n')
    monkeypatch.setattr(schedule, 'time', SimpleNamespace(sleep=sleep, monotonic=lambda: now))
    client.reply('schedule_run', code=21)
    client.reply('schedule_ack', dict(run_id=41, status='acked'))
    status = schedule.main(['stop_alert'])
    out = capsys.readouterr()
    assert waits == [20] * 12
    assert len([1 for name, _ in client.calls if name == 'schedule_run']) == 13
    assert len({args['slot'] for name, args in client.calls if name == 'schedule_run'}) == 1
    assert status == int(not recover) and out.out == ('恢复\n' if recover else '')
    assert ('重试时限' in out.err) != recover
    assert [p.suffix for p in (tmp_path/'home').rglob('*') if p.is_file()] == ['.lock']


@pytest.mark.parametrize('job', SCRIPTS)
def test_held_task_lock_is_silent(client, job):
    with schedule.task_lock(schedule.lock_path(job)):
        run = invoke(job)
    assert (run.returncode, run.stdout, run.stderr, client.calls) == (0, '', '', [])


def test_ack_retries_within_the_run_deadline(monkeypatch):
    now = 0
    attempts = []
    def sleep(seconds):
        nonlocal now
        now += seconds
        assert now <= 240
    def call(name, args, *, timeout):
        attempts.append((now, name))
        if name == 'schedule_run' and now == 220:
            return dict(run_id=41, job='daily_brief', slot='2026-11-20', status='ready', text='日报')
        raise schedule.ToolsError('发布暂停', retryable=True)
    monkeypatch.setattr(schedule, 'tool', call)
    monkeypatch.setattr(schedule, 'time', SimpleNamespace(sleep=sleep, monotonic=lambda: now))
    stream = StringIO()
    schedule.deliver('daily_brief', '2026-11-20', stdout=stream, deadline=240)
    assert attempts[-2:] == [(220, 'schedule_run'), (220, 'schedule_ack')]
    assert stream.getvalue().startswith('日报\n【定时任务失败】运行 #41 送达确认失败')


def test_each_call_gets_its_own_retry_window(monkeypatch):
    # A pause early in a long scan poll must not leave the later ack without retries.
    now = 0
    failures = {0, 300, 600}
    def sleep(seconds):
        nonlocal now
        now += seconds
    def call(name, args, *, timeout):
        if now in failures:
            failures.discard(now)
            raise schedule.ToolsError('暂不可用', retryable=True)
        if name == 'schedule_ack':
            return dict(run_id=41, status='acked')
        status = 'ready' if now >= 600 else 'running'
        return dict(run_id=41, job='advisor_scan', slot='2026-11-20', status=status, text='扫描\n')
    monkeypatch.setattr(schedule, 'tool', call)
    monkeypatch.setattr(schedule, 'time', SimpleNamespace(sleep=sleep, monotonic=lambda: now))
    stream = StringIO()
    schedule.deliver('advisor_scan', '2026-11-20', stdout=stream, deadline=900)
    assert stream.getvalue() == '扫描\n' and not failures


def test_untransient_unknown_outcome_is_not_retried(monkeypatch):
    calls = []
    def call(name, args, *, timeout):
        calls.append(name)
        raise schedule.ToolsError('回执超限')
    monkeypatch.setattr(schedule, 'tool', call)
    with pytest.raises(schedule.ToolsError, match='回执超限'):
        schedule.deliver('daily_brief', '2026-11-20', stdout=StringIO())
    assert calls == ['schedule_run']


def test_backlog_scan_is_delivered_before_today(monkeypatch):
    calls = []
    rows = {'2026-11-19': 'ready', '2026-11-20': 'ready'}
    def call(name, args, *, timeout):
        calls.append((name, args))
        if name == 'schedule_ack':
            return dict(run_id=args['run_id'], status='acked')
        slot = '2026-11-19' if len(calls) == 1 else args['slot']
        return dict(run_id=int(slot[-2:]), job='advisor_scan', slot=slot, status=rows[slot], text=slot + '\n')
    monkeypatch.setattr(schedule, 'tool', call)
    stream = StringIO()
    schedule.deliver('advisor_scan', '2026-11-20', stdout=stream)
    assert stream.getvalue() == '2026-11-19\n2026-11-20\n'
    assert calls == [('schedule_run', dict(job='advisor_scan', slot='2026-11-20')), ('schedule_ack', {'run_id': 19}),
                     ('schedule_run', dict(job='advisor_scan', slot='2026-11-20')), ('schedule_ack', {'run_id': 20})]


def test_only_scans_accept_an_earlier_slot(monkeypatch):
    monkeypatch.setattr(schedule, 'tool', lambda name, args, *, timeout: dict(
        run_id=1, job='daily_brief', slot='2026-11-19', status='ready', text='旧'))
    with pytest.raises(schedule.ToolsError, match='时段不符'):
        schedule.deliver('daily_brief', '2026-11-20', stdout=StringIO())


@pytest.mark.parametrize("status", ["failed", "expired", "acked"])
def test_terminal_backlog_delivers_disclosures_and_continues_today(monkeypatch, status):
    args = dict(job="advisor_scan", slot="2026-11-20")
    rows = iter([
        dict(run_id=40, job="advisor_scan", slot="2026-11-19", status=status,
             error_code="scan_error", error="昨日部分失败", result={"has_body": True},
             text="昨日披露\n昨日部分失败\n" if status == "expired" else "昨日披露\n"),
        dict(run_id=41, **args, status="ready", text="今日披露\n"),
        dict(run_id=41, status="acked"),
    ])
    calls = []
    def call(name, arguments, **kwargs):
        calls.append((name, arguments))
        return next(rows)
    monkeypatch.setattr(schedule, "tool", call)
    stream = StringIO()
    schedule.deliver(**args, stdout=stream)
    assert calls == [("schedule_run", args), ("schedule_run", args), ("schedule_ack", {"run_id": 41})]
    assert ("昨日披露" in stream.getvalue()) == (status != "acked")
    assert ("昨日部分失败" in stream.getvalue()) == (status != "acked")
    assert stream.getvalue().endswith("今日披露\n")


@pytest.mark.parametrize("job, pause, collect, limit", [("stop_alert", 0, 20, 29), ("daily_brief", 240, 29, 270)])
def test_policy_run_and_ack_share_remaining_subprocess_budget(monkeypatch, tmp_path, capsys, job, pause, collect, limit):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls.fromisoformat("2026-11-23T10:34:30+08:00")
    monkeypatch.setattr(schedule, "datetime", Clock)
    monkeypatch.setattr(sys, "argv", ["ashare_schedule.py"])
    monkeypatch.setenv(f"ASHARE_{job.upper()}_STATE", str(tmp_path / "state.json"))
    elapsed = 0
    calls = []
    def sleep(seconds):
        nonlocal elapsed
        elapsed += seconds
    monkeypatch.setattr(schedule, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep))
    def run(argv, *, timeout, **kwargs):
        nonlocal elapsed
        name, _, payload = argv[-3:]
        calls.append((name, timeout))
        if name == "schedule_run":
            args = json.loads(payload)
            if elapsed < pause:
                return subprocess.CompletedProcess(argv, 21)
            assert args["slot"] == ("2026-11-23T10:30" if job == "stop_alert" else "2026-11-23")
            elapsed += collect
            row = dict(**args, run_id=1, status="ready", text="止损\n")
        else:
            elapsed += min(39, timeout)
            if timeout < 39:
                raise subprocess.TimeoutExpired(argv, timeout)
            row = dict(run_id=1, status="acked")
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"ok": True, "result": {"data": row}}))
    monkeypatch.setattr(schedule.subprocess, "run", run)
    assert schedule.main([job]) == 0
    assert elapsed == limit, calls
    assert calls[-2:] == [("schedule_run", limit - pause), ("schedule_ack", limit - pause - collect)]
    assert "确认失败" in capsys.readouterr().out


@pytest.mark.parametrize("failure", ["exit22", "timeout"])
@pytest.mark.parametrize("name", ["schedule_run", "schedule_ack"])
def test_transient_cli_retries_identical_arguments(monkeypatch, ashare_cli, failure, name):
    args = dict(job="daily_brief", slot="2026-11-20")
    ready = dict(**args, run_id=41, status="ready", text="日报")
    acked = dict(run_id=41, status="acked")
    ashare_cli.reply("schedule_run", ready)
    ashare_cli.reply("schedule_ack", acked)
    ashare_cli.reply(name, code=22 if failure == "exit22" else 0, delay=5 if failure == "timeout" else 0)
    # A short per-call budget drives a real subprocess timeout; advance replies at the retry boundary.
    def recover(seconds):
        assert seconds == .5
        ashare_cli.reply(name, ready if name == "schedule_run" else acked)
    monkeypatch.setattr(schedule, "time", SimpleNamespace(monotonic=lambda: 0, sleep=recover))
    stream = StringIO()
    schedule.deliver(**args, stdout=stream, deadline=.5)
    run_call = ("schedule_run", args)
    ack_call = ("schedule_ack", {"run_id": 41})
    assert ashare_cli.calls == [run_call, run_call if name == "schedule_run" else ack_call, ack_call]
    assert stream.getvalue() == "日报"


def test_advisor_preserves_backlog_after_remaining_call_times_out(monkeypatch, tmp_path, capfd, ashare_cli):
    args = dict(job="advisor_scan", slot="2026-11-20")
    body = "完整披露" * 70 + "末条风险"
    transport = schedule.tool
    def call(name, arguments, **kwargs):
        if not ashare_cli.calls and name == "schedule_run":
            ashare_cli.reply("schedule_ack", {"run_id": 1, "status": "acked"})
            ashare_cli.reply("schedule_run", delay=5)
            return dict(args, slot="2026-11-19", run_id=1, status="ready", text=body + "\n")
        assert 0 < kwargs["timeout"] <= .5
        return transport(name, arguments, **kwargs)
    monkeypatch.setenv("A_SHARE_ADVISOR_STATE", str(tmp_path / "advisor"))
    monkeypatch.setattr(schedule, "ADVISOR_SECONDS", .5)
    monkeypatch.setattr(schedule, "current_slot", lambda job, now: args["slot"])
    monkeypatch.setattr(schedule, "tool", call)
    code = schedule.main(["advisor_scan"])
    output = capfd.readouterr()
    assert code == 0
    report, error = output.out.splitlines()
    assert report == body and "时限" in error


def test_ack_failure_with_silent_result_triggers_hermes_alarm(client):
    reply(client, "daily_brief", "ready")
    client.reply("schedule_ack", code=1)
    run = invoke("daily_brief")
    assert run.returncode == 1 and run.stdout == "" and "确认失败" in run.stderr


@pytest.mark.parametrize("old_status", ["failed", "expired"])
@pytest.mark.parametrize("today_status", ["failed", "acked"])
def test_advisor_only_backlog_failure_notice_keeps_alarm(monkeypatch, tmp_path, capfd, old_status, today_status):
    args = dict(job="advisor_scan", slot="2026-11-20")
    rows = iter([
        dict(args, slot="2026-11-19", run_id=1, status=old_status, result={},
             error_code="scan_error", error="旧扫描失败", text="旧扫描失败\n" if old_status == "expired" else ""),
        dict(args, run_id=2, status=today_status, result={}, error_code="scan_error", error="今日采集失败"),
    ])
    monkeypatch.setenv("A_SHARE_ADVISOR_STATE", str(tmp_path / "advisor"))
    monkeypatch.setattr(schedule, "current_slot", lambda job, now: args["slot"])
    monkeypatch.setattr(schedule, "tool", lambda *args, **kwargs: next(rows))
    code = schedule.main(["advisor_scan"])
    output = capfd.readouterr()
    expected_error = "今日采集失败" if today_status == "failed" else "旧扫描失败"
    assert code == 1 and expected_error in output.err


@pytest.mark.parametrize('code', [20, 23])
def test_interactive_cli_codes_use_the_ordinary_failure_path(client, code):
    client.reply('schedule_run', code=code, stderr='private diagnostic')
    result = invoke('daily_brief')
    assert result.returncode == 1 and result.stdout == ''
    assert '调用失败' in result.stderr and 'private diagnostic' not in result.stderr
    assert len(client.calls) == 1


@pytest.mark.parametrize('remaining,succeeds_on_retry,expected_calls', [
    (270, True, ['schedule_run', 'schedule_run', 'schedule_ack']),
    (270, False, ['schedule_run', 'schedule_run']),
    (44, False, ['schedule_run']),
])
def test_capture_timeout_reruns_the_slot_once_while_a_call_fits(monkeypatch, remaining, succeeds_on_retry, expected_calls):
    # 2026-11-25 run #173: one slow capture left the day without a brief.
    calls = []
    def call(name, args, *, timeout):
        calls.append(name)
        if name == 'schedule_ack':
            return dict(run_id=41, status='acked')
        if calls.count('schedule_run') == 2 and succeeds_on_retry:
            return dict(run_id=41, job='daily_brief', slot='2026-11-20', status='ready', text='日报\n')
        return dict(run_id=41, job='daily_brief', slot='2026-11-20', status='failed',
                    error_code='timeout', error='行情与政策输入采集超时')
    monkeypatch.setattr(schedule, 'tool', call)
    monkeypatch.setattr(schedule, 'time', SimpleNamespace(sleep=lambda s: None, monotonic=lambda: 0))
    stream = StringIO()
    if succeeds_on_retry:
        schedule.deliver('daily_brief', '2026-11-20', stdout=stream, deadline=remaining)
        assert stream.getvalue() == '日报\n'
    else:
        with pytest.raises(schedule.ToolsError, match='timeout'):
            schedule.deliver('daily_brief', '2026-11-20', stdout=stream, deadline=remaining)
    assert calls == expected_calls


@pytest.mark.parametrize('mode,fmt', [('submit', '%Y-%m-%d'), ('status', '%Y-%m-%dT%H')])
def test_annual_cron_delivers_server_receipt(ashare_cli, tmp_path, monkeypatch, mode, fmt):
    home = tmp_path / 'home'
    monkeypatch.setenv('HOME', str(home))
    job = 'annual_' + mode
    text = '【年度初筛】正文\n'
    ashare_cli.reply('schedule_run', {'job': job, 'slot': '$slot', 'run_id': 3, 'status': 'ready', 'text': text})
    ashare_cli.reply('schedule_ack', {'run_id': 3, 'status': 'acked'})
    shanghai = ZoneInfo('Asia/Shanghai')
    before = datetime.now(shanghai)
    result = subprocess.run([str(SOURCE / f'a-share-annual-{mode}.sh')], text=True, capture_output=True, timeout=5)
    after = datetime.now(shanghai)
    assert (result.returncode, result.stdout, result.stderr) == (0, text, '')
    (name, request), ack = ashare_cli.calls
    assert name == 'schedule_run' and request['job'] == job
    assert request['slot'] in (before.strftime(fmt), after.strftime(fmt))
    assert ack == ('schedule_ack', {'run_id': 3})
    assert all(path.suffix == '.lock' for path in home.rglob('*') if path.is_file())


@pytest.mark.parametrize('request_', [dict(job='advisor_scan', slot='2026-11-20')])
def test_polls_same_request_and_delivers_only_terminal_receipt(monkeypatch, request_):
    now = 0
    request = request_
    row = dict(run_id=7, scan_id=8, **request)
    replies = iter([row | dict(status='running'), row | dict(status='ready', text='扫描完成\n'), row | dict(status='acked')])
    calls = []
    def call(name, args, *, timeout):
        calls.append((now, name, args))
        return next(replies)
    def sleep(seconds):
        nonlocal now
        now += seconds
    monkeypatch.setattr(schedule, 'time', SimpleNamespace(sleep=sleep, monotonic=lambda: now))
    monkeypatch.setattr(schedule, 'tool', call)
    output = StringIO()
    schedule.deliver(**request, stdout=output, deadline=60)
    assert calls == [(0, 'schedule_run', request), (20, 'schedule_run', request), (20, 'schedule_ack', {'run_id': 7})]
    assert output.getvalue() == '扫描完成\n'


@pytest.mark.parametrize('deadline,called', [(0, False), (19, True)])
def test_scan_wait_ends_inside_budget_without_ack(monkeypatch, deadline, called):
    request = dict(job='advisor_scan', slot='2026-11-20')
    calls = []
    def call(name, args, *, timeout):
        calls.append(name)
        return dict(run_id=7, status='running', scan_id=8, **request)
    monkeypatch.setattr(schedule, 'time', SimpleNamespace(monotonic=lambda: 0))
    monkeypatch.setattr(schedule, 'tool', call)
    with pytest.raises(schedule.ToolsError, match='时限已到'):
        schedule.deliver(**request, stdout=StringIO(), deadline=deadline)
    assert calls == (['schedule_run'] if called else [])


def test_failed_monitor_keeps_scan_without_ack(ashare_cli):
    partial = '【研究扫描补回】部分披露\n【持仓核对】请核对当前持仓\n'
    args = dict(job='advisor_scan', slot='2026-11-20')
    ashare_cli.reply('schedule_run', dict(run_id=7, status='failed', text=partial, error='监控采集失败',
                                         error_code='monitor_error', **args))
    stdout = StringIO()
    schedule.deliver(**args, stdout=stdout)
    assert stdout.getvalue() == partial + '【定时任务失败】monitor_error：监控采集失败\n'
    assert ashare_cli.calls == [('schedule_run', args)]


@pytest.fixture
def installer_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("A_SHARE_ADVISOR_STATE", str(tmp_path / "advisor"))
    for job in ("stop-alert", "daily-brief", "annual-submit", "annual-status", "capital-decide"):
        monkeypatch.setenv("ASHARE_" + job.upper().replace("-", "_") + "_STATE", str(tmp_path / job / "state.json"))
    repo = tmp_path / "repo"
    shutil.copytree(SOURCE, repo / "ops/hermes", ignore=shutil.ignore_patterns("__pycache__"))

    shutil.copyfile(ROOT / ".gitignore", repo / ".gitignore")

    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)

    git("init", "-q")
    git("add", "ops/hermes")
    # Commit only the isolated fixture copy, never the working repository.
    git("-c", "user.name=Hermes Test", "-c", "user.email=hermes-test@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-qm", "Fixture scripts")
    return repo, git


def run_install(repo, target, *args):
    return subprocess.run([sys.executable, str(repo / "ops/hermes/install.py"),
                           "--target", str(target), *args], capture_output=True, text=True)


def test_install_copies_dependencies_before_entries(tmp_path, monkeypatch):
    installer = _load_hermes("install")
    replace = installer.os.replace
    modules = {"ashare_schedule.py"}

    def install_file(temporary, dest):
        if dest.name not in modules:
            assert modules <= {item.name for item in dest.parent.iterdir()}
        replace(temporary, dest)

    monkeypatch.setattr(installer.os, "replace", install_file)
    installer.copy_scripts(tmp_path / "installed")


def test_install_lifecycle(installer_repo, tmp_path):
    repo, _ = installer_repo
    target = tmp_path / "target"
    result = run_install(repo, target)
    assert result.returncode == 1 and "缺失" in result.stdout
    assert not target.exists()
    target.mkdir()
    unrelated = target / "unrelated.sh"
    unrelated.write_text("unrelated host script\n")
    unrelated.chmod(0o640)
    before = unrelated.stat()
    installer = _load_hermes("install")
    result = run_install(repo, target, "--apply")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("一致 ") == len(installer.scripts())
    assert unrelated.read_text() == "unrelated host script\n"
    assert (unrelated.stat().st_mode, unrelated.stat().st_mtime_ns) == (before.st_mode, before.st_mtime_ns)
    for source in installer.scripts():
        assert installer.fingerprint(source) == installer.fingerprint(target / source.name)
    installed = target / "a-share-advisor-weekly.sh"
    installed.write_text(installed.read_text() + "# changed\n")
    result = run_install(repo, target, "--check")
    assert result.returncode == 1 and "不同 a-share-advisor-weekly.sh" in result.stdout
    assert run_install(repo, target, "--apply").returncode == 0
    installed.chmod(installed.stat().st_mode ^ 0o111)
    result = run_install(repo, target, "--check")
    assert result.returncode == 1 and "不同 a-share-advisor-weekly.sh" in result.stdout


@pytest.mark.parametrize("change", ["modified", "staged", "untracked"])
def test_apply_refuses_dirty_source(installer_repo, tmp_path, change):
    repo, git = installer_repo
    source = repo / "ops/hermes" / ("extra.sh" if change == "untracked" else "a-share-advisor-weekly.sh")
    source.write_text("# uncommitted fixture mutation\n")
    if change == "staged":
        git("add", "ops/hermes")
    target = tmp_path / "not-created"
    result = run_install(repo, target, "--apply")
    assert result.returncode == 1
    assert "未提交改动" in result.stdout
    assert not target.exists()


def test_apply_refuses_ignored_script(installer_repo, tmp_path):
    repo, git = installer_repo
    (repo / ".gitignore").write_text("ops/hermes/*.local.sh\n")
    git("add", ".gitignore")
    git("-c", "user.name=Hermes Test", "-c", "user.email=hermes-test@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-qm", "Add gitignore")
    (repo / "ops/hermes/secret.local.sh").write_text("#!/usr/bin/env bash\n")
    target = tmp_path / "not-created"
    result = run_install(repo, target, "--apply")
    assert result.returncode == 1
    assert "被忽略的脚本文件" in result.stdout
    assert not target.exists()


def test_install_waits_for_the_weekly_delivery_lock(installer_repo, tmp_path):
    import fcntl
    repo, _ = installer_repo
    path = tmp_path / 'advisor/weekly.lock'
    path.parent.mkdir()
    with path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        target = tmp_path / 'target'
        result = run_install(repo, target, '--apply')
    assert result.returncode == 1 and '任务正在运行' in result.stdout and not target.exists()
