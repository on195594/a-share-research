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
