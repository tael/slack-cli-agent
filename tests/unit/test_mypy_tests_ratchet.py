"""Checks the per-file type error ratchet flags each kind of regression, without running mypy."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

_spec = importlib.util.spec_from_file_location("check_mypy_tests", REPO_ROOT / "tools" / "check_mypy_tests.py")
assert _spec is not None and _spec.loader is not None
_tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_tool)
compare, load, parse, save, tightened = _tool.compare, _tool.load, _tool.parse, _tool.save, _tool.tightened

OUTPUT = [
    "tests/unit/test_a.py:10: error: bad  [arg-type]",
    "tests/unit/test_a.py:12:5: error: bad  [attr-defined]",
    "tests/unit/test_a.py:12: note: see docs",
    "tests/unit/test_b.py: error: Source file found twice under different module names",
    "Found 3 errors in 2 files (checked 5 source files)",
]


def test_parse_counts_error_lines_per_file_and_skips_notes() -> None:
    counts, fatal = parse(OUTPUT)
    assert counts == {"tests/unit/test_a.py": 2, "tests/unit/test_b.py": 1}
    assert fatal == []


def test_parse_reports_a_run_that_stopped_early() -> None:
    _, fatal = parse(["error: Cannot find config", "Found 1 error in 1 file (errors prevented further checking)"])
    assert len(fatal) == 2


def test_a_count_above_the_baseline_fails() -> None:
    assert compare({"tests/x.py": 3}, {"tests/x.py": 2}) != []


def test_a_count_below_the_baseline_fails_until_it_is_lowered() -> None:
    assert compare({"tests/x.py": 1}, {"tests/x.py": 2}) != []
    assert compare({}, {"tests/x.py": 2}) != []


def test_a_count_equal_to_the_baseline_passes() -> None:
    assert compare({"tests/x.py": 2}, {"tests/x.py": 2}) == []


def test_a_file_missing_from_the_baseline_must_have_no_errors() -> None:
    assert compare({"tests/new.py": 1}, {}) != []
    assert compare({}, {}) == []


def test_any_error_under_src_fails() -> None:
    assert compare({"src/slack_cli_agent/a.py": 1}, {"src/slack_cli_agent/a.py": 1}) != []


def test_tightening_lowers_and_drops_but_never_adds_or_raises() -> None:
    lowered = tightened({"a.py": 1, "b.py": 5, "new.py": 2}, {"a.py": 3, "b.py": 4, "gone.py": 2})
    assert lowered == {"a.py": 1, "b.py": 4}


def test_the_baseline_round_trips_sorted(tmp_path: Path) -> None:
    path = tmp_path / "baseline.json"
    save(path, {"tests/b.py": 1, "tests/a.py": 2})
    assert list(json.loads(path.read_text(encoding="utf-8"))) == ["tests/a.py", "tests/b.py"]
    assert load(path) == {"tests/a.py": 2, "tests/b.py": 1}
    assert load(tmp_path / "missing.json") == {}
