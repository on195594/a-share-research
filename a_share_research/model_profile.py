"""The checked-in pi model configuration, optional DATA_DIR/models.json override, and frozen run identity."""

import argparse
import hashlib
import json
import os
import platform
import sqlite3
import tempfile
from collections.abc import Callable, Mapping
from contextlib import closing
from pathlib import Path
from typing import Annotated, Literal, NamedTuple, get_args

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, model_validator

from a_share_research import core, db
from a_share_research.contract import JUDGMENT_CONTRACT

PROFILE_PATH = Path(__file__).with_name("model_profile.json")
Role = Literal["author", "reviewer", "capital", "portfolio"]
ROLES: tuple[Role, ...] = get_args(Role)
GenerativePurpose = Literal[Role, "announcement_label"]
Stage = Literal["author", "review", "capital_decide", "portfolio", "announcement_label"]
ClassifierPurpose = Literal["support", "issues"]
Reasoning = Literal["off", "minimal", "low", "medium", "high", "xhigh", "max"]
Text = Annotated[str, Field(pattern=r"\S")]
_RAW_PROFILE = PROFILE_PATH.read_bytes()


class StaleOverrideError(ValueError):
    """Another owner saved a newer override since the settings form was opened."""


class InFlightTaskError(ValueError):
    """存在运行中或待恢复的研究、披露扫描或快槽任务，拒绝热切换模型配置。"""


