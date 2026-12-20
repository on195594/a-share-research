"""Worker-owned lifetime, pipes and failure mapping for the pi agent process."""
import argparse
import json
import logging
import os
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

import anyio

from a_share_research import db, model_profile, workspace
from a_share_research.model_profile import ActiveProfile, ModelProfile, PROFILE_PATH
from a_share_research.runner_mcp import serve_stdio

MAIN = Path(__file__).resolve().parents[1] / "agent-runner" / "main.ts"
SHUTDOWN_WAIT_SECONDS = 15
log = logging.getLogger(__name__)

_shutdown_requested = False
_active_proc: subprocess.Popen | None = None


class PiRuntime(NamedTuple):
    path: str
    version: str

    def verify(self, identity: dict) -> None:
        """Check after recording usage, before acknowledging the request."""
        if identity.get("pi_version") != self.version:
            raise _runtime_error("实际调用的 Pi 版本缺失或与选定运行时不一致")


class WorkerShutdown(BaseException):
    """合作式 SIGTERM 停机排空完成信号。"""


class RunnerError(RuntimeError):
    def __init__(self, category: str, message: str, *, kind: str | None = None):
        super().__init__(message)
        self.category, self.kind = category, kind


def clear_shutdown() -> None:
    global _shutdown_requested
    _shutdown_requested = False


def shutdown_requested() -> bool:
    return _shutdown_requested


def request_shutdown() -> None:
    global _shutdown_requested
    _shutdown_requested = True
    if _active_proc is not None:
        _terminate(_active_proc)


def _terminate(proc) -> None:
    if proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass  # The child may already have exited.


def _command(*args: str, profile_path: Path = PROFILE_PATH) -> list[str]:
    return ["node", str(MAIN), *args, "--profile", str(profile_path)]


def _agent_dir() -> Path:
    configured = os.environ.get("PI_AGENT_DIR")
    if configured is None:
        return (Path.home() / ".pi" / "agent").resolve()
    if not configured.strip():
        raise ValueError("PI_AGENT_DIR 不能为空")
    return Path(configured).resolve()


def _runtime_error(detail: str) -> RunnerError:
    return RunnerError("model_error", f"模型配置或运行时错误：{detail}", kind="pi_runtime")


