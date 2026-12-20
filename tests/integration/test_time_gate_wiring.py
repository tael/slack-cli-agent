"""The budget hook in tests/conftest.py is registered and bites: a real pytest run proves it."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

GATED_MODULE = """
import time

import pytest
import time_gate

time_gate.BUDGET_SEC = 0.02


def burn():
    end = time.perf_counter() + 0.8
    while time.perf_counter() < end:
        pass


def test_unmarked_over_budget():
    burn()


@pytest.mark.slow
def test_marked_over_budget():
    burn()


def test_unmarked_within_budget():
    pass
"""


def _run_probe(tmp_path: Path, factor: str | None) -> str:
    repo = Path(__file__).resolve().parents[2]
    scratch = repo / "tests" / "integration" / f"_gate_probe_{tmp_path.name}.py"
    scratch.write_text(GATED_MODULE, encoding="utf-8")
    try:
        env = {key: value for key, value in os.environ.items() if not key.startswith("SCA_")}
        if factor is not None:
            env["SCA_TEST_TIME_FACTOR"] = factor
        done = subprocess.run(
            [sys.executable, "-m", "pytest", str(scratch), "-n", "0", "-q", "-p", "no:cacheprovider"],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
    finally:
        scratch.unlink(missing_ok=True)
    return done.stdout


@pytest.mark.slow
def test_the_conftest_hook_fails_an_unmarked_slow_test_and_spares_a_marked_one(tmp_path: Path) -> None:
    """Runs a real pytest on a scratch module under the repo conftest, with the budget shrunk in that process."""
    out = _run_probe(tmp_path, None)
    assert "1 failed, 2 passed" in out, out
    assert "test_unmarked_over_budget" in out and "over the" in out


@pytest.mark.slow
def test_the_env_factor_reaches_the_gate_despite_the_per_test_env_clearing(tmp_path: Path) -> None:
    out = _run_probe(tmp_path, "1000")
    assert "3 passed" in out, out
