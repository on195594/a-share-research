#!/usr/bin/env python3
"""Recompute every saved policy evaluation with the live code and with this tree, then list what changed.

    uv run python scripts/policy_replay.py <live SHA>

Production keeps the complete input of each evaluation, so no sample file has to be kept. Differences are listed
for a person to judge: an intended rule change shows up here too. The database is only read.
"""
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
LIVE = Path("/home/lin/a-share-research-data/app.db")


def recompute() -> dict:
    from a_share_research.policy import service

    conn = sqlite3.connect(f"{LIVE.as_uri()}?mode=ro", uri=True)
    results = {}
    for number, captured, context in conn.execute("SELECT id, input, capture_context FROM policy_evaluations ORDER BY id"):
        action = json.loads(context)["request"]["action"].removeprefix("policy.")
        try:
            result = service._calculate(action, service.Capture.model_validate_json(captured)).model_dump(mode="json")
        except Exception as exc:  # A record one side cannot compute is itself a difference.
            result = {"error": f"{type(exc).__name__}: {exc}"[:200]}
        results[f"#{number} {action}"] = result
    return results


def run(tree: Path, work: str) -> dict:
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": str(tree), "DATA_DIR": f"{work}/data"}
    done = subprocess.run([sys.executable, "-P", __file__], env=env, cwd=work, check=True, stdout=subprocess.PIPE)
    return json.loads(done.stdout)


def differences(old, new, path=""):
    if isinstance(old, dict) and isinstance(new, dict):
        for key in sorted(old.keys() | new.keys()):
            yield from differences(old.get(key), new.get(key), f"{path}.{key}")
    elif isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        for index, pair in enumerate(zip(old, new, strict=True)):
            yield from differences(*pair, f"{path}[{index}]")
    elif old != new:
        yield re.sub(r"\[\d+\]", "[]", path), old, new


def main(base: str) -> None:
    with tempfile.TemporaryDirectory() as work:
        tree = Path(work, "live")
        tree.mkdir()
        archive = subprocess.run(["git", "-C", str(ROOT), "archive", base, "a_share_research"], check=True, stdout=subprocess.PIPE)
        subprocess.run(["tar", "-x", "-C", str(tree)], input=archive.stdout, check=True)
        old, new = run(tree, work), run(ROOT, work)
    changed: dict[str, dict] = {}
    for name in old:
        for path, before, after in differences(old[name], new[name]):
            changed.setdefault(path, {}).setdefault(name, (before, after))
    failed = sum("error" in result for result in new.values())
    print(f"Policy replay: {len(new)} evaluations, {failed} cannot be computed, {len(changed)} fields differ from {base[:7]}")
    for path, where in changed.items():
        name, (before, after) = next(iter(where.items()))
        print(f"  {path.lstrip('.')} in {len(where)}, first {name}: {str(before)[:120]} -> {str(after)[:120]}")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        main(sys.argv[1])
    else:
        json.dump(recompute(), sys.stdout)
