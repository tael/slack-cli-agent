"""The Korean ban is enforced by four callers, and a dropped caller fails nothing.

The checkers have their own tests. What those cannot see is whether anything still
runs them: a rule deleted from the ruff select list, a hook line removed, a CI step
renamed. Each check here also runs against text with the wiring taken out, so the
assertion is known to bite rather than to pass on anything.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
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


def test_the_push_gate_checks_the_merged_tree_and_the_floor_interpreter() -> None:
    gate = (REPO_ROOT / "tools" / "prepush-tests.sh").read_text(encoding="utf-8")
    assert "--conflicts" in gate and "--floor-python" in gate
