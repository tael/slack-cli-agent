"""Guards the non-ASCII identifier baseline. The rule itself is in CLAUDE.md."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

from check_identifiers import (  # noqa: E402
    count_file,
    count_paths,
    diff_against_baseline,
    read_baseline,
)

MIGRATING_ROOT = "tests"


def test_repo_matches_the_baseline() -> None:
    counts = count_paths([REPO_ROOT / name for name in ("src", "tests", "tools")])
    problems = diff_against_baseline(counts, read_baseline())
    assert problems == [], "기준선 어긋남\n" + "\n".join(problems)


def test_src_and_tools_are_already_clean() -> None:
    counts = count_paths([REPO_ROOT / name for name in ("src", "tools")])
    assert counts == {}, f"src·tools 에 비ASCII 식별자가 남았다: {counts}"


def test_baseline_only_lists_the_migrating_root() -> None:
    outside = [name for name in read_baseline() if not name.startswith(f"{MIGRATING_ROOT}/")]
    assert outside == [], f"기준선에 {MIGRATING_ROOT}/ 밖 파일이 있다: {outside}"


def test_korean_function_name_is_counted(tmp_path: Path) -> None:
    target = tmp_path / "korean_def.py"
    target.write_text("def 돌린다() -> None:\n    pass\n", encoding="utf-8")
    assert count_file(target) == 1


def test_korean_local_and_its_uses_are_counted(tmp_path: Path) -> None:
    target = tmp_path / "korean_local.py"
    target.write_text("결과 = 1\nprint(결과)\n", encoding="utf-8")
    assert count_file(target) == 2


def test_korean_keyword_argument_is_counted(tmp_path: Path) -> None:
    target = tmp_path / "korean_kwarg.py"
    target.write_text("f(이름=1)\n", encoding="utf-8")
    assert count_file(target) == 1


def test_korean_import_alias_is_counted(tmp_path: Path) -> None:
    target = tmp_path / "korean_alias.py"
    target.write_text("import json as 제이슨\n", encoding="utf-8")
    assert count_file(target) == 1


def test_korean_string_is_not_counted(tmp_path: Path) -> None:
    target = tmp_path / "korean_string.py"
    target.write_text('MESSAGE = "요청을 처리하지 못했습니다."\n', encoding="utf-8")
    assert count_file(target) == 0


def test_a_file_above_its_baseline_is_reported() -> None:
    problems = diff_against_baseline({"tests/x.py": 3}, {"tests/x.py": 2})
    assert problems == ["tests/x.py: 3 non-ASCII identifiers, baseline allows 2"]


def test_a_file_below_its_baseline_is_reported() -> None:
    problems = diff_against_baseline({"tests/x.py": 1}, {"tests/x.py": 2})
    assert problems == ["tests/x.py: 1 non-ASCII identifiers, baseline still lists 2; lower it"]


def test_a_file_absent_from_the_baseline_must_be_clean() -> None:
    problems = diff_against_baseline({"tests/new.py": 1}, {})
    assert problems == ["tests/new.py: 1 non-ASCII identifiers, baseline allows 0"]
