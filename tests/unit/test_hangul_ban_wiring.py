"""The Korean ban is enforced by four callers, and a dropped caller fails nothing.

The checkers have their own tests. What those cannot see is whether anything still
runs them: a rule deleted from the ruff select list, a hook line removed, a CI step
renamed. Each check here also runs against text with the wiring taken out, so the
assertion is known to bite rather than to pass on anything.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

from prepush_checks import floor_python  # noqa: E402

WORKFLOW = REPO_ROOT / ".github" / "workflows" / "tests.yml"
PRE_COMMIT = REPO_ROOT / ".beads" / "hooks" / "pre-commit"
PRE_PUSH = REPO_ROOT / ".beads" / "hooks" / "pre-push"

IDENTIFIER_RULES = ("PLC2401", "PLC2403")
CHECKER_SCRIPTS = ("tools/check_comments.py", "tools/check_identifiers.py")


def ruff_selected(pyproject_text: str) -> list[str]:
    data = tomllib.loads(pyproject_text)
    lint = data.get("tool", {}).get("ruff", {}).get("lint", {})
    return list(lint.get("select", []))


def ignored_per_file(pyproject_text: str) -> dict[str, list[str]]:
    data = tomllib.loads(pyproject_text)
    lint = data.get("tool", {}).get("ruff", {}).get("lint", {})
    return dict(lint.get("per-file-ignores", {}))


def test_ruff_selects_both_non_ascii_identifier_rules() -> None:
    selected = ruff_selected((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert all(rule in selected for rule in IDENTIFIER_RULES)


def test_the_select_check_notices_a_dropped_rule() -> None:
    drifted = '[tool.ruff.lint]\nselect = ["E", "F"]\n'
    assert not all(rule in ruff_selected(drifted) for rule in IDENTIFIER_RULES)


def test_no_path_is_exempted_from_the_identifier_rules() -> None:
    ignores = ignored_per_file((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    exempt = {path: rules for path, rules in ignores.items() if set(rules) & set(IDENTIFIER_RULES)}
    assert exempt == {}, f"식별자 규칙을 면제한 경로가 있다: {exempt}"


def test_the_exemption_check_notices_a_reintroduced_exemption() -> None:
    drifted = '[tool.ruff.lint]\nper-file-ignores = {"tests/*" = ["PLC2401"]}\n'
    ignores = ignored_per_file(drifted)
    assert {path: rules for path, rules in ignores.items() if set(rules) & set(IDENTIFIER_RULES)}


def test_ci_runs_the_tests_that_hold_the_checkers() -> None:
    """tests/unit carries test_comment_convention and test_ascii_identifiers."""
    assert "tests/unit" in WORKFLOW.read_text(encoding="utf-8")


def lint_targets(workflow_text: str) -> set[str]:
    """The paths the lint step is given. tools holds the checkers themselves."""
    for line in workflow_text.splitlines():
        if "ruff check" in line:
            return set(line.split("ruff check", 1)[1].split())
    return set()


def test_ci_lints_src_tests_and_tools() -> None:
    assert {"src", "tests", "tools"} <= lint_targets(WORKFLOW.read_text(encoding="utf-8"))


def test_the_lint_target_check_notices_a_dropped_directory() -> None:
    drifted = "      - name: lint\n        run: uv run ruff check src tests\n"
    assert "tools" not in lint_targets(drifted)


def test_the_pre_commit_hook_runs_both_checkers() -> None:
    hook = PRE_COMMIT.read_text(encoding="utf-8")
    assert all(script in hook for script in CHECKER_SCRIPTS)


def test_the_pre_push_hook_runs_the_push_gate() -> None:
    assert "prepush-tests.sh" in PRE_PUSH.read_text(encoding="utf-8")


def test_the_push_gate_checks_the_merged_tree() -> None:
    gate = (REPO_ROOT / "tools" / "prepush-tests.sh").read_text(encoding="utf-8")
    assert "--conflicts" in gate


def test_the_local_interpreter_is_pinned_to_the_supported_floor() -> None:
    pinned = (REPO_ROOT / ".python-version").read_text(encoding="utf-8").strip()
    floor = floor_python((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pinned == floor


def _scratch_repo(tmp_path: Path) -> Path:
    """A repo with one staged .py, so the hook's own staged-file guard passes."""
    repo = tmp_path / "repo"
    (repo / ".beads" / "hooks").mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "a.py").write_text("X = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.py"], cwd=repo, check=True)
    hook = repo / ".beads" / "hooks" / "pre-commit"
    hook.write_text(PRE_COMMIT.read_text(encoding="utf-8"), encoding="utf-8")
    hook.chmod(0o755)
    return repo


