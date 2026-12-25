"""Which closed issues' worktrees the issue manager clears."""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

from issue_claim import GhFailed
from issue_host import GitWorkspace


@pytest.fixture(autouse=True)
def identity(monkeypatch: pytest.MonkeyPatch) -> None:
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "t")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@t")


def git(cwd: Path, *args: str) -> str:
    done = GitWorkspace(cwd, cwd)._git(cwd, *args)
    done.check_returncode()
    return done.stdout.strip()


def commit(cwd: Path, name: str) -> None:
    (cwd / name).write_text(name, encoding="utf-8")
    git(cwd, "add", name)
    git(cwd, "commit", "-m", name)


@pytest.fixture
def space(tmp_path: Path) -> GitWorkspace:
    git(tmp_path, "init", "-q", "--bare", "-b", "main", "origin.git")
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", "-q", "origin.git", "checkout")
    commit(checkout, "base")
    git(checkout, "push", "-q", "origin", "HEAD:main")
    return GitWorkspace(checkout, tmp_path / "worktrees")


def open_tree(space: GitWorkspace, number: int) -> Path:
    return space(number, "")


def test_merged_tree_is_removed(space: GitWorkspace) -> None:
    path = open_tree(space, 1)
    assert space.sweep(set()) == [1]
    assert not path.exists()


def test_rebase_merged_tree_is_removed(space: GitWorkspace) -> None:
    path = open_tree(space, 2)
    commit(path, "work")
    commit(space.checkout, "other")
    git(space.checkout, "push", "-q", "origin", "HEAD:main")
    git(space.checkout, "cherry-pick", "refs/heads/im/issue-2")
    git(space.checkout, "push", "-q", "origin", "HEAD:main")
    assert space.sweep(set()) == [2]
    assert not path.exists()


def test_pushed_branch_tree_is_removed(space: GitWorkspace) -> None:
    path = open_tree(space, 3)
    commit(path, "work")
    git(path, "push", "-q", "origin", "HEAD:refs/heads/im/issue-3")
    assert space.sweep(set()) == [3]


def test_unmerged_commit_is_kept(space: GitWorkspace, caplog: pytest.LogCaptureFixture) -> None:
    path = open_tree(space, 4)
    commit(path, "work")
    with caplog.at_level(logging.WARNING, logger="issue_manager"):
        assert space.sweep(set()) == []
    assert path.exists()
    assert "#4" in caplog.text


def test_dirty_tree_is_kept(space: GitWorkspace) -> None:
    path = open_tree(space, 5)
    (path / "scratch").write_text("x", encoding="utf-8")
    assert space.sweep(set()) == []
    assert path.exists()


def test_open_issue_tree_is_kept(space: GitWorkspace) -> None:
    path = open_tree(space, 6)
    assert space.sweep({6}) == []
    assert path.exists()


def rewrite(cwd: Path, old: str, new: str) -> None:
    path = cwd / "lines"
    path.write_text(path.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
    git(cwd, "commit", "-am", new)


def shared_lines(space: GitWorkspace) -> None:
    (space.checkout / "lines").write_text("a\nb\nc\nd\ne\n", encoding="utf-8")
    git(space.checkout, "add", "lines")
    git(space.checkout, "commit", "-m", "lines")
    git(space.checkout, "push", "-q", "origin", "HEAD:main")


def test_rebase_merge_next_to_a_changed_line_is_removed(space: GitWorkspace) -> None:
    shared_lines(space)
    path = open_tree(space, 7)
    rewrite(path, "c", "C")
    rewrite(space.checkout, "a", "A")
    git(space.checkout, "cherry-pick", "refs/heads/im/issue-7")
    git(space.checkout, "push", "-q", "origin", "HEAD:main")
    assert space.sweep(set()) == [7]


def test_unpushed_commits_that_cancel_out_are_kept(space: GitWorkspace) -> None:
    shared_lines(space)
    path = open_tree(space, 8)
    rewrite(path, "c", "C")
    rewrite(path, "C", "c")
    assert space.sweep(set()) == []
    assert path.exists()


def merged_space(space: GitWorkspace, reply: object) -> GitWorkspace:
    def gh(cmd: list[str]) -> str:
        if isinstance(reply, Exception):
            raise reply
        assert "--state" in cmd and cmd[cmd.index("--state") + 1] == "merged"
        return json.dumps(reply)

    return GitWorkspace(space.checkout, space.root, gh)


def diverged_tree(space: GitWorkspace, number: int) -> tuple[Path, str]:
    path = open_tree(space, number)
    commit(path, "work")
    return path, git(path, "rev-parse", "HEAD")


def test_head_of_merged_pr_is_removed(space: GitWorkspace) -> None:
    path, head = diverged_tree(space, 9)
    assert merged_space(space, [{"headRefOid": head}]).sweep(set()) == [9]
    assert not path.exists()


def test_commit_after_merged_head_is_kept(space: GitWorkspace) -> None:
    path, head = diverged_tree(space, 10)
    commit(path, "more")
    assert merged_space(space, [{"headRefOid": head}]).sweep(set()) == []
    assert path.exists()


def test_dirty_tree_with_merged_head_is_kept(space: GitWorkspace) -> None:
    path, head = diverged_tree(space, 11)
    (path / "scratch").write_text("x", encoding="utf-8")
    assert merged_space(space, [{"headRefOid": head}]).sweep(set()) == []


def test_closed_unmerged_pr_is_kept(space: GitWorkspace) -> None:
    path, _ = diverged_tree(space, 12)
    assert merged_space(space, []).sweep(set()) == []
    assert path.exists()


def test_lookup_failure_is_kept_then_retried(space: GitWorkspace) -> None:
    path, head = diverged_tree(space, 13)
    assert merged_space(space, GhFailed("down")).sweep(set()) == []
    assert path.exists()
    assert merged_space(space, [{"headRefOid": head}]).sweep(set()) == [13]


def test_keep_reason_is_logged_only_when_it_changes(space: GitWorkspace, caplog: pytest.LogCaptureFixture) -> None:
    path, _ = diverged_tree(space, 14)
    sweeper = merged_space(space, [])
    with caplog.at_level(logging.WARNING, logger="issue_manager"):
        sweeper.sweep(set())
        sweeper.sweep(set())
        assert caplog.text.count("#14") == 1
        (path / "scratch").write_text("x", encoding="utf-8")
        sweeper.sweep(set())
    assert caplog.text.count("#14") == 2
