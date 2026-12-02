"""Hermes installer and script copy lifecycle tests, without host access."""

import shutil
import subprocess
import sys

import pytest
from support.hermes import ROOT, SOURCE, load


@pytest.mark.parametrize("name", ["ashare_schedule", "a-share-scoring"])
def test_existing_scripts_import(name, monkeypatch):
    monkeypatch.setattr(sys, "path", sys.path.copy())
    assert callable(load(name).main)


@pytest.fixture
def installer_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("A_SHARE_ADVISOR_STATE", str(tmp_path / "advisor"))
    for job in ("stop-alert", "daily-brief", "benchmark", "monthly-submit", "monthly-status", "capital-decide"):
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
    installer = load("install")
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
    installer = load("install")
    for name in installer.OBSOLETE:
        (target / name).write_text("retired script\n")
    result = run_install(repo, target, "--check")
    assert result.returncode == 1 and "待移除" in result.stdout
    assert all((target / name).exists() for name in installer.OBSOLETE)
    result = run_install(repo, target, "--apply")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("一致 ") == len(installer.scripts())
    assert not any((target / name).exists() for name in installer.OBSOLETE)
    assert unrelated.read_text() == "unrelated host script\n"
    assert (unrelated.stat().st_mode, unrelated.stat().st_mtime_ns) == (before.st_mode, before.st_mtime_ns)
    for source in installer.scripts():
        assert installer.fingerprint(source) == installer.fingerprint(target / source.name)
    installed = target / "a-share-scoring.sh"
    installed.write_text(installed.read_text() + "# changed\n")
    result = run_install(repo, target, "--check")
    assert result.returncode == 1 and "不同 a-share-scoring.sh" in result.stdout
    assert run_install(repo, target, "--apply").returncode == 0
    installed.chmod(installed.stat().st_mode ^ 0o111)
    result = run_install(repo, target, "--check")
    assert result.returncode == 1 and "不同 a-share-scoring.sh" in result.stdout


@pytest.mark.parametrize("change", ["modified", "staged", "untracked"])
def test_apply_refuses_dirty_source(installer_repo, tmp_path, change):
    repo, git = installer_repo
    source = repo / "ops/hermes" / ("extra.sh" if change == "untracked" else "a-share-scoring.sh")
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
