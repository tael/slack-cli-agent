"""Which commit the loaded code came from — core/source_state.py.

An editable install runs whatever the tree has checked out, so a branch switch
after boot leaves the loaded modules and the files read per request on
different commits.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from slack_cli_agent.core import source_state


def git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True,
        env={
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
            "HOME": str(root), "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        },
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "tree"
    root.mkdir()
    git(root, "init", "-b", "main")
    (root / "a.txt").write_text("1", encoding="utf-8")
    git(root, "add", "a.txt")
    git(root, "commit", "-m", "first")
    return root


class Testhead_commit:
    @pytest.mark.slow
    def test_reads_the_checked_out_commit(self, repo: Path) -> None:
        head = source_state.head_commit(repo)

        assert len(head) == 40
        assert head == (repo / ".git/refs/heads/main").read_text(encoding="utf-8").strip()

    def test_reads_from_a_subdirectory_too(self, repo: Path) -> None:
        deep = repo / "src" / "pkg"
        deep.mkdir(parents=True)

        assert source_state.head_commit(deep) == source_state.head_commit(repo)

    def test_not_a_git_tree_gives_blank_value(self, tmp_path: Path) -> None:
        """An empty value claims nothing, so a wheel install reports no drift."""
        assert source_state.head_commit(tmp_path / "없는곳") == ""

    def test_it_reads_even_with_only_a_bundled_reference(self, repo: Path) -> None:
        before = source_state.head_commit(repo)
        git(repo, "pack-refs", "--all")

        assert source_state.head_commit(repo) == before


class TestChangeAfterStartup:
    def test_does_not_claim_change_before_recording(self, repo: Path) -> None:
        source_state.forget_boot_commit()

        assert source_state.changed_since_boot(repo) is False

    @pytest.mark.slow
    def test_unchanged_is_not_a_change(self, repo: Path) -> None:
        source_state.record_boot_commit(repo)

        assert source_state.changed_since_boot(repo) is False

    def test_commit_moving_up_is_a_change(self, repo: Path) -> None:
        source_state.record_boot_commit(repo)
        (repo / "a.txt").write_text("2", encoding="utf-8")
        git(repo, "commit", "-am", "second")

        assert source_state.changed_since_boot(repo) is True

    def test_changing_branch_is_a_change(self, repo: Path) -> None:
        """The outage was a checkout in the tree the bots run from."""
        git(repo, "checkout", "-b", "other")
        (repo / "a.txt").write_text("2", encoding="utf-8")
        git(repo, "commit", "-am", "other work")
        git(repo, "checkout", "main")
        source_state.record_boot_commit(repo)
        git(repo, "checkout", "other")

        assert source_state.changed_since_boot(repo) is True

    def test_not_a_git_tree_does_not_claim_a_change(self, tmp_path: Path) -> None:
        source_state.record_boot_commit(tmp_path)

        assert source_state.changed_since_boot(tmp_path) is False

    @pytest.fixture(autouse=True)
    def _reset_record(self) -> None:
        source_state.forget_boot_commit()
