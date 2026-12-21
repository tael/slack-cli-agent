"""Checks that the comment-convention checker catches violations. The convention itself is in docs/coding-rules.md."""

from __future__ import annotations

import sys
import unicodedata
from pathlib import Path

import pytest
from repo_scan_cache import share_repo_scan

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

from check_comments import (  # noqa: E402
    check_block_comment_file,
    check_file,
    check_hash_comment_file,
    check_paths,
    default_targets,
)


def _kinds(path: Path) -> list[str]:
    return [v.kind for v in check_file(path)]


@pytest.mark.slow
def test_repo_has_no_comment_violations(monkeypatch: pytest.MonkeyPatch) -> None:
    share_repo_scan(monkeypatch)
    violations = check_paths(default_targets())
    detail = "\n".join(v.format(REPO_ROOT) for v in violations)
    assert violations == [], f"주석 규약 위반 {len(violations)}\n{detail}"


def test_date_comment_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "dated.py"
    target.write_text("# fixed on 2026-11-07\nX = 1\n", encoding="utf-8")
    assert any("date" in kind for kind in _kinds(target))


def test_korean_date_comment_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "korean_date.py"
    target.write_text("# 11월 7일 지시\nX = 1\n", encoding="utf-8")
    assert any("date" in kind for kind in _kinds(target))


def test_ticket_id_comment_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "ticket.py"
    target.write_text("# retry guard (sca-abc)\nX = 1\n", encoding="utf-8")
    assert any("ticket" in kind for kind in _kinds(target))


def test_review_marker_comment_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "review.py"
    target.write_text("# narrowed here (A9 review)\nX = 1\n", encoding="utf-8")
    assert any("ticket" in kind for kind in _kinds(target))


def test_divider_comment_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "divider.py"
    target.write_text("# --------\nX = 1\n", encoding="utf-8")
    assert any("divider" in kind for kind in _kinds(target))


def test_empty_comment_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "empty.py"
    target.write_text("#\nX = 1\n", encoding="utf-8")
    assert any("empty" in kind for kind in _kinds(target))


def test_measurement_comment_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "measured.py"
    target.write_text("# 실측 평균 12회 재시도\nX = 1\n", encoding="utf-8")
    kinds = _kinds(target)
    assert any("measure" in kind for kind in kinds)


def test_foreign_source_line_reference_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "srcline.py"
    target.write_text("# same as bot.py:88 in the original\nX = 1\n", encoding="utf-8")
    assert any("srcline" in kind for kind in _kinds(target))


def test_docstring_is_checked_too(tmp_path: Path) -> None:
    target = tmp_path / "docstringy.py"
    target.write_text('"""Rewritten on 2026-11-07."""\n', encoding="utf-8")
    assert any(kind.startswith("doc/") for kind in _kinds(target))


def test_tool_pragma_comments_are_exempt(tmp_path: Path) -> None:
    target = tmp_path / "pragmas.py"
    target.write_text(
        "#!/usr/bin/env python3\n"
        "X = 1  # noqa: E501 2026-11-07\n"
        "Y = 2  # type: ignore[assignment] 3 of them\n"
        "Z = 3  # pragma: no cover measured\n",
        encoding="utf-8",
    )
    assert _kinds(target) == []


def test_korean_comment_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "korean_comment.py"
    target.write_text("# 재시도 상한\nX = 1\n", encoding="utf-8")
    assert _kinds(target) == ["cmt/hangul"]


def test_korean_docstring_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "korean_doc.py"
    target.write_text('"""재시도 상한."""\n', encoding="utf-8")
    assert _kinds(target) == ["doc/hangul"]


def test_korean_attribute_docstring_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "korean_attr_doc.py"
    target.write_text('X = 1\n"""재시도 상한."""\n', encoding="utf-8")
    assert _kinds(target) == ["doc/hangul"]


def test_korean_after_a_tool_pragma_is_still_flagged(tmp_path: Path) -> None:
    target = tmp_path / "korean_after_pragma.py"
    target.write_text("X = 1  # noqa: E501 재시도 상한\n", encoding="utf-8")
    assert _kinds(target) == ["cmt/hangul"]


def test_korean_string_literal_is_not_flagged(tmp_path: Path) -> None:
    target = tmp_path / "korean_string.py"
    target.write_text('MESSAGE = "요청을 처리하지 못했습니다."\n', encoding="utf-8")
    assert _kinds(target) == []


