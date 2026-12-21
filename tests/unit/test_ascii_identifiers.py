"""Guards against non-ASCII identifiers. The rule itself is in docs/coding-rules.md."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from repo_scan_cache import share_repo_scan, tracked_paths

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

from check_identifiers import count_file, count_paths, display_name  # noqa: E402


@pytest.mark.slow
def test_the_repo_has_no_non_ascii_identifiers(monkeypatch: pytest.MonkeyPatch) -> None:
    share_repo_scan(monkeypatch)
    roots = [REPO_ROOT / name for name in ("src", "tests", "tools")]
    tracked = tracked_paths()
    targets = roots if tracked is None else [p for p in tracked if any(p.is_relative_to(r) for r in roots)]
    counts = count_paths(targets)
    assert counts == {}, f"비ASCII 식별자가 남았다: {counts}"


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


def test_korean_import_module_name_is_counted(tmp_path: Path) -> None:
    target = tmp_path / "korean_module.py"
    target.write_text("import 패키지.모듈 as m\n", encoding="utf-8")
    assert count_file(target) == 1


def test_korean_from_import_module_name_is_counted(tmp_path: Path) -> None:
    target = tmp_path / "korean_from.py"
    target.write_text("from 패키지 import name\n", encoding="utf-8")
    assert count_file(target) == 1


def test_korean_file_name_is_counted(tmp_path: Path) -> None:
    target = tmp_path / "모듈.py"
    target.write_text("x = 1\n", encoding="utf-8")
    assert count_file(target) == 1


def test_korean_directory_name_is_counted(tmp_path: Path) -> None:
    directory = tmp_path / "묶음"
    directory.mkdir()
    target = directory / "mod.py"
    target.write_text("x = 1\n", encoding="utf-8")
    assert count_file(target) == 1


def test_korean_match_capture_is_counted(tmp_path: Path) -> None:
    target = tmp_path / "korean_match.py"
    target.write_text("match x:\n    case int() as 이름:\n        pass\n", encoding="utf-8")
    assert count_file(target) == 1


@pytest.mark.skipif(sys.version_info < (3, 12), reason="PEP 695 type parameters do not parse before 3.12")
def test_korean_type_parameter_is_counted(tmp_path: Path) -> None:
    target = tmp_path / "korean_typevar.py"
    target.write_text("def f[타입](a: 타입) -> 타입:\n    return a\n", encoding="utf-8")
    assert count_file(target) >= 1


def test_a_byte_order_mark_does_not_stop_the_count(tmp_path: Path) -> None:
    target = tmp_path / "bom.py"
    target.write_text("\ufeff결과 = 1\n", encoding="utf-8")
    assert count_file(target) == 1


def test_a_path_outside_the_repo_is_shown_as_is(tmp_path: Path) -> None:
    target = tmp_path / "outside.py"
    target.write_text("x = 1\n", encoding="utf-8")
    assert display_name(target) == str(target)


def test_korean_class_pattern_attribute_is_counted(tmp_path: Path) -> None:
    """A class pattern keeps its keyword names in kwd_attrs, not in ast.keyword."""
    target = tmp_path / "korean_match_class.py"
    target.write_text("match x:\n    case Point(가로=1):\n        pass\n", encoding="utf-8")
    assert count_file(target) == 1


def test_a_korean_stub_file_is_counted(tmp_path: Path) -> None:
    target = tmp_path / "모듈.pyi"
    target.write_text("x: int\n", encoding="utf-8")
    assert count_paths([target]) != {}


def test_a_korean_shell_file_name_is_counted(tmp_path: Path) -> None:
    """A file name is a name whatever the suffix, and nothing else reads these."""
    target = tmp_path / "등록.sh"
    target.write_text("echo ok\n", encoding="utf-8")
    assert count_paths([target]) != {}


def test_a_skip_name_above_the_target_does_not_turn_the_check_off(tmp_path: Path) -> None:
    """The skip list is for directories inside the target, not for its own path."""
    inside = tmp_path / ".venv" / "proj"
    inside.mkdir(parents=True)
    (inside / "mod.py").write_text("결과 = 1\n", encoding="utf-8")
    assert count_paths([inside]) != {}


def test_default_targets_reach_a_tracked_file_outside_the_roots() -> None:
    from check_identifiers import default_targets, iter_files, tracked_files

    if tracked_files() is None:
        pytest.skip("추적 파일 목록이 없는 export 에서는 루트 목록으로 되돌아간다")

    covered = {path.resolve() for path in iter_files(default_targets())}
    assert (REPO_ROOT / ".beads/hooks/pre-commit").resolve() in covered


def test_a_korean_document_name_is_not_counted(tmp_path: Path) -> None:
    """docs/ is prose, named in Korean on purpose. The rule is about code."""
    target = tmp_path / "설계.md"
    target.write_text("# 설계\n", encoding="utf-8")
    assert count_paths([target]) == {}


def test_a_file_that_cannot_be_parsed_is_reported_not_raised(tmp_path: Path) -> None:
    """A traceback ends the sweep, leaving every later file unread."""
    target = tmp_path / "broken.py"
    target.write_text("def f(:\n", encoding="utf-8")
    assert count_paths([target]) == {str(target): 1}


def test_a_vendored_hook_copy_is_checked_for_non_ascii_identifiers(tmp_path: Path) -> None:
    target = tmp_path / "hook.py.asset"
    target.write_text("변수 = 1\n", encoding="utf-8")
    assert count_paths([target]) != {}
