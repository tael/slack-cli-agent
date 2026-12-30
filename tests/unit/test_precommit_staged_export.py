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
    listed = _git(REPO_ROOT, "ls-files", "-z", ".beads/hooks", check=False)
    if listed.returncode != 0:
        # An export has no .git, and holds only tracked files.
        return sorted(HOOK.parent.iterdir())
    return sorted(REPO_ROOT / name for name in listed.stdout.split("\0") if name)


def test_the_tracked_hooks_are_the_project_gates_only() -> None:
    names = [path.name for path in _tracked_hooks()]
    assert names == ["commit-msg", "pre-commit", "pre-push", "reference-transaction"]


def test_every_tracked_hook_is_executable_and_free_of_beads() -> None:
    for hook in _tracked_hooks():
        assert os.access(hook, os.X_OK), hook.name
        text = hook.read_text(encoding="utf-8")
        assert "BEADS" not in text, hook.name
        assert "bd hooks" not in text, hook.name


# Every gate waits until the other four have started, so gates run one after
# another never see each other and fail.
BARRIER_CHECKS = """#!/usr/bin/env bash
[ "$1" = literals ] && exit 0
cd "$(dirname "${BASH_SOURCE[0]}")/.."
: >"started-$1"
for _ in $(seq 100); do
  [ "$(ls started-* | wc -l)" -eq 5 ] && exit 0
  sleep 0.05
done
exit 1
"""

CACHE_CHECKS = """#!/usr/bin/env bash
[ "$1" = type ] && printf '%s' "${MYPY_CACHE_DIR:-}" >"$CACHE_RECORD"
exit 0
"""

TWO_FAILURES_CHECKS = """#!/usr/bin/env bash
case "$1" in
  type | policy) echo "found by $1"; exit 1 ;;
  comments) echo "tool missing"; exit 69 ;;
esac
"""


def _stage_checks(repo: Path, checks: str) -> None:
    (repo / "tools" / "checks.sh").write_text(checks, encoding="utf-8")
    _write(repo, "changed")
    _git(repo, "add", "-A")


@pytest.mark.slow
def test_the_gates_run_side_by_side(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _stage_checks(repo, BARRIER_CHECKS)
    done = _commit(repo)
    assert done.returncode == 0, done.stderr


@pytest.mark.slow
def test_the_type_gate_reuses_the_cache_of_the_committing_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    record = tmp_path / "cache-dir"
    monkeypatch.setenv("CACHE_RECORD", str(record))
    monkeypatch.delenv("MYPY_CACHE_DIR", raising=False)
    _stage_checks(repo, CACHE_CHECKS)
    done = _commit(repo)
    assert done.returncode == 0, done.stderr
    assert Path(record.read_text(encoding="utf-8")) == repo.resolve() / ".mypy_cache"


@pytest.mark.slow
def test_one_attempt_reports_every_failing_gate(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _stage_checks(repo, TWO_FAILURES_CHECKS)
    done = _commit(repo)
    assert done.returncode != 0
    shown = done.stdout + done.stderr
    assert "found by type" in shown
    assert "found by policy" in shown
    assert "mypy 오류가 있어" in shown
    assert "정책 검사" in shown
    # A missing tool is not a violation, so the violation message stays out.
    assert "tool missing" in shown
    assert "한글이나 규약 위반" not in shown
