"""Checks that Korea time has one definition and that the checker finds a second one."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

from check_kst import DEFAULT_ROOTS, offenders  # noqa: E402


def test_repo_defines_korea_time_once() -> None:
    found = offenders([REPO_ROOT / r for r in DEFAULT_ROOTS], REPO_ROOT)
    assert found == [], "\n".join(found)


@pytest.mark.parametrize(
    "line",
    [
        "KST = timezone(timedelta(hours=9))",
        "KST = timezone(timedelta(hours=+9), 'KST')",
        "KST = dt.timezone(dt.timedelta(hours=9))",
        'KST = ZoneInfo("Asia/Seoul")',
    ],
)
def test_a_second_definition_is_flagged(tmp_path: Path, line: str) -> None:
    (tmp_path / "m.py").write_text(line + "\n", encoding="utf-8")
    assert len(offenders([tmp_path], tmp_path, frozenset())) == 1


def test_an_offset_comparison_is_not_a_definition(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text("assert offset == timedelta(hours=9)\n", encoding="utf-8")
    assert offenders([tmp_path], tmp_path, frozenset()) == []


def test_an_allowed_file_is_skipped(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text("KST = timezone(timedelta(hours=9))\n", encoding="utf-8")
    assert offenders([tmp_path], tmp_path, frozenset({"m.py"})) == []
