"""Worktree sweep, leftover TMPDIR and a short disk, all met by one manager at once."""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import issue_host
import issue_manager as im
from issue_manager_support import FakeRepo, World, manager, repo, world

__all__ = ["manager", "repo", "world"]


def _git(cwd: Path, *args: str) -> None:
    issue_host.GitWorkspace(cwd, cwd)._git(cwd, *args).check_returncode()


def _commit(cwd: Path, name: str, text: str) -> None:
    (cwd / name).write_text(text, encoding="utf-8")
    _git(cwd, "add", name)
    _git(cwd, "commit", "-q", "-m", name)


@pytest.fixture
def space(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> issue_host.GitWorkspace:
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "t")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@t")
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", "origin.git")
    _git(tmp_path, "clone", "-q", "origin.git", "checkout")
    checkout = tmp_path / "checkout"
    _commit(checkout, "lines", "a\nb\nc\nd\ne\n")
    _git(checkout, "push", "-q", "origin", "HEAD:main")
    return issue_host.GitWorkspace(checkout, tmp_path / "state" / "worktrees")


def test_one_restart_and_round_covers_every_leftover(
    manager: im.Manager, repo: FakeRepo, world: World, space: issue_host.GitWorkspace,
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    merged = space(1, "")
    _commit(merged, "lines", "a\nb\nC\nd\ne\n")
    _commit(space.checkout, "lines", "A\nb\nc\nd\ne\n")
    _git(space.checkout, "cherry-pick", "refs/heads/im/issue-1")
    _git(space.checkout, "push", "-q", "origin", "HEAD:main")
    unmerged = space(2, "")
    _commit(unmerged, "work", "w")
    killed = issue_host.run_tmp(tmp_path / "state", "issue-2-killed")
    (killed / "junk").write_text("x", encoding="utf-8")
    waiting = repo.add(3)
    world.free = issue_host.MIN_FREE_BYTES - 1
    manager.ports = dataclasses.replace(manager.ports, sweep=space.sweep)

    with caplog.at_level("WARNING", logger="issue_manager"):
        manager.reap_orphan()
        assert manager.round() == im.IDLE_SEC

    assert not merged.exists()
    assert unmerged.exists()
    assert "이슈 #2 워크트리를 지우지 않는다" in caplog.text
    assert not killed.exists()
    assert world.runs() == 0 and not waiting.writes
    assert "새 이슈를 맡지 않는다" in caplog.text