def test_clean_file_has_no_violations(tmp_path: Path) -> None:
    target = tmp_path / "clean.py"
    target.write_text(
        '"""Slack rejects payloads above the documented block limit."""\n'
        "MAX_BLOCKS = 50\n",
        encoding="utf-8",
    )
    assert _kinds(target) == []


def test_korean_shell_comment_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "script.sh"
    target.write_text("#!/bin/bash\n# 표식을 먼저 지운다\nrm -f mark\n", encoding="utf-8")
    assert [v.kind for v in check_hash_comment_file(target)] == ["cmt/hangul"]


def test_korean_shell_output_text_is_not_flagged(tmp_path: Path) -> None:
    target = tmp_path / "echoing.sh"
    target.write_text('#!/bin/bash\necho "상태 디렉터리가 없다"\n', encoding="utf-8")
    assert check_hash_comment_file(target) == []


def test_korean_inside_a_heredoc_is_not_flagged(tmp_path: Path) -> None:
    target = tmp_path / "heredoc.sh"
    target.write_text(
        "#!/bin/bash\ncat > out.md <<EOF\n# 정체\n나는 봇이다\nEOF\necho done\n",
        encoding="utf-8",
    )
    assert check_hash_comment_file(target) == []


def test_a_comment_after_the_heredoc_is_flagged_again(tmp_path: Path) -> None:
    target = tmp_path / "after_heredoc.sh"
    target.write_text(
        "#!/bin/bash\ncat > out.md <<'EOF'\n# 정체\nEOF\n# 표식을 지운다\n",
        encoding="utf-8",
    )
    assert [v.lineno for v in check_hash_comment_file(target)] == [5]


def test_korean_gitignore_comment_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / ".gitignore"
    target.write_text("# 상태와 산출물\nstate/\n", encoding="utf-8")
    assert [v.kind for v in check_hash_comment_file(target)] == ["cmt/hangul"]


def test_shell_comments_are_only_checked_for_korean(tmp_path: Path) -> None:
    target = tmp_path / "dated.sh"
    target.write_text("#!/bin/bash\n# fixed on 2026-11-07\n# --------\n#\n", encoding="utf-8")
    assert check_hash_comment_file(target) == []


def test_korean_jamo_comment_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "jamo.py"
    target.write_text("# ㅇㅇ 로 승인한다\nX = 1\n", encoding="utf-8")
    assert _kinds(target) == ["cmt/hangul"]


NOT_A_HEREDOC = {
    "shift_with_spaces": "x=$((1 << n))",
    "shift_without_spaces": "x=$((1<<n))",
    "here_string": 'read a <<< "$v"',
    "operator_inside_a_string": 'echo "<<EOF"',
    "operator_inside_a_comment": "x=1  # <<EOF",
}


@pytest.mark.parametrize("line", NOT_A_HEREDOC.values(), ids=list(NOT_A_HEREDOC))
def test_these_do_not_turn_the_shell_check_off(tmp_path: Path, line: str) -> None:
    target = tmp_path / "notheredoc.sh"
    target.write_text(f"#!/bin/bash\n{line}\n# 표식을 지운다\n", encoding="utf-8")
    assert [v.lineno for v in check_hash_comment_file(target)] == [3]


def test_a_dashed_heredoc_terminator_ends_where_it_really_ends(tmp_path: Path) -> None:
    target = tmp_path / "dashed.sh"
    target.write_text("#!/bin/bash\ncat <<END-X\n# 정체\nEND-X\n# 표식을 지운다\n", encoding="utf-8")
    assert [v.lineno for v in check_hash_comment_file(target)] == [5]


def test_a_quoted_heredoc_terminator_with_a_space_ends_too(tmp_path: Path) -> None:
    target = tmp_path / "spaced.sh"
    target.write_text('#!/bin/bash\ncat <<"A B"\n# 정체\nA B\n# 표식을 지운다\n', encoding="utf-8")
    assert [v.lineno for v in check_hash_comment_file(target)] == [5]


def test_a_decomposed_syllable_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "nfd.py"
    body = unicodedata.normalize("NFD", "# 재시도 상한")
    target.write_text(f"{body}\nX = 1\n", encoding="utf-8")
    assert _kinds(target) == ["cmt/hangul"]


def test_a_halfwidth_jamo_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "halfwidth.py"
    target.write_text("# \uffb1\uffb1 로 승인한다\nX = 1\n", encoding="utf-8")
    assert _kinds(target) == ["cmt/hangul"]


