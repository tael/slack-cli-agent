"""Checks that the test-wait ratchet holds for the repo and flags each kind of regression."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from repo_scan_cache import share_repo_scan

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

from check_test_waits import (  # noqa: E402 - tools dir is put on sys.path above
    BASELINE,
    DEFAULT_ROOTS,
    RULE_POLL,
    RULE_SLEEP,
    RULE_SUBPROCESS,
    compare,
    load,
    measure,
    tightened,
)

SLEEPS = (
    "import time\nfrom time import sleep\nimport asyncio\n\n\n"
    "def f():\n    time.sleep(1)\n    sleep(0.5)\n    time.sleep(0)\n\n\n"
    "async def g():\n    await asyncio.sleep(2)\n"
)
POLL = "import time\n\n\ndef f(ready):\n    while not ready():\n        time.sleep(0.1)\n"
RUNS = (
    "import subprocess\n\n\ndef f(cmd):\n"
    "    subprocess.run(cmd)\n"
    "    subprocess.check_output(cmd, timeout=5)\n"
    "    subprocess.call(cmd)\n"
    "    subprocess.Popen(cmd)\n"
)


def _measure(tmp_path: Path, source: str) -> dict[str, dict[str, int]]:
    (tmp_path / "test_m.py").write_text(source, encoding="utf-8")
    return measure([tmp_path], tmp_path)


@pytest.mark.slow
def test_repo_matches_the_baseline(monkeypatch: pytest.MonkeyPatch) -> None:
    share_repo_scan(monkeypatch)
    problems = compare(measure([REPO_ROOT / r for r in DEFAULT_ROOTS], REPO_ROOT), load(BASELINE))
    assert problems == [], "\n".join(problems)


def test_real_sleeps_are_counted_but_a_zero_delay_is_not(tmp_path: Path) -> None:
    assert _measure(tmp_path, SLEEPS)[RULE_SLEEP] == {"test_m.py": 3}


def test_a_loop_that_sleeps_is_one_poll_and_its_sleep_is_not_counted_again(tmp_path: Path) -> None:
    measured = _measure(tmp_path, POLL)
    assert measured[RULE_POLL] == {"test_m.py": 1}
    assert measured[RULE_SLEEP] == {}


def test_only_blocking_subprocess_calls_without_a_timeout_are_counted(tmp_path: Path) -> None:
    assert _measure(tmp_path, RUNS)[RULE_SUBPROCESS] == {"test_m.py": 2}


def test_a_new_wait_in_a_file_is_flagged(tmp_path: Path) -> None:
    measured = _measure(tmp_path, SLEEPS)
    assert compare(measured, {}) != []
    assert compare(measured, {RULE_SLEEP: {"test_m.py": 3}}) == []
    assert compare(measured, {RULE_SLEEP: {"test_m.py": 2}}) != []


def test_a_baseline_above_the_measured_count_is_flagged() -> None:
    assert compare({RULE_SLEEP: {"a.py": 1}}, {RULE_SLEEP: {"a.py": 2}}) != []
    assert compare({}, {RULE_POLL: {"a.py": 1}}) != []


def test_update_lowers_but_never_adds_or_raises() -> None:
    baseline = {RULE_SLEEP: {"a.py": 4, "b.py": 2, "c.py": 1}}
    measured = {RULE_SLEEP: {"a.py": 3, "b.py": 5, "d.py": 1}}
    assert tightened(measured, baseline) == {RULE_SLEEP: {"a.py": 3, "b.py": 2}, RULE_POLL: {}, RULE_SUBPROCESS: {}}
