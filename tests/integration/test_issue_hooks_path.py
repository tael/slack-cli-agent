"""The issue manager host gets the commit and push checks: the registrar and the daemon set core.hooksPath."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools"))

import issue_host  # noqa: E402 - tools dir is put on sys.path above

NO_REPO_CONFIG = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}


def git(path: Path, *args: str) -> str:
    env = {**os.environ, **NO_REPO_CONFIG}
    done = subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, env=env, check=False, timeout=60
    )
    return done.stdout.strip()


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    path = tmp_path / "co"
    (path / "tools").mkdir(parents=True)
    shutil.copy(REPO / "tools" / "register-issue-manager.sh", path / "tools")
    git(path, "init", "-q")
    return path


def register(path: Path, *flags: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, **NO_REPO_CONFIG, "SCA_HOST_ALIAS": "t1", "HOME": str(path.parent)}
    return subprocess.run(
        ["/bin/bash", str(path / "tools" / "register-issue-manager.sh"), *flags],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=60,
    )


def test_registering_sets_the_hooks_path_of_an_unset_checkout(checkout: Path) -> None:
    # No .venv in the copy, so the run ends at the interpreter check, after the setting.
    assert register(checkout).returncode == 1
    assert git(checkout, "config", "--local", "core.hooksPath") == ".beads/hooks"


def test_print_changes_nothing(checkout: Path) -> None:
    assert register(checkout, "--print").returncode == 0
    assert git(checkout, "config", "--local", "core.hooksPath") == ""


def test_registering_keeps_a_path_already_set(checkout: Path) -> None:
    git(checkout, "config", "--local", "core.hooksPath", "elsewhere")
    register(checkout)
    assert git(checkout, "config", "--local", "core.hooksPath") == "elsewhere"


def test_the_daemon_sets_an_unset_path_once_and_logs_it(checkout: Path, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("WARNING", logger="issue_manager"):
        assert issue_host.ensure_hooks_path(checkout) is True
        assert issue_host.ensure_hooks_path(checkout) is False
    assert git(checkout, "config", "--local", "core.hooksPath") == ".beads/hooks"
    assert caplog.text.count("core.hooksPath 가 없어") == 1
