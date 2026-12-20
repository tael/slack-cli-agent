"""build_stamp: which commit a wheel is built from, and the version derived from it."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from slack_cli_agent import build_stamp

COMMIT = "0123456789abcdef0123456789abcdef01234567"


def test_environment_commit_wins_without_running_git(tmp_path: Path) -> None:
    assert build_stamp.build_commit(tmp_path, {build_stamp.COMMIT_ENV: COMMIT.upper() + "\n"}) == COMMIT


def test_malformed_environment_commit_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        build_stamp.build_commit(tmp_path, {build_stamp.COMMIT_ENV: "main"})


@pytest.mark.slow
def test_git_head_is_used_when_no_environment_commit(tmp_path: Path) -> None:
    env = {
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
        "HOME": str(tmp_path), "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
    }
    repo = tmp_path / "r"
    repo.mkdir()
    for args in (["init", "-b", "main"], ["commit", "--allow-empty", "-m", "x"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)
    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True, env=env
    ).stdout.strip()
    assert build_stamp.build_commit(repo, {}) == head


def test_no_commit_source_gives_empty(tmp_path: Path) -> None:
    assert build_stamp.build_commit(tmp_path, {}) == ""


def test_version_carries_the_short_commit() -> None:
    assert build_stamp.build_version(COMMIT) == f"{build_stamp.BASE_VERSION}+g{COMMIT[:12]}"
    assert build_stamp.build_version("") == build_stamp.BASE_VERSION
