"""Checks that the argument-count and function-level import ratchets hold for the repo and flag each regression."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

from check_args_and_imports import (  # noqa: E402 - tools dir is put on sys.path above
    BASELINE,
    DEFAULT_ROOTS,
    RULE_ARGS,
    RULE_IMPORTS,
    compare,
    load,
    measure,
    tightened,
)

WIDE = "class C:\n    def m(self, a, b, c, d, e, f):\n        pass\n\n\ndef g(a, b, c, d, e, f, h):\n    pass\n"
LAZY = "def f():\n    import os\n    from sys import path\n    return os, path\n"


@pytest.mark.slow
def test_repo_matches_the_baseline() -> None:
    problems = compare(measure([REPO_ROOT / r for r in DEFAULT_ROOTS], REPO_ROOT), load(BASELINE))
    assert problems == [], "\n".join(problems)


def test_wide_functions_are_keyed_by_qualified_name_with_their_count(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text(WIDE, encoding="utf-8")
    assert measure([tmp_path], tmp_path)[RULE_ARGS] == {"m.py::C.m": 6, "m.py::g": 7}


def test_a_new_wide_function_is_flagged(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text(WIDE, encoding="utf-8")
    problems = compare(measure([tmp_path], tmp_path), {})
    assert any("m.py::g" in p for p in problems)


def test_a_baselined_function_that_gains_an_argument_is_flagged(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text(WIDE, encoding="utf-8")
    measured = measure([tmp_path], tmp_path)
    exact = {RULE_ARGS: {"m.py::C.m": 6, "m.py::g": 7}}
    assert compare(measured, exact) == []
    assert compare(measured, {RULE_ARGS: {"m.py::C.m": 6, "m.py::g": 6}}) != []


def test_new_function_level_imports_are_flagged_per_file(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text(LAZY, encoding="utf-8")
    measured = measure([tmp_path], tmp_path)
    assert measured[RULE_IMPORTS] == {"m.py": 2}
    assert compare(measured, {}) != []
    assert compare(measured, {RULE_IMPORTS: {"m.py": 2}}) == []
    assert compare(measured, {RULE_IMPORTS: {"m.py": 1}}) != []


def test_a_baseline_above_the_measured_value_is_flagged() -> None:
    assert compare({RULE_ARGS: {"m.py::g": 6}}, {RULE_ARGS: {"m.py::g": 7}}) != []
    assert compare({}, {RULE_IMPORTS: {"m.py": 1}}) != []


def test_update_lowers_but_never_adds_or_raises() -> None:
    baseline = {RULE_ARGS: {"a.py::f": 9, "b.py::g": 7, "c.py::gone": 8}, RULE_IMPORTS: {"a.py": 3}}
    measured = {RULE_ARGS: {"a.py::f": 6, "b.py::g": 9, "d.py::new": 8}, RULE_IMPORTS: {"a.py": 5, "e.py": 1}}
    assert tightened(measured, baseline) == {RULE_ARGS: {"a.py::f": 6, "b.py::g": 7}, RULE_IMPORTS: {"a.py": 3}}