def resolve_pi_runtime() -> PiRuntime:
    """Pin the main package and its declared version. Only Node checks what actually loads."""
    configured = os.environ.get("PI_RUNTIME")
    try:
        if configured:
            if not configured.strip():
                raise _runtime_error("PI_RUNTIME 不能为空白字符")
            root = Path(configured).resolve()
            expected = root.name if root.parent.name == "releases" else None
        else:
            install = _agent_dir() / "install"
            expected = (install / "current-version").read_text(encoding="utf-8").strip()
            if not expected or expected in (".", "..") or "/" in expected or "\\" in expected:
                raise _runtime_error("Pi current-version 缺失或格式无效")
            root = (install / "releases" / expected).resolve()
            if root.parent != (install / "releases").resolve():
                raise _runtime_error("Pi current-version 路径越界")
        if not root.is_dir():
            raise _runtime_error("Pi 运行时目录不存在")
        package = root / "node_modules" / "@earendil-works" / "pi-coding-agent"
        if not package.is_dir():
            package = root  # Explicit PI_RUNTIME can also name the package itself.
        package = package.resolve(strict=True)
        meta = json.loads((package / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _runtime_error("无法读取 Pi current-version 或运行时 package.json，请核对 PI_AGENT_DIR 和 PI_RUNTIME") from exc
    if not isinstance(meta, dict) or meta.get("name") != "@earendil-works/pi-coding-agent":
        raise _runtime_error("Pi 主包标识不符")
    version = meta.get("version")
    if (not isinstance(version, str) or not version or version in (".", "..", "0.0.0")
            or not version.isprintable() or any(c.isspace() or c in "/\\" for c in version)):
        raise _runtime_error("Pi 主包版本缺失或无效")
    if expected is not None and version != expected:
        raise _runtime_error("Pi 发布目录与主包版本不一致")
    return PiRuntime(path=str(package), version=version)


def _env(profile: ModelProfile, runtime: PiRuntime, *, providers: Iterable[str] | None = None) -> dict[str, str]:
    # The worker also has market and service credentials. Pass only pi's environment for the active purpose(s).
    names = {"PATH", "HOME", "PI_AGENT_DIR", "PI_EXTENSION",
             "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"}
    selected = ({m.provider for m in (*profile.roles.values(), *profile.classifiers.values())}
                if providers is None else set(providers))
    for provider in selected:
        names.add(provider.upper().replace("-", "_") + "_API_KEY")
    return {key: os.environ[key] for key in names if key in os.environ} | {
        "PI_OFFLINE": "1", "PI_RUNTIME": runtime.path, "PI_EXPECTED_VERSION": runtime.version,
    }


@contextmanager
def _profile_file(profile_bytes: bytes):
    if profile_bytes == PROFILE_PATH.read_bytes():
        yield PROFILE_PATH
        return
    with tempfile.NamedTemporaryFile(prefix="a-share-profile-", suffix=".json") as tmp:
        tmp.write(profile_bytes)
        tmp.flush()
        yield Path(tmp.name)


@contextmanager
def time_left(deadline: float, *, terminate: Callable[[], None] | None = None):
    """Interrupt synchronous provider I/O as well as pipe waits in the single-threaded Linux worker."""
    # Provider adapters catch Exception to report correctable fetch failures. A run deadline
    # must unwind those frames, including any MCP task group, before classifying the run.
    class Expired(BaseException):
        pass

    expired = False

    def expire(*_):
        nonlocal expired
        expired = True
        if terminate is not None:
            terminate()
        raise Expired()

    previous = signal.signal(signal.SIGALRM, expire)
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            expire()
        signal.setitimer(signal.ITIMER_REAL, remaining)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        if expired:
            raise RunnerError("run_limit", "研究超过整体时限，已保存取得的材料") from None


def _stderr_detail(stderr: str) -> str:
    lines = [line.strip() for line in stderr.splitlines()
             if line.strip() and not line.lstrip().startswith(("(node:", "(Use `node "))]
    return lines[-1][:240] if lines else ""


def check_profile(active: ActiveProfile) -> dict:
    """Resolve the merged profile offline, with private disposable pi state (never run a model here)."""
    source = _agent_dir()
    if not source.is_dir():
        raise ValueError(f"PI_AGENT_DIR 目录不存在：{source}")
    try:
        runtime = resolve_pi_runtime()
    except RunnerError as exc:
        return dict(ok=False, error=str(exc))
    with tempfile.TemporaryDirectory() as directory:
        agent = Path(directory)
        for name in ("auth.json", "models-store.json"):
            if (source / name).is_file():
                shutil.copyfile(source / name, agent / name)
                (agent / name).chmod(0o600)
        profile = agent / "profile.json"
        profile.write_bytes(active.raw)
        try:
            result = subprocess.run(_command("check", profile_path=profile),
                                    env=_env(active.profile, runtime) | {"PI_AGENT_DIR": directory},
                                    capture_output=True, text=True, timeout=90)
        except subprocess.TimeoutExpired:
            return dict(ok=False, error="agent-runner 模型预检超时")
    if result.returncode:
        return dict(ok=False, exit_code=result.returncode, error=_stderr_detail(result.stderr))
    try:
        value = json.loads(result.stdout)
    except ValueError:
        return dict(ok=False, error="agent-runner 模型预检输出不是有效 JSON")
    if not isinstance(value, dict) or not isinstance(value.get("profile_sha256"), str):
        return dict(ok=False, error="agent-runner 模型预检输出缺少有效 profile_sha256")
    if value["profile_sha256"] != active.sha256:
        return dict(ok=False, error="runner 读到的配置档与生效配置档哈希不一致")
    if not isinstance(value.get("pi_version"), str) or value["pi_version"] != runtime.version:
        return dict(ok=False, error="runner 实际加载的 Pi 版本与选定运行时不一致")
    return value | dict(ok=True, override_active=active.override_used)


def _check_exit(code: int, model_error: str | None = None, stderr: str = "") -> None:
    if code == 0:
        return
    if code == 2:
        kind = model_error or "model_config"
        if detail := _stderr_detail(stderr):
            raise RunnerError("model_error", f"模型配置或运行时错误：{detail}", kind=kind)
        raise RunnerError("model_error", "模型配置或运行时错误；请核对模型配置与凭据。", kind=kind)
    if code == 3:
        kind = model_error or "pi_runtime"
        raise RunnerError("model_error", f"研究阶段未能完成（{kind}）；请核对模型配置与调用记录。", kind=kind)
    if code == 4:
        raise RunnerError("run_limit", "模型调用次数或研究时限已达上限")
    raise RunnerError("pipeline_error", f"runner 通信中断（退出码 {code}）；请核对阶段记录。")


def _task_providers(mode: str, session, profile: ModelProfile) -> tuple[str, ...]:
    if mode == "run":
        return (profile.stage_model("author").provider, profile.stage_model("review").provider,
                *(model.provider for model in profile.classifiers.values()))
    if mode == "fast":
        return (profile.roles[session.role].provider,)
    if mode == "label":
        return (profile.stage_model("announcement_label").provider,)
    raise ValueError(f"未知 runner 用途：{mode}")


def _serve_process(args: list[str], session, deadline: float, *, profile: ModelProfile, profile_bytes: bytes) -> None:
    """Serve `session` over the runner's stdio MCP until it exits; the session's own failure outranks the exit code."""
    global _active_proc
    deadline_expired = False
    providers = _task_providers(args[0], session, profile)
    with _profile_file(profile_bytes) as profile_path, tempfile.TemporaryFile(mode="w+b") as stderr_file:
        cmd = _command(*args, profile_path=profile_path)
        env = _env(profile, session.pi_runtime, providers=providers)
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=stderr_file, env=env) as proc:
            _active_proc = proc
            if _shutdown_requested:
                _terminate(proc)

            def _kill_on_deadline() -> None:
                nonlocal deadline_expired
                deadline_expired = True
                if proc.poll() is None:
                    proc.kill()

            def _terminate_child() -> None:
                if proc.poll() is not None:
                    return
                if _shutdown_requested and not deadline_expired:
                    _terminate(proc)
                    try:
                        proc.wait(timeout=SHUTDOWN_WAIT_SECONDS)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                else:
                    proc.kill()

            async def serve():
                assert proc.stdout is not None and proc.stdin is not None  # Both were opened with PIPE.
                await serve_stdio(session, proc.stdout, proc.stdin, terminate=_terminate_child)

            def read_stderr() -> str:
                stderr_file.seek(0)
                return stderr_file.read().decode("utf-8", errors="replace")

            try:
                with time_left(deadline, terminate=_kill_on_deadline):
                    try:
                        anyio.run(serve)
                    except Exception:
                        if _shutdown_requested and not deadline_expired:
                            _terminate_child()
                        else:
                            if session.failure:
                                raise
                            # The runner left first, e.g. broken pipe; let it flush stderr, then its exit code names the failure.
                            try:
                                proc.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                            _check_exit(proc.wait(), session.last_error_kind, read_stderr())
                            raise
                    if _shutdown_requested and not deadline_expired:
                        _terminate_child()
                    else:
                        _check_exit(proc.wait(), session.last_error_kind, read_stderr())
            finally:
                _active_proc = None
                # Popen.__exit__ closes both pipes and waits, including after protocol failure.
                if proc.poll() is None:
                    _terminate_child()
                if stderr := read_stderr().strip():
                    code = proc.wait()
                    log.log(logging.INFO if code == 0 else logging.WARNING, "agent-runner stderr (exit %s): %s", code, stderr)
    if _shutdown_requested and not deadline_expired:
        raise WorkerShutdown("worker 收到 SIGTERM，子进程已排空退出")


SESSION_RETENTION_SECONDS = 30 * 86400


def _sessions_dir() -> Path:
    """Prune transcripts and expired workspaces at the same research start."""
    sessions = (db.DATA / "sessions").resolve()
    sessions.mkdir(mode=0o700, parents=True, exist_ok=True)
    sessions.chmod(0o700)
    cutoff = time.time() - SESSION_RETENTION_SECONDS
    for transcript in sessions.glob("run-*.jsonl"):
        if transcript.stat().st_mtime < cutoff:
            transcript.unlink(missing_ok=True)
    for path in (db.DATA / "workspaces").glob("run-*"):
        suffix = path.name.removeprefix("run-")
        if not suffix.isdecimal() or path.is_symlink() or not path.is_dir():
            continue
        saved = workspace.Workspace(int(suffix))
        if saved.root == path and path.stat().st_mtime < cutoff:
            saved.remove()
    return sessions


def run_research(session) -> None:
    active = session.active_profile
    _serve_process(["run", "--run-id", str(session.run_id), "--session-dir", str(_sessions_dir())],
                   session, session.deadline, profile=active.profile, profile_bytes=active.raw)


def run_fast(session) -> None:
    active = session.active_profile
    _serve_process(["fast", "--task-id", str(session.task_id)], session, session.deadline,
                   profile=active.profile, profile_bytes=active.raw)


def run_labels(session) -> None:
    active = session.active_profile
    _serve_process(["label", "--scan-id", str(session.scan_id)], session, session.deadline,
                   profile=active.profile, profile_bytes=active.raw)


def apply_override(candidate: Path) -> ActiveProfile:
    return model_profile.apply_override(candidate, verify_runner=check_profile)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Install a model configuration in the worker environment.")
    parser.add_argument("--apply", type=Path, required=True, help="preflight and atomically install an override")
    args = parser.parse_args(argv)
    try:
        active = apply_override(args.apply)
    except model_profile.InFlightTaskError as exc:
        parser.exit(1, f"暂不能切换模型：{exc}\n")
    except (OSError, ValueError) as exc:
        parser.exit(1, f"模型配置无效：{exc}\n")
    print(json.dumps(model_profile.profile_summary(active, model_profile.override_path()), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
