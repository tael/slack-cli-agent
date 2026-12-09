from __future__ import annotations

from pathlib import Path

from tests.conftest import git_admin_prefixes


class TestGitAdminPrefixes:
    def test_a_plain_checkout_needs_only_its_own_git_dir(self, tmp_path: Path) -> None:
        (tmp_path / ".git").mkdir()

        assert git_admin_prefixes(tmp_path) == ()

    def test_a_worktree_also_needs_the_shared_git_dir(self, tmp_path: Path) -> None:
        main = tmp_path / "main"
        common = main / ".git"
        admin = common / "worktrees" / "wt"
        admin.mkdir(parents=True)
        worktree = tmp_path / "wt"
        worktree.mkdir()
        (worktree / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")

        prefixes = git_admin_prefixes(worktree)

        assert str(admin) in prefixes
        assert str(common) in prefixes

    def test_a_missing_git_entry_adds_nothing(self, tmp_path: Path) -> None:
        assert git_admin_prefixes(tmp_path) == ()

    def test_an_unparseable_git_file_adds_nothing(self, tmp_path: Path) -> None:
        (tmp_path / ".git").write_text("not a gitdir pointer\n", encoding="utf-8")

        assert git_admin_prefixes(tmp_path) == ()
