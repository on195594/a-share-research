"""The checked-in pi model configuration, optional DATA_DIR/models.json override, and frozen run identity."""

import argparse
import hashlib
import json
import os
import platform
import tempfile
from contextlib import closing
from functools import cache
from pathlib import Path
from typing import Annotated, Literal, NamedTuple, get_args

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, model_validator

from a_share_research import core, db
from a_share_research.contract import JUDGMENT_CONTRACT

PROFILE_PATH = Path(__file__).with_name("model_profile.json")
Role = Literal["author", "reviewer"]
Stage = Literal["explore", "compose", "repair", "review", "capital_decide"]
Reasoning = Literal["off", "minimal", "low", "medium", "high", "xhigh", "max"]
Text = Annotated[str, Field(min_length=1)]


class ProfileFields(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class Model(ProfileFields):
    provider: Text
    model: Text
    reasoning: Reasoning
    max_tokens: PositiveInt


class RolesOverride(ProfileFields):
    author: Model | None = None
    reviewer: Model | None = None

    @model_validator(mode="after")
    def check_non_empty(self):
        if self.author is None and self.reviewer is None:
            raise ValueError("models.json must specify at least one of author or reviewer")
        return self


class Limits(ProfileFields):
    model_calls: PositiveInt
    run_seconds: PositiveInt
    model_call_seconds: PositiveInt
    acquisition_seconds: PositiveInt
    acquisition_rounds: PositiveInt
    fetch_calls: PositiveInt
    explore_tool_calls: PositiveInt
    repair_extra_tool_calls: PositiveInt
    draft_call_reserve: PositiveInt
    no_progress_rounds: PositiveInt
    review_rounds: PositiveInt
    review_format_corrections: int = Field(ge=0)
    full_rewrites_per_invalid_patch: int = Field(ge=0)
    capital_decision_attempts: PositiveInt
    capital_research_requests: PositiveInt


class ModelProfile(ProfileFields):
    roles: dict[Role, Model]
    role_for: dict[Stage, Role]
    limits: Limits
    rationale: dict[str, Text]

    @model_validator(mode="after")
    def check_keys(self):
        for name, actual, required in (
            ("roles", self.roles, get_args(Role)), ("role_for", self.role_for, get_args(Stage)),
            ("rationale", self.rationale, Limits.model_fields),
        ):
            if difference := set(required) ^ actual.keys():
                raise ValueError(f"{name}: missing or unexpected keys: {sorted(difference)}")
        return self


class ActiveProfile(NamedTuple):
    profile: ModelProfile
    sha256: str
    raw: bytes
    override_used: bool


def override_path() -> Path:
    return db.DATA / "models.json"


def load_profile(path: Path = PROFILE_PATH) -> tuple[ModelProfile, str]:
    raw = path.read_bytes()
    return ModelProfile.model_validate_json(raw), hashlib.sha256(raw).hexdigest()


def load_active(path: Path = PROFILE_PATH, *, override: Path | None = None) -> ActiveProfile:
    raw = path.read_bytes()
    base = ModelProfile.model_validate_json(raw)
    base_sha = hashlib.sha256(raw).hexdigest()
    target = override_path() if override is None else override
    try:
        override_raw = target.read_bytes()
    except FileNotFoundError:
        return ActiveProfile(base, base_sha, raw, False)
    patch = RolesOverride.model_validate_json(override_raw)
    roles = dict(base.roles)
    if patch.author is not None:
        roles["author"] = patch.author
    if patch.reviewer is not None:
        roles["reviewer"] = patch.reviewer
    if roles == base.roles:
        return ActiveProfile(base, base_sha, raw, False)
    merged = base.model_copy(update={"roles": roles})
    canonical = json.dumps(merged.model_dump(), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return ActiveProfile(merged, hashlib.sha256(canonical).hexdigest(), canonical, True)


PROFILE, PROFILE_SHA256 = load_profile()


def model_for(stage: Stage, profile: ModelProfile | None = None) -> Model:
    active = load_active().profile if profile is None else profile
    return active.roles[active.role_for[stage]]


def judgment_identity(frozen: dict | None = None, *, profile: ModelProfile | None = None,
                      profile_sha256: str | None = None) -> dict:
    """Project the frozen judgment identity when publishing a report."""
    if frozen is not None:
        return {key: frozen[key] for key in ("contract", "profile_sha256", "author", "reviewer")}
    if profile is None or profile_sha256 is None:
        active = load_active()
        profile, profile_sha256 = active.profile, active.sha256
    return {"contract": JUDGMENT_CONTRACT, "profile_sha256": profile_sha256,
            "author": model_for("explore", profile).model_dump(), "reviewer": model_for("review", profile).model_dump()}


@cache
def _application_sha256() -> str:
    package = PROFILE_PATH.parent
    runner = package.parent / "agent-runner"
    files = {PROFILE_PATH.name: PROFILE_SHA256}
    for directory, extensions in ((package, {".py", ".mjs", ".html", ".css", ".j2"}),
                                  (runner, {".ts", ".js", ".mjs", ".json"})):
        for path in directory.rglob("*"):
            if path.suffix in extensions and path.is_file():
                files[str(path.relative_to(package.parent))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def application_identity(*, profile: ModelProfile | None = None, profile_sha256: str | None = None) -> dict:
    return {"application_sha256": _application_sha256(), "a_stock_lib_version": core.__version__,
            "python_version": platform.python_version(), "code_commit": os.environ.get("GIT_COMMIT") or None,
            **judgment_identity(profile=profile, profile_sha256=profile_sha256)}


def run_identity(effective_model_call_limit: int, *, profile: ModelProfile | None = None,
                 profile_sha256: str | None = None) -> dict:
    return application_identity(profile=profile, profile_sha256=profile_sha256) | {
        "effective_model_call_limit": effective_model_call_limit}


def apply_override(candidate: Path) -> ActiveProfile:
    """Run in the worker environment; check and publish exactly the bytes that were staged."""
    from a_share_research.runner_process import check_profile

    target = override_path()
    raw = candidate.read_bytes()
    staged: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".models-", delete=False) as tmp:
            staged = Path(tmp.name)
            tmp.write(raw)
            tmp.flush()
            os.fsync(tmp.fileno())
        active = load_active(override=staged)
        check = check_profile(active)
        if not check["ok"]:
            raise ValueError(f"模型预检失败：{check['error']}")
        # Serialize the final check and replace with workers claiming queued runs or capital decisions.
        with closing(db.open()) as conn, db.transaction(conn):
            if conn.execute("SELECT 1 FROM runs WHERE status='running' LIMIT 1").fetchone():
                raise ValueError("存在 running 研究任务；未替换配置")
            if conn.execute("SELECT 1 FROM capital_decision_tasks WHERE status='running' LIMIT 1").fetchone():
                raise ValueError("存在 running 资金决定任务；未替换配置")
            if target.exists():
                old = target.read_bytes()
                backup_path: Path | None = None
                try:
                    with tempfile.NamedTemporaryFile(dir=target.parent, prefix="models-backup-", suffix=".json",
                                                     delete=False) as backup:
                        backup_path = Path(backup.name)
                        backup.write(old)
                        backup.flush()
                        os.fsync(backup.fileno())
                    if os.geteuid() == 0 and backup_path.stat().st_uid != 1000:
                        os.chown(backup_path, 1000, 1000)
                except BaseException:
                    if backup_path is not None:
                        backup_path.unlink(missing_ok=True)
                    raise
            if active.override_used:
                if os.geteuid() == 0 and staged.stat().st_uid != 1000:
                    os.chown(staged, 1000, 1000)
                os.replace(staged, target)
            else:
                target.unlink(missing_ok=True)
        return active
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Inspect the model configuration.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--file", type=Path, help="models.json override file to inspect")
    group.add_argument("--apply", type=Path, help="preflight and atomically install an override in the worker environment")
    args = parser.parse_args(argv)
    if args.file is not None and not args.file.exists():
        parser.exit(1, f"候选模型配置文件不存在：{args.file}\n")
    try:
        active = apply_override(args.apply) if args.apply is not None else load_active(override=args.file)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"模型配置无效：{exc}\n")
    target = args.file if args.file is not None else override_path()
    summary = {
        "source": str(target) if active.override_used else str(PROFILE_PATH),
        "override_active": active.override_used,
        "profile_sha256": active.sha256,
        "author": active.profile.roles["author"].model_dump(),
        "reviewer": active.profile.roles["reviewer"].model_dump(),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
