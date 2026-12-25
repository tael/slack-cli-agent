"""The aggregate job is the single required check and fails unless every needed job succeeded."""

from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest
from test_release_workflow import TESTS, _parse

AGGREGATE = "all-green"
JQ_FILTER = "all(.[]; .result == \"success\")"


@pytest.fixture(scope="module")
def jobs() -> dict[str, Any]:
    loaded: dict[str, Any] = _parse(TESTS)["jobs"]
    return loaded


def test_the_aggregate_job_runs_even_when_a_needed_job_failed(jobs: dict[str, Any]) -> None:
    assert jobs[AGGREGATE]["if"] == "always()"


def test_the_aggregate_job_needs_every_job_except_the_optional_macos_ones(jobs: dict[str, Any]) -> None:
    expected = sorted(name for name in jobs if name not in (AGGREGATE, "macos", "macos-scope"))
    assert sorted(jobs[AGGREGATE]["needs"]) == expected


def _verdict(results: dict[str, str]) -> int:
    needs = {name: {"result": result} for name, result in results.items()}
    done = subprocess.run(
        ["jq", "-e", JQ_FILTER], input=json.dumps(needs), capture_output=True, text=True, timeout=30, check=False,
    )
    return done.returncode


@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped"])
def test_any_result_but_success_fails_the_aggregate(result: str) -> None:
    assert _verdict({"lint": "success", "unit": result}) != 0


def test_all_successful_needs_pass_the_aggregate() -> None:
    assert _verdict({"lint": "success", "unit": "success"}) == 0


def test_the_verdict_step_uses_the_filter_this_test_exercises(jobs: dict[str, Any]) -> None:
    step = jobs[AGGREGATE]["steps"][0]
    assert JQ_FILTER in step["run"]
