"""Time budget for tests that are not marked slow.

A test that needs more than the budget is an integration-level test and carries
`@pytest.mark.slow`; the default local run deselects those, so an unmarked slow test
quietly lengthens every run. The gate fails such a test under its own name.

Only the call phase is measured. Setup and teardown include fixture work shared by
many tests and fluctuate with machine load, which would make the gate flaky without
pointing at the test that is slow.

The budget stretches with the load the machine is under: `SCA_TEST_TIME_FACTOR`
sets a floor for the multiplier (CI sets it for its shared runners) and the
one-minute load average per CPU raises it further, so a busy developer machine does
not fail tests that are fast when it is idle.

Wall time also grows when the parallel workers outnumber the CPUs or the runner stalls,
which no multiplier predicts. A call that is over the wall limit is still failed only when
it also used at least `CPU_SHARE` of the limit in CPU time (own plus children), so a test
that merely waited for a CPU passes while one that computes or spawns heavy work does not.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

BUDGET_SEC = 1.0
FACTOR_ENV = "SCA_TEST_TIME_FACTOR"
#: Read at import, which is before the autouse fixture in conftest.py clears every SCA_ variable
#: for the test; the call phase is judged while that fixture is still active.
ENV_FACTOR = os.environ.get(FACTOR_ENV, "1")
CPU_SHARE = 0.5
EXEMPT_MARKERS = frozenset({"slow", "integration", "real_cli"})


def multiplier(env: Mapping[str, str], load_avg_1min: float, cpu_count: int) -> float:
    """Budget multiplier: the env floor, raised by load per CPU, never below 1."""
    try:
        floor = float(env.get(FACTOR_ENV, "1"))
    except ValueError:
        floor = 1.0
    return max(1.0, floor, load_avg_1min / max(cpu_count, 1))


def current_multiplier() -> float:
    try:
        load = os.getloadavg()[0]
    except OSError:
        load = 0.0
    return multiplier({FACTOR_ENV: ENV_FACTOR}, load, os.cpu_count() or 1)


def cpu_seconds() -> float:
    """CPU time of this process and its reaped children."""
    t = os.times()
    return t.user + t.system + t.children_user + t.children_system


def over_budget(
    call_sec: float, marker_names: set[str], factor: float, cpu_sec: float | None = None
) -> str | None:
    """Failure text when an unmarked test's call phase exceeded the budget, else None.

    `cpu_sec` is the CPU time of the call; None means unmeasured and the wall time decides alone.
    """
    if EXEMPT_MARKERS & marker_names:
        return None
    limit = BUDGET_SEC * factor
    if call_sec <= limit:
        return None
    if cpu_sec is not None and cpu_sec < limit * CPU_SHARE:
        return None
    return (
        f"test call took {call_sec:.2f}s, over the {limit:.2f}s budget for tests not marked slow "
        f"(budget {BUDGET_SEC:.1f}s x load factor {factor:.2f}). Make it faster (fake the clock, "
        "build shared state once per module, avoid starting processes) or, when it is "
        "integration-level by nature, mark it @pytest.mark.slow."
    )
