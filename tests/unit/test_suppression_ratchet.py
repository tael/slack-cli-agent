"""Checks that the suppression ratchet holds for the repo and flags each kind of regression."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from repo_scan_cache import share_repo_scan

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

from check_suppressions import (  # noqa: E402
    BASELINE,
    DEFAULT_ROOTS,
    Counts,
    compare,
    load,
    measure,
    parse_comment,
    tightened,
)


def _write(root: Path, name: str, source: str) -> None:
    (root / name).write_text(source, encoding="utf-8")


@pytest.mark.slow
def test_repo_matches_the_baseline(monkeypatch: pytest.MonkeyPatch) -> None:
    share_repo_scan(monkeypatch)
    problems = compare(measure([REPO_ROOT / r for r in DEFAULT_ROOTS], REPO_ROOT), load(BASELINE))
    assert problems == [], "\n".join(problems)


def test_a_reason_after_the_code_counts_as_one() -> None:
    assert parse_comment("# noqa: BLE001 - the reply goes out without history") == [("noqa:BLE001", True)]
    assert parse_comment("# noqa: BLE001") == [("noqa:BLE001", False)]
    assert parse_comment("# noqa: BLE001 -") == [("noqa:BLE001", False)]


def test_every_code_of_one_directive_is_counted() -> None:
    assert parse_comment("# noqa: E402, F401 - re-exported on purpose") == [("noqa:E402", True), ("noqa:F401", True)]
    assert parse_comment("# type: ignore[method-assign, misc]") == [
        ("type-ignore:method-assign", False),
        ("type-ignore:misc", False),
    ]


def test_a_second_comment_is_the_reason_of_the_directive_before_it() -> None:
    assert parse_comment("# type: ignore[arg-type]  # the stub lacks the keyword") == [("type-ignore:arg-type", True)]


def test_a_bare_directive_is_counted_under_its_own_code() -> None:
    assert parse_comment("# noqa") == [("noqa:bare", False)]
    assert parse_comment("# type: ignore") == [("type-ignore:bare", False)]


def test_an_ordinary_comment_is_not_a_suppression() -> None:
    assert parse_comment("# the noqa marker is documented elsewhere") == []


def test_a_directive_inside_a_string_is_not_counted(tmp_path: Path) -> None:
    _write(tmp_path, "m.py", 'TEXT = "x = 1  # noqa: E501"\ny = 1  # noqa: E731 - kept as a lambda\n')
    assert measure([tmp_path], tmp_path) == {"m.py::noqa:E731": Counts(1, 0)}


def test_a_new_suppression_without_a_reason_is_flagged(tmp_path: Path) -> None:
    _write(tmp_path, "m.py", "x = 1  # noqa: E731\n")
    problems = compare(measure([tmp_path], tmp_path), {})
    assert len(problems) == 1 and "m.py" in problems[0] and "사유" in problems[0]


def test_a_new_suppression_with_a_reason_still_needs_the_baseline_raised(tmp_path: Path) -> None:
    _write(tmp_path, "m.py", "x = 1  # noqa: E731 - kept as a lambda\n")
    measured = measure([tmp_path], tmp_path)
    assert compare(measured, {}) != []
    assert compare(measured, {"m.py::noqa:E731": Counts(1, 0)}) == []


def test_a_baselined_suppression_that_grows_is_flagged(tmp_path: Path) -> None:
    _write(tmp_path, "m.py", "x = 1  # noqa: E731\ny = 1  # noqa: E731\n")
    measured = measure([tmp_path], tmp_path)
    assert compare(measured, {"m.py::noqa:E731": Counts(2, 2)}) == []
    assert compare(measured, {"m.py::noqa:E731": Counts(1, 1)}) != []


def test_a_reason_removed_from_a_baselined_suppression_is_flagged(tmp_path: Path) -> None:
    _write(tmp_path, "m.py", "x = 1  # noqa: E731\ny = 1  # noqa: E731 - kept as a lambda\n")
    measured = measure([tmp_path], tmp_path)
    assert compare(measured, {"m.py::noqa:E731": Counts(2, 0)}) != []
    assert compare(measured, {"m.py::noqa:E731": Counts(2, 1)}) == []


def test_a_baseline_above_the_measured_count_is_flagged() -> None:
    assert compare({"m.py::noqa:E731": Counts(1, 1)}, {"m.py::noqa:E731": Counts(3, 1)}) != []
    assert compare({}, {"m.py::noqa:E731": Counts(1, 1)}) != []


def test_update_lowers_but_never_adds_or_raises() -> None:
    baseline = {"a.py::noqa:E731": Counts(5, 4), "b.py::noqa:F401": Counts(2, 2), "gone.py::noqa:E402": Counts(1, 1)}
    measured = {
        "a.py::noqa:E731": Counts(3, 4),
        "b.py::noqa:F401": Counts(3, 0),
        "new.py::noqa:E501": Counts(9, 9),
    }
    assert tightened(measured, baseline) == {"a.py::noqa:E731": Counts(3, 4), "b.py::noqa:F401": Counts(2, 0)}


def test_a_word_that_only_starts_like_a_directive_is_not_one() -> None:
    assert parse_comment("# noqaable") == []
    assert parse_comment("# type: ignoreable") == []


def test_a_file_that_cannot_be_tokenized_is_flagged_not_skipped(tmp_path: Path) -> None:
    _write(tmp_path, "m.py", "x = 1  # noqa: E731 - kept as a lambda\ny = (\n")
    problems = compare(measure([tmp_path], tmp_path), {})
    assert len(problems) == 1 and "m.py" in problems[0]
