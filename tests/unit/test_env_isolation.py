"""운영 셸에서 물려받은 환경변수가 시험 결과를 바꾸지 않는지 본다."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_agent_delegation_does_not_leak_into_tests() -> None:
    assert "AGENT_DELEGATION" not in os.environ


def test_golden_hash_tests_pass_under_a_foreign_agent_list() -> None:
    env = {**os.environ, "AGENT_DELEGATION": "lookup,analyst"}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-n0", "-p", "no:cacheprovider",
         "tests/unit/test_plan_intake.py", "-k", "TestSwitchOffIsUnchanged"],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stdout[-800:]