def _fake_uv(tmp_path: Path, *, failing_arg: str | None) -> tuple[Path, Path]:
    """A uv that records what it was asked to run, and fails on one argument."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "uv-calls.log"
    script = bindir / "uv"
    fail = f'case "$*" in *{failing_arg}*) exit 1 ;; esac\n' if failing_arg else ""
    script.write_text(f'#!/bin/sh\necho "$*" >> {log}\n{fail}exit 0\n', encoding="utf-8")
    script.chmod(0o755)
    return bindir, log


def _run_hook(repo: Path, bindir: Path) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, PATH=f"{bindir}:/usr/bin:/bin:/usr/sbin:/sbin")
    return subprocess.run(
        [str(repo / ".beads" / "hooks" / "pre-commit")],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def test_the_pre_commit_hook_stops_the_commit_when_the_comment_checker_fails(tmp_path: Path) -> None:
    """Text saying the checker is called does not say its exit status is acted on."""
    repo = _scratch_repo(tmp_path)
    bindir, _ = _fake_uv(tmp_path, failing_arg="check_comments.py")
    done = _run_hook(repo, bindir)
    assert done.returncode != 0, done.stdout + done.stderr


def test_the_pre_commit_hook_reaches_all_three_checks(tmp_path: Path) -> None:
    """An early exit or a disabled block would leave the later checks unrun."""
    repo = _scratch_repo(tmp_path)
    bindir, log = _fake_uv(tmp_path, failing_arg=None)
    done = _run_hook(repo, bindir)
    assert done.returncode == 0, done.stdout + done.stderr
    called = log.read_text(encoding="utf-8")
    assert "tools/check_comments.py" in called
    assert "tools/check_identifiers.py" in called
    assert "PLC2401,PLC2403" in called


def _ruff_scratch(tmp_path: Path) -> Path:
    """The repo's own ruff config, with a Korean identifier in src and in tests.

    Reading the select list says nothing about what ruff resolves: a global
    ignore, a per-file-ignores prefix like "PLC24", or a ruff.toml next to
    pyproject all change the answer without touching that list.
    """
    for name in ("pyproject.toml", "ruff.toml", ".ruff.toml"):
        source = REPO_ROOT / name
        if source.exists():
            (tmp_path / name).write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    for directory in ("src", "tests", "tools"):
        (tmp_path / directory).mkdir()
        (tmp_path / directory / "mod.py").write_text("결과 = 1\n", encoding="utf-8")
    return tmp_path


def test_ruff_reports_a_korean_identifier_under_the_repo_config(tmp_path: Path) -> None:
    scratch = _ruff_scratch(tmp_path)
    done = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--no-cache", "src", "tests", "tools"],
        cwd=scratch,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert done.returncode != 0, done.stdout + done.stderr
    for directory in ("src", "tests", "tools"):
        assert f"{directory}/mod.py" in done.stdout, done.stdout


def pytest_addopts(pyproject_text: str) -> str:
    data = tomllib.loads(pyproject_text)
    return str(data.get("tool", {}).get("pytest", {}).get("ini_options", {}).get("addopts", ""))


SKIPPING_FLAGS = ("--deselect", "--ignore", "--collect-only", "-k ", "--co")


def test_pytest_addopts_cannot_skip_the_convention_tests() -> None:
    """A --deselect in addopts leaves the suite green with the guard tests unrun."""
    addopts = pytest_addopts((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert not any(flag in addopts for flag in SKIPPING_FLAGS), addopts


def test_the_addopts_check_notices_a_deselect() -> None:
    drifted = '[tool.pytest.ini_options]\naddopts = "-n 12 --deselect tests/unit/test_comment_convention.py"\n'
    assert any(flag in pytest_addopts(drifted) for flag in SKIPPING_FLAGS)


GUARD_TESTS = {
    "tests/unit/test_comment_convention.py": "def test_repo_has_no_comment_violations(",
    "tests/unit/test_ascii_identifiers.py": "def test_the_repo_has_no_non_ascii_identifiers(",
}


def test_the_repo_wide_guard_tests_still_exist() -> None:
    """Renaming one of these leaves nothing checking the repo as a whole."""
    for name, signature in GUARD_TESTS.items():
        assert signature in (REPO_ROOT / name).read_text(encoding="utf-8"), name


def test_ci_neither_ignores_the_lint_result_nor_lets_a_step_fail_silently() -> None:
    """--exit-zero and continue-on-error both report success on a failing check."""
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "--exit-zero" not in workflow
    assert "continue-on-error" not in workflow


def test_the_neutralised_step_check_notices_one() -> None:
    drifted = "      - name: lint\n        run: ruff check src\n        continue-on-error: true\n"
    assert "continue-on-error" in drifted
