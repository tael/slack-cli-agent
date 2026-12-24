from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import time_gate

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_agent_delegation_does_not_leak_into_tests() -> None:
    assert "AGENT_DELEGATION" not in os.environ


@pytest.mark.slow
def test_golden_hash_tests_pass_under_a_foreign_agent_list() -> None:
    # The first test of a fresh process also pays for the imports, and conftest clears the
    # runner's own time factor before this test runs.
    env = {**os.environ, "AGENT_DELEGATION": "lookup,analyst", time_gate.FACTOR_ENV: "20"}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-n0", "-p", "no:cacheprovider",
         "tests/unit/test_instruction_bytes.py"],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stdout[-800:]