def test_a_byte_order_mark_does_not_hide_a_comment(tmp_path: Path) -> None:
    target = tmp_path / "bom.sh"
    target.write_text("\ufeff# 표식을 지운다\n", encoding="utf-8")
    assert [v.kind for v in check_hash_comment_file(target)] == ["cmt/hangul"]


LINE_END_COMMENT = {
    "shell": ("tail.sh", 'echo hi  # 한글'),
    "toml": ("tail.toml", "a = 1  # 한글"),
    "yaml": ("tail.yml", "a: b  # 한글"),
}


@pytest.mark.parametrize("name,line", LINE_END_COMMENT.values(), ids=list(LINE_END_COMMENT))
def test_a_line_end_hash_comment_is_flagged(tmp_path: Path, name: str, line: str) -> None:
    target = tmp_path / name
    target.write_text(f"{line}\n", encoding="utf-8")
    assert [v.kind for v in check_hash_comment_file(target)] == ["cmt/hangul"]


def test_a_hash_inside_a_shell_string_is_not_a_comment(tmp_path: Path) -> None:
    target = tmp_path / "quoted.sh"
    target.write_text('#!/bin/bash\necho "색 #한글"\n', encoding="utf-8")
    assert check_hash_comment_file(target) == []


def test_a_semicolon_comment_is_flagged_in_an_ini_file(tmp_path: Path) -> None:
    target = tmp_path / "setup.cfg"
    target.write_text("; 한글 설명\n[section]\n", encoding="utf-8")
    assert [v.kind for v in check_hash_comment_file(target)] == ["cmt/hangul"]


def test_a_line_end_slash_comment_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "tail.js"
    target.write_text("var x = 1;  // 한글\n", encoding="utf-8")
    assert [v.kind for v in check_block_comment_file(target)] == ["cmt/hangul"]


def test_a_slash_inside_a_template_literal_is_not_a_comment(tmp_path: Path) -> None:
    target = tmp_path / "template.js"
    target.write_text("const s = `\n// 한글 줄\n`;\n", encoding="utf-8")
    assert check_block_comment_file(target) == []


def test_a_comment_after_a_template_literal_is_flagged_again(tmp_path: Path) -> None:
    target = tmp_path / "after_template.js"
    target.write_text("const s = `\nx\n`;\n// 한글 주석\n", encoding="utf-8")
    assert [v.lineno for v in check_block_comment_file(target)] == [4]


ENGLISH_PROSE = (
    "# the unit of measurement",
    "# bind 127.0.0.1:80",
    "# object storage (S3)",
    "# codec (H264)",
    "# paper size (A4).",
    "# see bot.py for why",
)


@pytest.mark.parametrize("comment", ENGLISH_PROSE)
def test_ordinary_english_prose_is_not_flagged(tmp_path: Path, comment: str) -> None:
    target = tmp_path / "prose.py"
    target.write_text(f"{comment}\nX = 1\n", encoding="utf-8")
    assert _kinds(target) == []



def test_korean_css_block_comment_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "page.html"
    target.write_text("<style>\n/* 탭 자리 */\n.tab { color: red; }\n</style>\n", encoding="utf-8")
    assert [v.kind for v in check_block_comment_file(target)] == ["cmt/hangul"]


def test_korean_html_comment_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "markup.html"
    target.write_text("<!-- 상단 요약 줄 -->\n<div></div>\n", encoding="utf-8")
    assert [v.kind for v in check_block_comment_file(target)] == ["cmt/hangul"]


def test_korean_line_comment_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "script.js"
    target.write_text("// 실패하면 덮어쓰지 않는다\nconst a = 1;\n", encoding="utf-8")
    assert [v.kind for v in check_block_comment_file(target)] == ["cmt/hangul"]


def test_korean_screen_text_in_an_asset_is_not_flagged(tmp_path: Path) -> None:
    target = tmp_path / "screen.html"
    target.write_text("<h1>봇 콘솔</h1>\n<script>const m = \"요청 실패\";</script>\n", encoding="utf-8")
    assert check_block_comment_file(target) == []


def test_a_url_in_an_asset_is_not_read_as_a_comment(tmp_path: Path) -> None:
    target = tmp_path / "link.js"
    target.write_text('const u = "https://example.com/경로";\n', encoding="utf-8")
    assert check_block_comment_file(target) == []


