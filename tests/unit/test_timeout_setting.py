"""Checks that the per-test time cap is in effect for this run.

Removing `--timeout` from addopts or dropping pytest-timeout from the dev
extra brings back a hang that runs until the CI job limit, and a cancelled job
names no failing test at all. The cap's own behaviour belongs to
pytest-timeout; this only asserts the setting reaches the run
(docs/test-time-cap.md).
"""

from __future__ import annotations

import pytest

MAX_SEC = 120


def test_time_limit_is_applied_to_every_test(pytestconfig: pytest.Config) -> None:
    upper_bound = pytestconfig.getoption("timeout", default=None)
    assert upper_bound is not None, "시험 시간 상한이 설정되지 않았다"
    assert 0 < upper_bound <= MAX_SEC, upper_bound
