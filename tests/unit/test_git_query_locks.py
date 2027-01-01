"""A killed git query leaves no index.lock in the checkout it reads."""

from __future__ import annotations

import contextlib
import subprocess
from pathlib import Path

import pytest

from slack_cli_agent.preflight.code_checks import SourceTreeCheck
from slack_cli_agent.reliability import gitcheckout

STATUS = ["status", "--porcelain", "--untracked-files=no"]
# Hangs only while git holds the index lock, so the kill always lands there.
HOLD_FILTER = "if [ -e .git/index.lock ]; then sleep 3 2>/dev/null; fi; cat"


def _git(cwd: Path, *args: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", *identity, *args], cwd=cwd, capture_output=True, timeout=30, check=True)


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A checkout with one modified file whose comparison stalls under the index lock."""
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / ".gitattributes").write_text("a.txt filter=hold\n", encoding="utf-8")
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "init")
    _git(tmp_path, "config", "filter.hold.clean", HOLD_FILTER)
    (tmp_path / "a.txt").write_text("two\n", encoding="utf-8")
    return tmp_path


def test_a_timed_out_checkout_query_leaves_no_index_lock(checkout: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gitcheckout, "GIT_TIMEOUT_SEC", 0.7)

    status = gitcheckout.git_in(checkout)(STATUS)

    assert not (checkout / ".git" / "index.lock").exists()
    assert status == "M a.txt"


def test_a_timed_out_source_tree_query_leaves_no_index_lock(checkout: Path) -> None:
    with contextlib.suppress(subprocess.TimeoutExpired):
        SourceTreeCheck(root=checkout)._git(checkout, *STATUS, timeout=0.7)

    assert not (checkout / ".git" / "index.lock").exists()