def test_a_korean_comment_in_the_ripgrep_config_is_flagged(tmp_path: Path) -> None:
    """The file has no suffix, so a suffix-only dispatch skips it and prints nothing."""
    target = tmp_path / "ripgreprc"
    target.write_text("# 의존성 폴더를 글롭으로 제외한다\n--glob=!**/venv/**\n", encoding="utf-8")
    assert [v.kind for v in check_paths([target])] == ["cmt/hangul"]


def test_an_xml_comment_inside_a_shell_script_is_flagged(tmp_path: Path) -> None:
    """A plist written by a heredoc carries its own comments, and nothing read them."""
    target = tmp_path / "register.sh"
    target.write_text(
        'cat > a.plist <<EOF\n<dict>\n  <!-- 하루 한 번만 돈다 -->\n  <key>X</key>\nEOF\n',
        encoding="utf-8",
    )
    assert [v.kind for v in check_paths([target])] == ["cmt/hangul"]


def test_a_shell_heredoc_body_without_a_comment_marker_is_still_data(tmp_path: Path) -> None:
    target = tmp_path / "persona.sh"
    target.write_text('cat > PERSONA.md <<EOF\n# 정체\n나는 봇이다\nEOF\n', encoding="utf-8")
    assert check_paths([target]) == []


SILENCED = (
    # One line that is read as a heredoc opener turns the rest of the file off with
    # nothing printed, so each of these shapes gets its own case.
    ("yaml_merge.yml", "a: &b\n  k: 1\nc:\n  <<: *b\nx: 1  # 한글 주석\n"),
    ("paren_arith.sh", "(( mask = 1 << 4 ))\n# 한글 주석\n"),
    ("backslash_eof.sh", "cat <<\\EOF\nbody\nEOF\n# 한글 주석\n"),
)


@pytest.mark.parametrize(("name", "body"), SILENCED, ids=[n for n, _ in SILENCED])
def test_a_line_that_is_not_a_heredoc_does_not_silence_the_file(name: str, body: str, tmp_path: Path) -> None:
    target = tmp_path / name
    target.write_text(body, encoding="utf-8")
    assert [v.kind for v in check_paths([target])] == ["cmt/hangul"]


NOT_A_LOG = (
    "# text[0:40] is the header",
    "# aspect ratio 16:10",
    "# reported as file.py:12:34",
    "# see https://example.com/changelog/2024/05/01",
    "# needs tzdata 2024.1.15",
    "# stored under sca-knowledge",
    "# P0 review queue",
    "# heading marker is #####",
)


@pytest.mark.parametrize("comment", NOT_A_LOG)
def test_english_prose_that_looks_like_a_log_is_not_flagged(comment: str, tmp_path: Path) -> None:
    target = tmp_path / "prose.py"
    target.write_text(comment + "\nvalue = 1\n", encoding="utf-8")
    assert check_paths([target]) == []


STILL_A_LOG = (
    "# 2026-12-09 에 고쳤다",
    "# 오전 9 시에 돌린다",
    "# sca-y4q 에서 다룬다",
    "# (A9 review) 에서 지적",
    "# ----------------",
)


@pytest.mark.parametrize("comment", STILL_A_LOG)
def test_a_record_in_a_comment_is_still_flagged(comment: str, tmp_path: Path) -> None:
    target = tmp_path / "record.py"
    target.write_text(comment + "\nvalue = 1\n", encoding="utf-8")
    assert check_paths([target]) != []


def test_a_stub_file_comment_is_checked(tmp_path: Path) -> None:
    target = tmp_path / "x.pyi"
    target.write_text("# 한글 주석\nvalue: int\n", encoding="utf-8")
    assert [v.kind for v in check_paths([target])] == ["cmt/hangul"]


def test_a_toml_comment_with_no_space_before_the_marker_is_flagged(tmp_path: Path) -> None:
    """TOML takes a comment straight after a value, with no whitespace between."""
    target = tmp_path / "conf.toml"
    target.write_text("retries = 3# 재시도 횟수\n", encoding="utf-8")
    assert [v.kind for v in check_paths([target])] == ["cmt/hangul"]


def test_a_comment_after_a_backgrounded_command_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "run.sh"
    target.write_text("sleep 1 &# 백그라운드로 돌린다\n", encoding="utf-8")
    assert [v.kind for v in check_paths([target])] == ["cmt/hangul"]


