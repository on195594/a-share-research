"""Worker-owned lifetime, pipes and failure mapping for the pi agent process."""
import json
import os
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

import anyio

from a_share_research.model_profile import ModelProfile, PROFILE_PATH, load_active
from a_share_research.research_mcp import ResearchSession, serve_stdio

MAIN = Path(__file__).resolve().parents[1] / "agent-runner" / "main.ts"


class RunnerError(RuntimeError):
    def __init__(self, category: str, message: str, *, kind: str | None = None):
        super().__init__(message)
        self.category, self.kind = category, kind


def _command(*args: str, profile_path: Path = PROFILE_PATH) -> list[str]:
    return ["node", str(MAIN), *args, "--profile", str(profile_path)]


def _env(profile: ModelProfile) -> dict[str, str]:
    # The worker also has market and service credentials. Pass only pi's environment.
    names = {"PATH", "HOME", "PI_AGENT_DIR", "PI_RUNTIME", "PI_EXTENSION",
             "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"}
    for role in profile.roles.values():
        names.add(role.provider.upper().replace("-", "_") + "_API_KEY")
    return {key: os.environ[key] for key in names if key in os.environ} | {"PI_OFFLINE": "1"}


@contextmanager
def _profile_file(profile_bytes: bytes | None):
    if profile_bytes is None or profile_bytes == PROFILE_PATH.read_bytes():
        yield PROFILE_PATH
        return
    with tempfile.NamedTemporaryFile(prefix="a-share-profile-", suffix=".json", delete=False) as tmp:
        tmp.write(profile_bytes)
        path = Path(tmp.name)
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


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


def _check_exit(code: int, model_error: str | None = None):
    if code == 0:
        return
    if code in (2, 3):
        kind = model_error or "pi_runtime"
        raise RunnerError("model_error", f"研究阶段未能完成（{kind}）；请核对模型配置与调用记录。", kind=kind)
    if code == 4:
        raise RunnerError("run_limit", "模型调用次数或研究时限已达上限")
    raise RunnerError("pipeline_error", f"runner 通信中断（退出码 {code}）；请核对阶段记录。")


def _serve_process(args: list[str], session, deadline: float, *, profile: ModelProfile, profile_bytes: bytes) -> None:
    """Serve `session` over the runner's stdio MCP until it exits; the session's own failure outranks the exit code."""
    with _profile_file(profile_bytes) as profile_path:
        with subprocess.Popen(_command(*args, profile_path=profile_path), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              env=_env(profile)) as proc:
            async def serve():
                await serve_stdio(session, proc.stdout, proc.stdin, terminate=proc.kill)

            try:
                with time_left(deadline, terminate=proc.kill):
                    try:
                        anyio.run(serve)
                    except Exception:
                        if session.failure:
                            raise
                        # The runner left first, e.g. broken pipe; its exit code names the failure.
                        if proc.poll() is None:
                            proc.kill()
                        _check_exit(proc.wait(), session.last_error_kind)
                        raise
                    _check_exit(proc.wait(), session.last_error_kind)
            finally:
                # Popen.__exit__ closes both pipes and waits, including after protocol failure.
                if proc.poll() is None:
                    proc.kill()


def _session_profile(session) -> tuple[ModelProfile, bytes]:
    profile = getattr(session, "profile", None)
    profile_bytes = getattr(session, "profile_bytes", None)
    if profile is not None and profile_bytes is not None:
        return profile, profile_bytes
    active, _, active_bytes = load_active()
    return active, active_bytes


def run_research(session: ResearchSession, *, replay_of: int | None = None) -> None:
    args = ["run", "--run-id", str(session.run_id)]
    if replay_of is not None:
        args.extend(["--replay", str(replay_of)])
    profile, profile_bytes = _session_profile(session)
    _serve_process(args, session, session.deadline, profile=profile, profile_bytes=profile_bytes)


def run_capital(session) -> None:
    profile, profile_bytes = _session_profile(session)
    _serve_process(["capital", "--task-id", str(session.task_id)], session, session.deadline,
                   profile=profile, profile_bytes=profile_bytes)


def preflight() -> dict:
    """Check both configured roles offline before opening the research queue."""
    try:
        profile, profile_sha256, profile_bytes = load_active()
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Pi 启动预检失败：模型配置无效（{exc}）") from exc
    try:
        with _profile_file(profile_bytes) as profile_path:
            proc = subprocess.run(_command("--check", profile_path=profile_path), env=_env(profile),
                                  stdout=subprocess.PIPE, timeout=60)
        result = json.loads(proc.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise RuntimeError("Pi 启动预检未完成，请检查 Node、pi 安装与模型配置档。") from exc
    if not isinstance(result, dict) or proc.returncode or result.get("ready") is not True:
        reason = result.get("error") if isinstance(result, dict) else None
        raise RuntimeError(f"Pi 启动预检失败：{reason or '运行时未就绪'}")
    return result | {"profile_sha256": profile_sha256}
