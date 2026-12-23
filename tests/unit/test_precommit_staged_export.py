"""The pre-commit hook checks what is staged, not what the work tree holds."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
HOOK = REPO_ROOT / ".beads" / "hooks" / "pre-commit"
BAD = "VIOLATION"
GOOD = "fine"
CEILING_SEC = 60

# Stands in for tools/checks.sh: every gate fails when src/mod.py of the tree
# it sits in holds the marker, so the test sees which tree the hook handed it.
# The literals gate reads the index itself and is not what these tests probe.
STUB_CHECKS = f"""#!/usr/bin/env bash
[ "$1" = literals ] && exit 0
cd "$(dirname "${{BASH_SOURCE[0]}}")/.."
if grep -q {BAD} src/mod.py; then
  exit 1
fi
"""


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        ["git", *args], cwd=repo, check=check, capture_output=True, text=True, env=env, timeout=CEILING_SEC
    )


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "scratch"
    (repo / ".beads" / "hooks").mkdir(parents=True)
    (repo / "tools").mkdir()
    (repo / "src").mkdir()
    _git(repo, "init", "-q", "-b", "work")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "config", "core.hooksPath", ".beads/hooks")
    shutil.copy(HOOK, repo / ".beads" / "hooks" / "pre-commit")
    checks = repo / "tools" / "checks.sh"
    checks.write_text(STUB_CHECKS, encoding="utf-8")
    for executable in (checks, repo / ".beads" / "hooks" / "pre-commit"):
        executable.chmod(0o755)
    (repo / "src" / "mod.py").write_text(GOOD + "\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "base")
    return repo


def _commit(repo: Path) -> subprocess.CompletedProcess[str]:
    # A minimal PATH keeps the developer's shell tools out of the hook run.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["PATH"] = f"{Path(shutil.which('git') or '/usr/bin/git').parent}:/usr/bin:/bin"
    return subprocess.run(
        ["git", "commit", "-q", "-m", "change"],
        cwd=repo,
        capture_output=True,
        text=True,
        env=env,
        timeout=CEILING_SEC,
    )


def _write(repo: Path, text: str) -> None:
    (repo / "src" / "mod.py").write_text(text + "\n", encoding="utf-8")


@pytest.mark.slow
def test_a_violation_fixed_only_in_the_work_tree_still_blocks_the_commit(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _write(repo, BAD)
    _git(repo, "add", "src/mod.py")
    _write(repo, GOOD)
    done = _commit(repo)
    assert done.returncode != 0
    assert _git(repo, "rev-list", "--count", "HEAD").stdout.strip() == "1"


@pytest.mark.slow
def test_a_violation_only_in_the_work_tree_does_not_block_a_clean_staged_copy(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "other.txt").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "other.txt")
    _write(repo, BAD)
    done = _commit(repo)
    assert done.returncode == 0, done.stderr
    assert _git(repo, "rev-list", "--count", "HEAD").stdout.strip() == "2"


@pytest.mark.slow
def test_a_commit_that_stages_nothing_skips_the_export(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _write(repo, BAD)
    done = subprocess.run(
        ["git", "commit", "-q", "--allow-empty", "-m", "empty"],
        cwd=repo,
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin"},
        timeout=CEILING_SEC,
    )
    assert done.returncode == 0, done.stderr


def _tracked_hooks() -> list[Path]:
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z", ".beads/hooks"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout=CEILING_SEC,
        ).stdout
    except (subprocess.CalledProcessError, FileNotFoundError):
        # An export has no .git, and holds only tracked files.
        return sorted(HOOK.parent.iterdir())
    return sorted(REPO_ROOT / name for name in out.split("\0") if name)


def test_the_tracked_hooks_are_the_project_gates_only() -> None:
    names = [path.name for path in _tracked_hooks()]
    assert names == ["commit-msg", "pre-commit", "pre-push", "reference-transaction"]


def test_every_tracked_hook_is_executable_and_free_of_beads() -> None:
    for hook in _tracked_hooks():
        assert os.access(hook, os.X_OK), hook.name
        text = hook.read_text(encoding="utf-8")
        assert "BEADS" not in text, hook.name
        assert "bd hooks" not in text, hook.name