def test_a_comment_after_an_escaped_apostrophe_is_flagged(tmp_path: Path) -> None:
    """The backslash escapes the quote, so no span is open when the marker arrives."""
    target = tmp_path / "escaped.sh"
    target.write_text("echo it\\'s done # 끝났다고 알린다\n", encoding="utf-8")
    assert [v.kind for v in check_paths([target])] == ["cmt/hangul"]


def test_a_colon_heredoc_block_is_checked(tmp_path: Path) -> None:
    """`: <<'NOTE'` writes nothing: the body is a block comment, not data."""
    target = tmp_path / "noted.sh"
    target.write_text(": <<'NOTE'\n이 스크립트는 하루 한 번 돈다\nNOTE\necho ok\n", encoding="utf-8")
    assert [v.kind for v in check_paths([target])] == ["cmt/hangul"]


def test_an_unclosed_block_comment_is_flagged(tmp_path: Path) -> None:
    """Everything after an unclosed "/*" is comment, so requiring the close hides it."""
    target = tmp_path / "unclosed.js"
    target.write_text("const a = 1;\n/* 남은 작업을 여기 적는다\n", encoding="utf-8")
    assert [v.kind for v in check_paths([target])] == ["cmt/hangul"]


def test_an_unclosed_xml_comment_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "unclosed.html"
    target.write_text("<p>x</p>\n<!-- 여기부터 손본다\n", encoding="utf-8")
    assert [v.kind for v in check_paths([target])] == ["cmt/hangul"]


def test_the_korean_standard_symbol_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "symbol.py"
    target.write_text("# marker ㉿\nX = 1\n", encoding="utf-8")
    assert any("hangul" in kind for kind in _kinds(target))


def test_a_skip_name_above_the_target_does_not_turn_the_check_off(tmp_path: Path) -> None:
    """The skip list is for directories inside the target, not for its own path."""
    inside = tmp_path / "node_modules" / "proj"
    inside.mkdir(parents=True)
    (inside / "mod.py").write_text("# 한글 주석\nX = 1\n", encoding="utf-8")
    assert [v.kind for v in check_paths([inside])] == ["cmt/hangul"]


def test_default_targets_reach_a_tracked_file_outside_the_roots() -> None:
    """src/tests/tools plus a hand-kept extras list leaves new config files uncovered."""
    from check_comments import iter_checked_files, tracked_files

    if tracked_files() is None:
        pytest.skip("추적 파일 목록이 없는 export 에서는 루트 목록으로 되돌아간다")

    covered = {path.resolve() for path in iter_checked_files(default_targets())}
    assert (REPO_ROOT / ".codex/config.toml").resolve() in covered
    assert (REPO_ROOT / ".beads/config.yaml").resolve() in covered


def test_a_file_that_cannot_be_parsed_is_reported_not_raised(tmp_path: Path) -> None:
    """A traceback stops the sweep, so the rest of the files go unchecked."""
    target = tmp_path / "broken.py"
    target.write_text("def f(:\n", encoding="utf-8")
    assert [v.kind for v in check_paths([target])] == ["read/unreadable"]


def test_a_file_that_is_not_utf8_is_reported_not_raised(tmp_path: Path) -> None:
    target = tmp_path / "cp949.sh"
    target.write_bytes("# 주석\n".encode("cp949"))
    assert [v.kind for v in check_paths([target])] == ["read/unreadable"]


def test_html_body_text_with_a_double_slash_is_not_a_comment(tmp_path: Path) -> None:
    """"//" is a comment in script, not in markup: body text is user-facing prose."""
    target = tmp_path / "page.html"
    target.write_text("<p>경로 // 구분자</p>\n", encoding="utf-8")
    assert check_paths([target]) == []


def test_a_script_comment_inside_html_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "inline.html"
    target.write_text("<script>\n// 눌리면 보낸다\nsend();\n</script>\n", encoding="utf-8")
    assert [v.kind for v in check_paths([target])] == ["cmt/hangul"]


def test_a_heredoc_opened_with_no_space_is_still_data(tmp_path: Path) -> None:
    """"cat<<EOF" opens a heredoc, so its body is the written file's content."""
    target = tmp_path / "nospace.sh"
    target.write_text("cat<<EOF > out.md\n# 제목\nEOF\n", encoding="utf-8")
    assert check_paths([target]) == []


