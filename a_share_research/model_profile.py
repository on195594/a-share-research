"""The checked-in pi model configuration, optional DATA_DIR/models.json override, and frozen run identity."""

import argparse
import hashlib
import json
import os
import platform
import sys
from functools import cache
from pathlib import Path
from typing import Annotated, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, model_validator

from a_share_research import core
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


def override_path() -> Path:
    return Path(os.environ.get("DATA_DIR", "data")) / "models.json"


def override_bytes(path: Path | None = None) -> bytes | None:
    target = override_path() if path is None else path
    try:
        return target.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"error:{exc}".encode("utf-8")


def load_profile(path: Path = PROFILE_PATH) -> tuple[ModelProfile, str]:
    raw = path.read_bytes()
    return ModelProfile.model_validate_json(raw), hashlib.sha256(raw).hexdigest()


def load_active(path: Path = PROFILE_PATH, *, override: Path | None = None) -> tuple[ModelProfile, str, bytes]:
    raw = path.read_bytes()
    base = ModelProfile.model_validate_json(raw)
    base_sha = hashlib.sha256(raw).hexdigest()
    target = override_path() if override is None else override
    if not target.exists():
        return base, base_sha, raw
    patch = RolesOverride.model_validate_json(target.read_bytes())
    roles = dict(base.roles)
    if patch.author is not None:
        roles["author"] = patch.author
    if patch.reviewer is not None:
        roles["reviewer"] = patch.reviewer
    if roles == base.roles:
        return base, base_sha, raw
    merged = base.model_copy(update={"roles": roles})
    canonical = json.dumps(merged.model_dump(), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return merged, hashlib.sha256(canonical).hexdigest(), canonical


PROFILE, PROFILE_SHA256 = load_profile()


def model_for(stage: Stage, profile: ModelProfile | None = None) -> Model:
    active = load_active()[0] if profile is None else profile
    return active.roles[active.role_for[stage]]


def judgment_identity(frozen: dict | None = None, *, profile: ModelProfile | None = None,
                      profile_sha256: str | None = None) -> dict:
    """Project the frozen judgment identity when publishing a report."""
    if frozen is not None:
        return {key: frozen[key] for key in ("contract", "profile_sha256", "author", "reviewer")}
    if profile is None or profile_sha256 is None:
        profile, profile_sha256, _ = load_active()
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


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Inspect active model configuration or run offline pi preflight.")
    parser.add_argument("--check", action="store_true", help="run offline pi preflight with the active configuration")
    args = parser.parse_args(argv)
    if args.check:
        from a_share_research import runner_process
        try:
            result = runner_process.preflight()
        except RuntimeError as exc:
            print(json.dumps({"ready": False, "error": str(exc)}, ensure_ascii=False))
            sys.exit(1)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    try:
        profile, profile_sha256, _ = load_active()
    except (OSError, ValueError) as exc:
        print(f"模型配置无效：{exc}", file=sys.stderr)
        sys.exit(1)
    override = override_path()
    summary = {
        "source": str(override) if override.exists() else str(PROFILE_PATH),
        "profile_sha256": profile_sha256,
        "author": profile.roles["author"].model_dump(),
        "reviewer": profile.roles["reviewer"].model_dump(),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
