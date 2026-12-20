from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.preflight.check import PreflightContext
from slack_cli_agent.preflight.code_checks import SourceTreeCheck
from slack_cli_agent.preflight.suite import PreflightSuite


def make_profile(tmp_path: Path) -> Profile:
    return Profile.from_dict(
        {
            "name": "example",
            "primary_engine": {"type": "claude", "binary": str(tmp_path / "claude_bin"), "model": "m"},
            "owner_user_id": "U1",
            "troubleshoot_channel": "C1",
            "state_dir": str(tmp_path / "state"),
        }
    )


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


@pytest.fixture
def repos(tmp_path: Path) -> tuple[Path, Path]:
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    tree = tmp_path / "tree"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    git(tmp_path, "init", "-q", "-b", "main", str(seed))
    (seed / "a.py").write_text("x = 1\n", encoding="utf-8")
    git(seed, "add", "a.py")
    git(seed, "commit", "-q", "-m", "init")
    git(seed, "remote", "add", "origin", str(remote))
    git(seed, "push", "-q", "origin", "main")
    git(tmp_path, "clone", "-q", str(remote), str(tree))
    return remote, tree


def run(check: SourceTreeCheck, tmp_path: Path):
    return check.run(PreflightContext(profile=make_profile(tmp_path)))


def test_clean_and_equal_to_origin_main_passes(repos: tuple[Path, Path], tmp_path: Path) -> None:
    _, tree = repos
    result = run(SourceTreeCheck(root=tree), tmp_path)
    assert result.ok is True, result.detail


@pytest.mark.slow
def test_passes_if_ancestor_even_when_remote_is_ahead(repos: tuple[Path, Path], tmp_path: Path) -> None:
    remote, tree = repos
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(remote), str(other))
    (other / "b.py").write_text("y = 2\n", encoding="utf-8")
    git(other, "add", "b.py")
    git(other, "commit", "-q", "-m", "next")
    git(other, "push", "-q", "origin", "main")
    result = run(SourceTreeCheck(root=tree), tmp_path)
    assert result.ok is True, result.detail


@pytest.mark.slow
def test_uncommitted_modification_warns(repos: tuple[Path, Path], tmp_path: Path) -> None:
    _, tree = repos
    (tree / "a.py").write_text("x = 2\n", encoding="utf-8")
    result = run(SourceTreeCheck(root=tree), tmp_path)
    assert result.ok is False
    assert result.fatal is False
    assert "a.py" in result.detail


@pytest.mark.slow
def test_untracked_file_also_warns(repos: tuple[Path, Path], tmp_path: Path) -> None:
    _, tree = repos
    (tree / "new.py").write_text("z = 3\n", encoding="utf-8")
    result = run(SourceTreeCheck(root=tree), tmp_path)
    assert result.ok is False
    assert result.fatal is False


@pytest.mark.slow
def test_commit_not_in_origin_main_is_a_warning(repos: tuple[Path, Path], tmp_path: Path) -> None:
    _, tree = repos
    git(tree, "checkout", "-q", "-b", "local-work")
    (tree / "a.py").write_text("x = 9\n", encoding="utf-8")
    git(tree, "commit", "-q", "-am", "local")
    result = run(SourceTreeCheck(root=tree), tmp_path)
    assert result.ok is False
    assert result.fatal is False
    assert "origin/main" in result.detail


@pytest.mark.slow
def test_remote_lookup_failure_is_warning_and_does_not_block_startup(repos: tuple[Path, Path], tmp_path: Path) -> None:
    _, tree = repos
    git(tree, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    result = run(SourceTreeCheck(root=tree), tmp_path)
    assert result.ok is False
    assert result.fatal is False
    assert "원격 조회 실패" in result.detail


def test_not_a_git_work_tree_passes_through(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    result = run(SourceTreeCheck(root=plain), tmp_path)
    assert result.ok is True, result.detail


@pytest.mark.slow
def test_is_in_the_standard_check_list_and_can_start_even_if_it_fails(repos: tuple[Path, Path], tmp_path: Path) -> None:
    _, tree = repos
    (tree / "a.py").write_text("x = 2\n", encoding="utf-8")
    suite = PreflightSuite()
    found = [c for c in suite.checks if isinstance(c, SourceTreeCheck)]
    assert found, "표준 점검 목록에 운영 트리 점검이 없다"
    report = PreflightSuite(checks=[SourceTreeCheck(root=tree)]).run(make_profile(tmp_path))
    assert report.bootable is True
    lines = [line for _, line in PreflightSuite(checks=[SourceTreeCheck(root=tree)]).messages(report)]
    assert lines[0].startswith("[경고] source_tree")