def test_a_yaml_plain_scalar_apostrophe_does_not_hide_the_comment(tmp_path: Path) -> None:
    """In YAML a quote only quotes where a token starts, so "it's" opens nothing."""
    target = tmp_path / "msg.yml"
    target.write_text("msg: it's done # 끝났다고 알린다\n", encoding="utf-8")
    assert [v.kind for v in check_paths([target])] == ["cmt/hangul"]


def test_a_toml_multiline_string_is_data(tmp_path: Path) -> None:
    """A "#" inside a multi-line string is the string's own text."""
    target = tmp_path / "msg.toml"
    target.write_text('help = """\n# 사용법\n돌리면 된다\n"""\n', encoding="utf-8")
    assert check_paths([target]) == []


def test_a_yaml_block_scalar_is_data(tmp_path: Path) -> None:
    target = tmp_path / "block.yml"
    target.write_text("note: |\n  # 제목\n  본문이다\n", encoding="utf-8")
    assert check_paths([target]) == []


def test_a_comment_after_a_yaml_block_scalar_is_still_checked(tmp_path: Path) -> None:
    """The block ends where the indentation drops, not at the end of the file."""
    target = tmp_path / "after.yml"
    target.write_text("note: |\n  body\nkey: 1 # 한글 주석\n", encoding="utf-8")
    assert [v.kind for v in check_paths([target])] == ["cmt/hangul"]


def test_an_xml_comment_inside_a_shell_string_is_not_a_comment(tmp_path: Path) -> None:
    """The shell writes it as text, so it is the written file's content."""
    target = tmp_path / "echoed.sh"
    target.write_text('echo "<!-- 안내 문구 -->" > out.html\n', encoding="utf-8")
    assert check_paths([target]) == []


def test_an_xml_comment_in_a_heredoc_is_still_checked(tmp_path: Path) -> None:
    """The plist case: the heredoc body is data, and its comment is a comment."""
    target = tmp_path / "plist.sh"
    target.write_text("cat > a.plist <<EOF\n<!-- 하루 한 번 돈다 -->\nEOF\n", encoding="utf-8")
    assert [v.kind for v in check_paths([target])] == ["cmt/hangul"]


def test_an_odd_backtick_in_a_line_comment_does_not_mask_the_rest(tmp_path: Path) -> None:
    """Read as a template opener, it swallows every line down to the next backtick."""
    target = tmp_path / "tick.js"
    target.write_text("// use `send\nconst a = 1;\n// 눌리면 보낸다\n", encoding="utf-8")
    assert [v.kind for v in check_paths([target])] == ["cmt/hangul"]


def test_a_quote_inside_a_regex_does_not_hide_the_comment(tmp_path: Path) -> None:
    target = tmp_path / "regex.js"
    target.write_text("const r = /it's/; // 어포스트로피를 지운다\n", encoding="utf-8")
    assert [v.kind for v in check_paths([target])] == ["cmt/hangul"]


def test_a_double_slash_inside_a_template_literal_is_not_a_comment(tmp_path: Path) -> None:
    target = tmp_path / "tpl.js"
    target.write_text("const u = `https://host\n// 주소 문자열이다\n`;\n", encoding="utf-8")
    assert check_paths([target]) == []


def test_a_korean_comment_in_a_makefile_is_flagged(tmp_path: Path) -> None:
    """No suffix, so only naming the file reaches it."""
    target = tmp_path / "Makefile"
    target.write_text("# 전체 시험을 돌린다\ntest:\n\tpytest\n", encoding="utf-8")
    assert [v.kind for v in check_paths([target])] == ["cmt/hangul"]


def test_a_korean_comment_in_a_plist_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "bot.plist"
    target.write_text("<dict>\n  <!-- 하루 한 번 돈다 -->\n</dict>\n", encoding="utf-8")
    assert [v.kind for v in check_paths([target])] == ["cmt/hangul"]


def test_a_korean_comment_in_a_make_include_is_flagged(tmp_path: Path) -> None:
    """A ".mk" takes "#", not the block markers."""
    target = tmp_path / "rules.mk"
    target.write_text("# 공통 규칙\nCC = cc\n", encoding="utf-8")
    assert [v.kind for v in check_paths([target])] == ["cmt/hangul"]


