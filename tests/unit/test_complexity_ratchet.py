"""Checks that the complexity ratchet holds for the repo and flags each kind of regression."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

from check_complexity import (  # noqa: E402
    BASELINE,
    DEFAULT_ROOTS,
    compare,
    load,
    measure,
    tightened,
)

BRANCHY = "def f(x):\n" + "".join(f"    if x == {i}:\n        return {i}\n" for i in range(20)) + "    return -1\n"


@pytest.mark.slow
def test_repo_matches_the_baseline() -> None:
    problems = compare(measure([REPO_ROOT / r for r in DEFAULT_ROOTS], REPO_ROOT), load(BASELINE))
    assert problems == [], "\n".join(problems)


def test_a_new_complex_function_is_flagged(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text(BRANCHY, encoding="utf-8")
    problems = compare(measure([tmp_path], tmp_path), {})
    assert len(problems) == 1
    assert "m.py::f" in problems[0]


def test_a_baselined_function_that_grows_is_flagged(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text(BRANCHY, encoding="utf-8")
    measured = measure([tmp_path], tmp_path)
    assert compare(measured, {"m.py::f": measured["m.py::f"]}) == []
    assert compare(measured, {"m.py::f": measured["m.py::f"] - 1}) != []


def test_a_baseline_above_the_measured_score_is_flagged() -> None:
    assert compare({"m.py::f": 18}, {"m.py::f": 20}) != []
    assert compare({}, {"m.py::f": 20}) != []


def test_update_lowers_but_never_adds_or_raises() -> None:
    baseline = {"a.py::f": 20, "b.py::g": 18, "c.py::gone": 30}
    measured = {"a.py::f": 17, "b.py::g": 25, "d.py::new": 40}
    assert tightened(measured, baseline) == {"a.py::f": 17, "b.py::g": 18}
