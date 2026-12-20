"""Pre-push checks for the two things CI judges on but a local test run never reaches.

A local run tests the working tree with one interpreter. CI tests the tree merged
with main, on the oldest and newest supported Python. A conflict is the worse of
the two: GitHub cannot build `refs/pull/N/merge`, so no run is created at all and
the pull request reports no checks rather than a failure.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

from prepush_checks import CONFLICT_EXIT, conflicting_paths, floor_python  # noqa: E402


def _run(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "scratch"
    repo.mkdir()
    _run(repo, "init", "-q", "-b", "main")
    _run(repo, "config", "user.email", "t@example.com")
    _run(repo, "config", "user.name", "t")
    _run(repo, "config", "commit.gpgsign", "false")
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    _run(repo, "add", "a.txt")
    _run(repo, "commit", "-q", "-m", "base")
    return repo


def _branch_from_base(repo: Path, name: str, content: str) -> None:
    _run(repo, "checkout", "-q", "-b", name, "main")
    (repo / "a.txt").write_text(content, encoding="utf-8")
    _run(repo, "commit", "-q", "-am", name)


def test_floor_python_reads_the_requires_python_floor() -> None:
    assert floor_python('requires-python = ">=3.11"\n') == "3.11"


def test_floor_python_takes_the_lower_bound_of_a_compound_specifier() -> None:
    assert floor_python('requires-python = ">=3.11,<4.0"\n') == "3.11"


def test_floor_python_reads_the_real_pyproject() -> None:
    assert floor_python((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")).startswith("3.")


def test_floor_python_fails_loudly_when_the_floor_is_absent() -> None:
    with pytest.raises(ValueError):
        floor_python("[project]\nname = 'x'\n")


@pytest.mark.slow
def test_conflicting_paths_lists_the_file_both_sides_changed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _branch_from_base(repo, "feature", "mine\n")
    _run(repo, "checkout", "-q", "main")
    (repo / "a.txt").write_text("theirs\n", encoding="utf-8")
    _run(repo, "commit", "-q", "-am", "theirs")
    _run(repo, "checkout", "-q", "feature")
    assert conflicting_paths(repo, "main") == ["a.txt"]


@pytest.mark.slow
def test_conflicting_paths_is_empty_when_the_two_sides_touch_different_files(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _run(repo, "checkout", "-q", "-b", "feature", "main")
    (repo / "b.txt").write_text("mine\n", encoding="utf-8")
    _run(repo, "add", "b.txt")
    _run(repo, "commit", "-q", "-m", "mine")
    _run(repo, "checkout", "-q", "main")
    (repo / "c.txt").write_text("theirs\n", encoding="utf-8")
    _run(repo, "add", "c.txt")
    _run(repo, "commit", "-q", "-m", "theirs")
    _run(repo, "checkout", "-q", "feature")
    assert conflicting_paths(repo, "main") == []


def test_conflicting_paths_is_empty_when_the_base_has_not_moved(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _branch_from_base(repo, "feature", "mine\n")
    assert conflicting_paths(repo, "main") == []


def test_conflicting_paths_reports_a_missing_base_as_an_error(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    with pytest.raises(subprocess.CalledProcessError):
        conflicting_paths(repo, "origin/does-not-exist")


def _cli(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(REPO_ROOT / "tools" / "prepush_checks.py"), "--repo", str(repo), *args],
        capture_output=True,
        text=True,
    )


def test_the_cli_leaves_with_the_conflict_code_so_the_hook_can_tell_it_apart(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _branch_from_base(repo, "feature", "mine\n")
    _run(repo, "checkout", "-q", "main")
    (repo / "a.txt").write_text("theirs\n", encoding="utf-8")
    _run(repo, "commit", "-q", "-am", "theirs")
    _run(repo, "checkout", "-q", "feature")
    done = _cli(repo, "--conflicts", "main")
    assert done.returncode == CONFLICT_EXIT
    assert done.stdout.split() == ["a.txt"]


@pytest.mark.slow
def test_the_cli_leaves_with_zero_on_a_clean_merge(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _branch_from_base(repo, "feature", "mine\n")
    assert _cli(repo, "--conflicts", "main").returncode == 0


@pytest.mark.slow
def test_the_cli_does_not_use_the_conflict_code_for_a_ref_it_cannot_resolve(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    done = _cli(repo, "--conflicts", "origin/does-not-exist")
    assert done.returncode not in (0, CONFLICT_EXIT)