class ProfileFields(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class Model(ProfileFields):
    provider: Text
    model: Text
    reasoning: Reasoning
    max_tokens: PositiveInt = Field(le=2**53 - 1)


class ClassifierModel(ProfileFields):
    provider: Text
    model: Text


class RolesOverride(ProfileFields):
    author: Model | None = None
    reviewer: Model | None = None
    capital: Model | None = None
    portfolio: Model | None = None
    announcement_label: Model | None = None
    classifiers: dict[ClassifierPurpose, ClassifierModel] | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def check_non_empty(self):
        if not any(value is not None for _, value in self):
            raise ValueError("models.json must specify at least one model role or classifier")
        return self


class Limits(ProfileFields):
    model_calls: PositiveInt
    run_seconds: PositiveInt
    model_call_seconds: PositiveInt
    capital_decision_attempts: PositiveInt
    portfolio_analysis_calls: PositiveInt
    portfolio_run_seconds: PositiveInt


class ModelProfile(ProfileFields):
    roles: dict[GenerativePurpose, Model]
    role_for: dict[Stage, GenerativePurpose]
    # Legacy complete profiles predate typed classifiers. Overrides never supply these defaults.
    classifiers: dict[ClassifierPurpose, ClassifierModel] = Field(
        default_factory=lambda: json.loads(_RAW_PROFILE)["classifiers"], validate_default=True)
    limits: Limits
    rationale: dict[str, Text]

    @model_validator(mode="after")
    def check_keys(self):
        base_roles = set(ROLES)
        has_label_override = self.role_for.get("announcement_label") == "announcement_label"
        required_roles = base_roles | ({"announcement_label"} if has_label_override else set())
        for name, actual, required in (
            ("roles", self.roles, required_roles),
            ("role_for", self.role_for, get_args(Stage)),
            ("classifiers", self.classifiers, get_args(ClassifierPurpose)),
            ("rationale", self.rationale, Limits.model_fields),
        ):
            if difference := set(required) ^ actual.keys():
                raise ValueError(f"{name}: missing or unexpected keys: {sorted(difference)}")
        if self.role_for["announcement_label"] not in ("author", "announcement_label"):
            raise ValueError("announcement_label must follow the author or use its own model")
        for stage, target in self.role_for.items():
            if stage != "announcement_label" and target not in base_roles:
                raise ValueError(f"role_for.{stage}: unexpected role {target!r}")
            if target not in self.roles:
                raise ValueError(f"role_for.{stage}: missing role {target!r}")
        return self

    @property
    def announcement_label_overridden(self) -> bool:
        return self.role_for["announcement_label"] == "announcement_label"

    def stage_model(self, stage: Stage) -> Model:
        return self.roles[self.role_for[stage]]


class ActiveProfile(NamedTuple):
    profile: ModelProfile
    sha256: str
    raw: bytes
    override_used: bool

    def instruction_audit(self, source: str, version: str, system_prompt: str) -> dict:
        """Host-owned fields for task receipts. Hash exactly what was sent, never the private material."""
        return {
            "profile_sha256": self.sha256,
            "code_commit": os.environ.get("GIT_COMMIT") or None,
            "instruction": {"source": source, "version": version,
                            "sha256": hashlib.sha256(system_prompt.encode("utf-8")).hexdigest()},
        }


def override_path() -> Path:
    return db.DATA / "models.json"


PROFILE = ModelProfile.model_validate_json(_RAW_PROFILE)


def read_override(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def override_revision(raw: bytes | None) -> str:
    """The settings form depends on both the shipped defaults and this exact override."""
    return hashlib.sha256(_RAW_PROFILE + b"\x00" + (raw if raw is not None else b"-")).hexdigest()


def resolve_override(raw: bytes | None) -> ActiveProfile:
    base = ActiveProfile(PROFILE.model_copy(deep=True), hashlib.sha256(_RAW_PROFILE).hexdigest(), _RAW_PROFILE, False)
    if raw is None:
        return base
    patch = RolesOverride.model_validate_json(raw)
    roles = dict(PROFILE.roles)
    for role in ROLES:
        if (model := getattr(patch, role)) is not None:
            roles[role] = model
    classifiers = PROFILE.classifiers | (patch.classifiers or {})
    role_for = dict(PROFILE.role_for)
    # A pin and inheritance differ even if the two models happen to match today.
    if patch.announcement_label is not None:
        roles["announcement_label"] = patch.announcement_label
        role_for["announcement_label"] = "announcement_label"
    if roles == PROFILE.roles and role_for == PROFILE.role_for and classifiers == PROFILE.classifiers:
        return base
    merged = PROFILE.model_copy(update={"roles": roles, "role_for": role_for, "classifiers": classifiers})
    canonical = json.dumps(merged.model_dump(), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return ActiveProfile(merged, hashlib.sha256(canonical).hexdigest(), canonical, True)


def load_active(*, override: Path | None = None) -> ActiveProfile:
    return resolve_override(read_override(override_path() if override is None else override))


def judgment_identity(frozen: dict | None = None, *, profile: ModelProfile | None = None,
                      profile_sha256: str | None = None) -> dict:
    """Project the frozen judgment identity when publishing a report."""
    if frozen is not None:
        return {key: frozen[key] for key in ("contract", "profile_sha256", "author", "reviewer")}
    if profile is None or profile_sha256 is None:
        active = load_active()
        profile, profile_sha256 = active.profile, active.sha256
    return {"contract": JUDGMENT_CONTRACT, "profile_sha256": profile_sha256,
            "author": profile.stage_model("author").model_dump(),
            "reviewer": profile.stage_model("review").model_dump()}


def run_identity(effective_model_call_limit: int, *, profile: ModelProfile | None = None,
                 profile_sha256: str | None = None, pi_version: str | None = None) -> dict:
    if profile is None or profile_sha256 is None:
        active = load_active()
        profile, profile_sha256 = active.profile, active.sha256
    return {"a_stock_lib_version": core.__version__,
            "python_version": platform.python_version(), "code_commit": os.environ.get("GIT_COMMIT") or None,
            "pi_version": pi_version,
            **judgment_identity(profile=profile, profile_sha256=profile_sha256),
            "classifiers": {purpose: model.model_dump() for purpose, model in profile.classifiers.items()},
            "effective_model_call_limit": effective_model_call_limit,
            "run_seconds": profile.limits.run_seconds, "model_call_seconds": profile.limits.model_call_seconds}


def _write_private_temp(directory: Path, prefix: str, suffix: str, payload: bytes) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=directory, prefix=prefix, suffix=suffix)
    path = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if os.geteuid() == 0 and path.stat().st_uid != 1000:
            os.chown(path, 1000, 1000)
        return path
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _fsync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish_override_locked(conn: sqlite3.Connection, raw_bytes: bytes | None, *,
                            target: Path | None = None, expected_revision: str | None = None) -> ActiveProfile:
    """Atomically publish or remove models.json under BEGIN IMMEDIATE with 0600 backup."""
    destination = override_path() if target is None else target
    active = resolve_override(raw_bytes)
    publish_bytes = raw_bytes if active.override_used else None
    staged = _write_private_temp(destination.parent, ".models-", ".json", publish_bytes) if publish_bytes else None
    try:
        # Serialize the final check and replace with workers claiming queued runs, scans, or fast tasks.
        with db.transaction(conn):
            if conn.execute(
                "SELECT 1 FROM runs WHERE status='running' OR (status='queued' AND step='resumed') LIMIT 1"
            ).fetchone():
                raise InFlightTaskError("存在 running 或待恢复的研究任务；未替换配置")
            if conn.execute("SELECT 1 FROM scans WHERE status='running' LIMIT 1").fetchone():
                raise InFlightTaskError("存在 running 披露扫描任务；未替换配置")
            if row := conn.execute("SELECT kind FROM fast_task_activity WHERE status='running' LIMIT 1").fetchone():
                kind = {"capital": "资金决定", "portfolio": "持仓分析"}.get(row[0], row[0])
                raise InFlightTaskError(f"存在 running {kind} 任务；未替换配置")
            existing = read_override(destination)
            if expected_revision is not None and override_revision(existing) != expected_revision:
                raise StaleOverrideError("模型设置已变更，请核对最新配置再保存。")
            if existing == publish_bytes:
                return active
            if existing is not None:
                _write_private_temp(destination.parent, "models-backup-", ".json", existing)
            if publish_bytes is not None and staged is not None:
                os.replace(staged, destination)
                staged = None
            else:
                destination.unlink(missing_ok=True)
            _fsync_directory(destination.parent)
        return active
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def apply_override(candidate: Path, *, verify_runner: Callable[[ActiveProfile], dict]) -> ActiveProfile:
    """Check and publish the same immutable bytes, even if the candidate is replaced."""
    target = override_path()
    raw = candidate.read_bytes()
    active = resolve_override(raw)
    check = verify_runner(active)
    if not check["ok"]:
        raise ValueError(f"模型预检失败：{check['error']}")
    with closing(db.open()) as conn:
        return publish_override_locked(conn, raw if active.override_used else None, target=target)


def encode_override(
    *,
    roles: Mapping[Role, Model],
    announcement_label: Model | None,
    classifiers: Mapping[ClassifierPurpose, ClassifierModel],
) -> bytes | None:
    changes: dict[str, object] = {
        role: model.model_dump() for role, model in roles.items() if model != PROFILE.roles[role]
    }
    if announcement_label is not None:
        changes["announcement_label"] = announcement_label.model_dump()
    classifier_changes = {
        purpose: model.model_dump()
        for purpose, model in classifiers.items()
        if model != PROFILE.classifiers[purpose]
    }
    if classifier_changes:
        changes["classifiers"] = classifier_changes
    if not changes:
        return None
    return (json.dumps(changes, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def profile_summary(active: ActiveProfile, target: Path) -> dict:
    profile = active.profile
    return {
        "source": str(target) if active.override_used else str(PROFILE_PATH),
        "override_active": active.override_used,
        "profile_sha256": active.sha256,
        **{role: profile.roles[role].model_dump() for role in ROLES},
        "announcement_label": profile.stage_model("announcement_label").model_dump(),
        "announcement_label_overridden": profile.announcement_label_overridden,
        "classifiers": {purpose: model.model_dump() for purpose, model in profile.classifiers.items()},
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Inspect the model configuration.")
    parser.add_argument("--file", type=Path, help="models.json override file to inspect")
    args = parser.parse_args(argv)
    if args.file is not None and not args.file.exists():
        parser.exit(1, f"候选模型配置文件不存在：{args.file}\n")
    try:
        active = load_active(override=args.file)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"模型配置无效：{exc}\n")
    print(json.dumps(profile_summary(active, args.file or override_path()), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
