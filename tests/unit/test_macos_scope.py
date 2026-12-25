"""The macos job runs only when a file it depends on changed since the last verified main commit."""

from __future__ import annotations

import ast
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from test_release_workflow import TESTS, _parse

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

import macos_scope

CONFTEST = Path(__file__).resolve().parents[1] / "conftest.py"


def _macos_only_files() -> tuple[str, ...]:
    for node in ast.parse(CONFTEST.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "MACOS_ONLY_FILES":
            return tuple(ast.literal_eval(node.value))
    raise AssertionError("MACOS_ONLY_FILES 가 없다")


MACOS_ONLY_FILES = _macos_only_files()
SHA = "c" * 40
BASE = "b" * 40


def _api(runs: list[tuple[str, str, str]]) -> Any:
    """runs: (head_sha, run id, macos conclusion), newest first."""

    def api(path: str) -> object:
        if "/runs?" in path:
            return {"workflow_runs": [{"id": rid, "head_sha": sha} for sha, rid, _ in runs]}
        rid = path.split("/")[2]
        conclusion = next(c for _, r, c in runs if r == rid)
        return {"jobs": [{"name": "lint", "conclusion": "success"}, {"name": "macos", "conclusion": conclusion}]}

    return api


def _diff(files: list[str]) -> Any:
    def diff(args: Sequence[str]) -> str:
        assert args[-1] == f"{BASE}..{SHA}"
        return "\n".join(files) + "\n"

    return diff


def test_a_relevant_change_runs_macos() -> None:
    api = _api([(BASE, "1", "success")])
    assert macos_scope.decide(SHA, api, _diff(["README.md", "tools/register-launchd.sh"]))


def test_an_unrelated_change_skips_macos() -> None:
    api = _api([(BASE, "1", "success")])
    assert not macos_scope.decide(SHA, api, _diff(["docs/a.md", "src/slack_cli_agent/prompt/x.py"]))


def test_files_of_several_commits_are_all_judged() -> None:
    api = _api([(BASE, "1", "success")])
    assert macos_scope.decide(SHA, api, _diff(["docs/a.md", "docs/b.md", "uv.lock"]))


def test_unknown_changed_files_run_macos() -> None:
    def failing(args: Sequence[str]) -> str:
        raise OSError("git 없음")

    assert macos_scope.decide(SHA, _api([(BASE, "1", "success")]), failing)


def test_a_failed_lookup_runs_macos() -> None:
    def api(path: str) -> object:
        raise OSError("조회 실패")

    assert macos_scope.decide(SHA, api, _diff([]))


def test_no_verified_commit_runs_macos() -> None:
    assert macos_scope.decide(SHA, _api([(BASE, "1", "cancelled")]), _diff([]))


def test_an_unverified_earlier_change_is_still_judged_after_unrelated_commits() -> None:
    older = "a" * 40

    def diff(args: Sequence[str]) -> str:
        assert args[-1] == f"{older}..{SHA}"
        return "tools/register-launchd.sh\ndocs/a.md\n"

    runs = [(BASE, "1", "skipped"), ("d" * 40, "2", "cancelled"), (older, "3", "success")]
    assert macos_scope.decide(SHA, _api(runs), diff)


def test_the_current_commit_is_not_its_own_baseline() -> None:
    assert macos_scope.last_verified_sha(SHA, _api([(SHA, "1", "success")])) is None


@pytest.mark.parametrize("name", MACOS_ONLY_FILES)
def test_every_macos_only_test_file_is_relevant(name: str) -> None:
    assert macos_scope.is_relevant(f"tests/unit/{name}")


@pytest.mark.parametrize("path", ["tests/conftest.py", "tools/checks.sh", "pyproject.toml", "uv.lock",
                                  ".github/workflows/tests.yml"])
def test_files_the_job_runs_with_are_relevant(path: str) -> None:
    assert macos_scope.is_relevant(path)


def test_the_workflow_runs_exactly_the_macos_only_test_files() -> None:
    steps = _parse(TESTS)["jobs"]["macos"]["steps"]
    command = next(step["run"] for step in steps if "macOS 전용" in step.get("name", ""))
    ran = {word.rsplit("/", 1)[-1] for word in command.split() if word.endswith(".py")}
    assert ran == set(MACOS_ONLY_FILES)


def test_a_skipped_macos_job_is_gated_by_the_scope_job() -> None:
    jobs = _parse(TESTS)["jobs"]
    assert jobs["macos"]["needs"] == "macos-scope"
    assert "needs.macos-scope.outputs.run == 'true'" in jobs["macos"]["if"]
    assert "macos" not in jobs["all-green"]["needs"]
