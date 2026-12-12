"""Checks that the module length ratchet holds for the repo and flags each kind of regression."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

from check_module_length import (  # noqa: E402
    BASELINE,
    DEFAULT_ROOTS,
    compare,
    load,
    measure,
    tightened,
)


def _module(root: Path, name: str, lines: int) -> None:
    (root / name).write_text("X = 1\n" * lines, encoding="utf-8")


def test_repo_matches_the_baseline() -> None:
    problems = compare(measure([REPO_ROOT / r for r in DEFAULT_ROOTS], REPO_ROOT), load(BASELINE))
    assert problems == [], "\n".join(problems)


def test_a_new_long_module_is_flagged(tmp_path: Path) -> None:
    _module(tmp_path, "long.py", 11)
    _module(tmp_path, "short.py", 10)
    problems = compare(measure([tmp_path], tmp_path, limit=10), {}, limit=10)
    assert len(problems) == 1
    assert "long.py" in problems[0]


def test_cache_directories_are_skipped(tmp_path: Path) -> None:
    (tmp_path / "__pycache__").mkdir()
    _module(tmp_path / "__pycache__", "long.py", 11)
    assert measure([tmp_path], tmp_path, limit=10) == {}


def test_a_baselined_module_that_grows_is_flagged(tmp_path: Path) -> None:
    _module(tmp_path, "long.py", 12)
    measured = measure([tmp_path], tmp_path, limit=10)
    assert compare(measured, {"long.py": 12}, limit=10) == []
    assert compare(measured, {"long.py": 11}, limit=10) != []


def test_a_baseline_above_the_measured_length_is_flagged() -> None:
    assert compare({"m.py": 1100}, {"m.py": 1200}) != []
    assert compare({}, {"m.py": 1200}) != []


def test_update_lowers_but_never_adds_or_raises() -> None:
    baseline = {"a.py": 2000, "b.py": 1500, "gone.py": 3000}
    measured = {"a.py": 1800, "b.py": 1600, "new.py": 4000}
    assert tightened(measured, baseline) == {"a.py": 1800, "b.py": 1500}
