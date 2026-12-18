"""Checks that the broad except ratchet holds for the repo and flags each kind of regression."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

from check_broad_except import (  # noqa: E402
    BASELINE,
    DEFAULT_ROOTS,
    compare,
    count_file,
    load,
    measure,
    tightened,
)


def _module(tmp_path: Path, source: str) -> Path:
    path = tmp_path / "module.py"
    path.write_text(source, encoding="utf-8")
    return path


def test_repo_matches_the_baseline() -> None:
    problems = compare(measure([REPO_ROOT / r for r in DEFAULT_ROOTS], REPO_ROOT), load(BASELINE))
    assert problems == [], "\n".join(problems)


def test_each_broad_form_is_counted_and_narrow_ones_are_not(tmp_path: Path) -> None:
    source = (
        "try:\n    pass\nexcept Exception:\n    pass\n"
        "try:\n    pass\nexcept BaseException:\n    pass\n"
        "try:\n    pass\nexcept:\n    pass\n"
        "try:\n    pass\nexcept (OSError, Exception):\n    pass\n"
        "try:\n    pass\nexcept (OSError, ValueError):\n    pass\n"
    )
    assert count_file(_module(tmp_path, source)) == 4


def test_a_rise_and_a_new_file_are_flagged() -> None:
    assert compare({"a.py": 3}, {"a.py": 2})
    assert compare({"new.py": 1}, {})
    assert compare({"a.py": 2}, {"a.py": 2}) == []


def test_a_stale_baseline_asks_for_update() -> None:
    assert compare({"a.py": 1}, {"a.py": 2})


def test_update_only_lowers() -> None:
    assert tightened({"a.py": 1, "b.py": 5, "new.py": 1}, {"a.py": 2, "b.py": 3, "gone.py": 4}) == {
        "a.py": 1,
        "b.py": 3,
    }
