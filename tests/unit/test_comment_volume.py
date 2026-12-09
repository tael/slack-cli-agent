"""Reports how much of a file is comment, so the convention's "as few as possible" has a number.

Advisory only: there is no threshold and the command always leaves with 0. A gate
here would be wrong, since the convention keeps the comments that carry an external
constraint and no count can tell those from the ones it drops.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

from comment_volume import FileVolume, measure_file, measure_paths  # noqa: E402


def _write(tmp_path: Path, name: str, body: str) -> Path:
    target = tmp_path / name
    target.write_text(body, encoding="utf-8")
    return target


def test_a_file_with_no_comment_reports_zero(tmp_path: Path) -> None:
    volume = measure_file(_write(tmp_path, "plain.py", "value = 1\nother = 2\n"))
    assert (volume.comment_lines, volume.docstring_lines, volume.code_lines) == (0, 0, 2)


def test_a_standalone_comment_counts_as_a_comment_line(tmp_path: Path) -> None:
    volume = measure_file(_write(tmp_path, "c.py", "# why\nvalue = 1\n"))
    assert (volume.comment_lines, volume.code_lines) == (1, 1)


def test_a_trailing_comment_counts_but_its_line_is_still_code(tmp_path: Path) -> None:
    volume = measure_file(_write(tmp_path, "t.py", "value = 1  # why\n"))
    assert (volume.comment_lines, volume.code_lines) == (1, 1)


def test_a_docstring_counts_by_its_own_lines(tmp_path: Path) -> None:
    volume = measure_file(_write(tmp_path, "d.py", '"""One.\n\nTwo.\n"""\nvalue = 1\n'))
    assert (volume.docstring_lines, volume.code_lines) == (4, 1)


def test_a_blank_line_is_neither(tmp_path: Path) -> None:
    volume = measure_file(_write(tmp_path, "b.py", "value = 1\n\n\nother = 2\n"))
    assert volume.code_lines == 2


def test_the_share_is_comment_and_docstring_over_the_whole(tmp_path: Path) -> None:
    volume = measure_file(_write(tmp_path, "s.py", "# a\n# b\nvalue = 1\nother = 2\n"))
    assert volume.share == 0.5


def test_a_file_of_only_comments_has_a_share_of_one(tmp_path: Path) -> None:
    volume = measure_file(_write(tmp_path, "only.py", "# a\n# b\n"))
    assert volume.share == 1.0


def test_an_empty_file_has_no_share_rather_than_a_division_error(tmp_path: Path) -> None:
    assert measure_file(_write(tmp_path, "empty.py", "")).share == 0.0


def test_a_file_that_does_not_parse_is_reported_rather_than_dropped(tmp_path: Path) -> None:
    volume = measure_file(_write(tmp_path, "broken.py", "def (\n"))
    assert volume.unreadable and volume.code_lines == 0


def test_measure_paths_walks_a_directory_and_skips_other_suffixes(tmp_path: Path) -> None:
    _write(tmp_path, "a.py", "# a\nvalue = 1\n")
    _write(tmp_path, "b.sh", "# not python\n")
    volumes = measure_paths([tmp_path])
    assert [v.path.name for v in volumes] == ["a.py"]


def test_the_repo_total_is_reportable(tmp_path: Path) -> None:
    volumes = measure_paths([REPO_ROOT / "tools"])
    assert volumes and all(isinstance(v, FileVolume) for v in volumes)
    assert sum(v.code_lines for v in volumes) > 0