#: Tracked types with no comment syntax the checker reads. A new type that is
#: neither recognised nor listed here fails the test below, so a file kind
#: cannot join the repo and be skipped in silence.
#: .NOTICE is the plain-text origin and license note of the vendored Langfuse hook.
#: .patch is a diff, which has no comment syntax of its own.
UNCHECKED_SUFFIXES = frozenset({".NOTICE", ".bin", ".json", ".jsonl", ".lock", ".md", ".patch", ".png", ".typed"})
UNCHECKED_NAMES = frozenset({".python-version", "LICENSE"})


def test_every_tracked_file_is_either_checked_or_listed_as_unchecked() -> None:
    from check_comments import (
        is_block_comment_file,
        is_hash_comment_file,
        is_python_file,
        tracked_files,
    )

    tracked = tracked_files()
    if tracked is None:
        pytest.skip("추적 파일 목록이 없는 export 에서는 판정할 수 없다")
    unknown = sorted(
        str(path.relative_to(REPO_ROOT))
        for path in tracked
        if not (is_python_file(path) or is_hash_comment_file(path) or is_block_comment_file(path))
        and path.suffix not in UNCHECKED_SUFFIXES
        and path.name not in UNCHECKED_NAMES
    )
    assert unknown == [], f"검사기가 모르는 형식이 추적되고 있다: {unknown}"


def test_a_hash_inside_a_multiline_shell_quote_is_not_a_comment(tmp_path: Path) -> None:
    target = tmp_path / "multiline.sh"
    target.write_text('#!/bin/bash\necho "first\n# 한글 data\nlast"\n', encoding="utf-8")
    assert check_hash_comment_file(target) == []


def test_a_comment_after_a_multiline_shell_quote_closes_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "after_multiline.sh"
    target.write_text('echo "first\n# data"  # 한글\n', encoding="utf-8")
    assert [v.lineno for v in check_hash_comment_file(target)] == [2]


def test_an_apostrophe_in_a_shell_comment_hides_nothing(tmp_path: Path) -> None:
    target = tmp_path / "apostrophe.sh"
    target.write_text("# don't do this\n# 한글 one\necho ok\n# it's fine\n# 한글 two\n", encoding="utf-8")
    assert [v.lineno for v in check_hash_comment_file(target)] == [2, 5]


def test_an_unpaired_apostrophe_in_shell_code_does_not_hide_the_rest(tmp_path: Path) -> None:
    target = tmp_path / "unpaired.sh"
    target.write_text("echo don't\n# 한글 one\n# 한글 two\n", encoding="utf-8")
    assert [v.lineno for v in check_hash_comment_file(target)] == [2, 3]


def test_a_single_quoted_shell_span_has_no_escapes(tmp_path: Path) -> None:
    target = tmp_path / "single.sh"
    target.write_text("echo 'a\\'\n# 한글\n", encoding="utf-8")
    assert [v.lineno for v in check_hash_comment_file(target)] == [2]


def test_a_slashes_inside_a_multiline_js_string_are_not_a_comment(tmp_path: Path) -> None:
    target = tmp_path / "multiline.js"
    target.write_text("const text = 'first \\\n// 한글 data';\n", encoding="utf-8")
    assert check_block_comment_file(target) == []


def test_a_js_comment_after_a_continued_string_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "after.js"
    target.write_text("const text = 'first \\\nlast'; // 한글\n", encoding="utf-8")
    assert [v.lineno for v in check_block_comment_file(target)] == [2]


def test_an_unterminated_js_string_does_not_carry_to_the_next_line(tmp_path: Path) -> None:
    target = tmp_path / "unterminated.js"
    target.write_text("const text = 'oops;\n// 한글\n", encoding="utf-8")
    assert [v.lineno for v in check_block_comment_file(target)] == [2]


def test_a_vendored_hook_copy_is_read_as_python_for_korean_only(tmp_path: Path) -> None:
    clean = tmp_path / "hook.py.asset"
    clean.write_text('"""Hook."""\n# ---- upstream divider (added 2026-12-13) ----\nx = 1\n', encoding="utf-8")
    assert check_paths([clean]) == []
    comment = tmp_path / "comment.py.asset"
    comment.write_text("# 한글 주석\nx = 1\n", encoding="utf-8")
    assert [v.kind for v in check_paths([comment])] == ["cmt/hangul"]
    docstring = tmp_path / "doc.py.asset"
    docstring.write_text('"""한글 설명."""\n', encoding="utf-8")
    assert [v.kind for v in check_paths([docstring])] == ["doc/hangul"]
