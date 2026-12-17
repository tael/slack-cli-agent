"""Markers live in core.markers: the slack layer must not import guard, and guard.watch must
re-export the very same regex objects.
"""

from __future__ import annotations

import ast
import time
from pathlib import Path

import pytest

from slack_cli_agent.core.markers import (
    ASK_TAG,
    ELAPSED_LINE,
    ELAPSED_MODEL_LINE,
    NOWATCH_TAG,
    search_tail_tag,
    take_ask_tag,
    take_nowatch_tag,
)

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "slack_cli_agent"


def _imports_guard(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == "slack_cli_agent.guard" or module.startswith(
                "slack_cli_agent.guard."
            ):
                return True
            # Relative imports too: `from ..guard.watch import ...`.
            if node.level and node.module and "guard" in node.module.split("."):
                return True
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "slack_cli_agent.guard" or alias.name.startswith(
                    "slack_cli_agent.guard."
                ):
                    return True
    return False


def test_gate_does_not_import_guard() -> None:
    path = SRC_ROOT / "slack" / "gate.py"
    assert not _imports_guard(path), "slack/gate.py 가 guard 패키지를 import 한다"


def test_publisher_does_not_import_guard() -> None:
    path = SRC_ROOT / "slack" / "publisher.py"
    assert not _imports_guard(path), "slack/publisher.py 가 guard 패키지를 import 한다"


def test_elapsed_line_strips_single_line() -> None:
    body = "본문입니다.\n> 걸린 시간 : 12초"
    assert ELAPSED_LINE.sub("", body) == "본문입니다."


def test_elapsed_line_strips_multiple_lines() -> None:
    body = "본문입니다.\n> 걸린 시간 : 12초\n> 걸린 시간 : 5초\n"
    assert ELAPSED_LINE.sub("", body) == "본문입니다."


def test_elapsed_model_line_strips_model_and_engine_labels() -> None:
    body_model = "본문입니다.\n> 실행 모델 : sonnet"
    body_engine = "본문입니다.\n> 실행 엔진 : sonnet"
    assert ELAPSED_MODEL_LINE.sub("", body_model) == "본문입니다."
    assert ELAPSED_MODEL_LINE.sub("", body_engine) == "본문입니다."


def test_core_markers_and_guard_watch_are_the_same_object() -> None:
    from slack_cli_agent.guard import watch

    assert watch.ELAPSED_LINE is ELAPSED_LINE
    assert watch.ELAPSED_MODEL_LINE is ELAPSED_MODEL_LINE


class TestAskTag:
    def test_tag_strings_are_the_same(self) -> None:
        assert ASK_TAG == "[[ASK]]"

    def test_strips_a_line_with_only_a_marker(self) -> None:
        text, had = take_ask_tag("진행할지 말씀 주시면 그때 실행하겠습니다.\n[[ASK]]")
        assert had is True
        assert text == "진행할지 말씀 주시면 그때 실행하겠습니다."

    def test_does_not_eat_the_blank_line_after_the_marker(self) -> None:
        """The blank line after the marker was eaten, gluing the next tag onto the sentence."""
        text, had = take_ask_tag("답변입니다.\n[[ASK]]\n\n[[NOWATCH]]")
        assert had is True
        assert text == "답변입니다.\n\n[[NOWATCH]]"

    def test_unchanged_when_there_is_no_marker(self) -> None:
        text, had = take_ask_tag("그냥 답변입니다")
        assert had is False
        assert text == "그냥 답변입니다"

    def test_a_mention_in_the_middle_of_a_sentence_is_not_seen_as_a_marker(self) -> None:
        """Only a whole line counts, or a sentence explaining the marker gets mangled."""
        text, had = take_ask_tag("[[ASK]] 표식은 답 대기를 뜻합니다.")
        assert had is False
        assert text == "[[ASK]] 표식은 답 대기를 뜻합니다."

    def test_empty_string_is_as_is(self) -> None:
        text, had = take_ask_tag("")
        assert had is False
        assert text == ""


class TestNowatchTag:
    """The model's "no watch needed" signal: it must never reach the user's screen."""

    def test_tag_strings_are_the_same(self) -> None:
        assert NOWATCH_TAG == "[[NOWATCH]]"

    def test_strips_the_marker_attached_at_the_end(self) -> None:
        text, had = take_nowatch_tag("정리해 드렸습니다.\n[[NOWATCH]]")
        assert had is True
        assert text == "정리해 드렸습니다."

    def test_strips_even_when_joined_across_blank_line(self) -> None:
        """A rich render leaves a blank line before the marker, which leaked into fallback text."""
        text, had = take_nowatch_tag("| 품목 | 값 |\n| --- | --- |\n\n[[NOWATCH]]")
        assert had is True
        assert text == "| 품목 | 값 |\n| --- | --- |"

    def test_unchanged_when_there_is_no_marker(self) -> None:
        text, had = take_nowatch_tag("그냥 답변입니다")
        assert had is False
        assert text == "그냥 답변입니다"

    def test_a_mention_in_the_middle_of_a_sentence_is_not_seen_as_a_marker(self) -> None:
        """Only a whole line counts; a sentence explaining the marker stays."""
        text, had = take_nowatch_tag("[[NOWATCH]] 는 감시가 필요 없다는 뜻입니다.")
        assert had is False
        assert text == "[[NOWATCH]] 는 감시가 필요 없다는 뜻입니다."

    def test_empty_string_is_as_is(self) -> None:
        text, had = take_nowatch_tag("")
        assert had is False
        assert text == ""


def test_search_tail_tag_scans_fence_state_once(monkeypatch):
    from slack_cli_agent.core import markers
    from slack_cli_agent.guard.watch import WATCH_RE

    text = "```\n" + "line\n" * 5000 + "[[WATCH: x]]\n" * 150 + "[[A]]"
    calls = 0
    real = markers._toggles_fence

    def counting(line):
        nonlocal calls
        calls += 1
        return real(line)

    monkeypatch.setattr(markers, "_toggles_fence", counting)
    assert search_tail_tag(WATCH_RE, text) is None
    assert calls <= 2 * text.count("\n")


@pytest.mark.parametrize(
    "text",
    [
        "a\n```\n[[WATCH: x]]\n```\nb\n[[WATCH: y]]",
        "a\n```\n[[WATCH: x]]\n[[WATCH: y]]",
        "```x```\n[[WATCH: y]]",
        "a\n> [[WATCH: x]]\n[[WATCH: y]]",
        "``` [[WATCH: y]]",
    ],
)
def test_search_tail_tag_fence_state_matches_prefix_rescan(text):
    from slack_cli_agent.core import markers
    from slack_cli_agent.guard.watch import WATCH_RE

    m = search_tail_tag(WATCH_RE, text)
    expected = None
    pos = 0
    while pos <= len(text):
        cand = WATCH_RE.search(text, pos)
        if cand is None:
            break
        tag_start = text.index("[[", cand.start())
        prefix = text[:tag_start]
        in_fence = sum(markers._toggles_fence(ln.strip()) for ln in prefix.split("\n")) % 2 == 1
        line_prefix = prefix[prefix.rfind("\n") + 1 :]
        if not (line_prefix.lstrip().startswith(">") or in_fence):
            expected = cand
            break
        pos = tag_start + 1
    assert (m.span() if m else None) == (expected.span() if expected else None)


def _spaced(shape: str, n: int) -> str:
    return " " * n if shape == "blank" else " " * (n // 2) + "x" + " " * (n // 2)


@pytest.mark.parametrize("shape", ["blank", "split"])
def test_watch_re_whitespace_run_is_linear(shape):
    from slack_cli_agent.guard.watch import WATCH_RE

    for tail in ("]]\n끝]]", "]]"):
        text = "본문\n[[WATCH:" + _spaced(shape, 4000) + tail
        start = time.perf_counter()
        WATCH_RE.search(text)
        search_tail_tag(WATCH_RE, text)
        assert time.perf_counter() - start < 2.0


@pytest.mark.parametrize("shape", ["blank", "split"])
def test_trailing_tag_patterns_whitespace_run_is_linear(shape):
    from slack_cli_agent.core.markers import RECIPIENT_TAG, strip_control_tags

    gap = _spaced(shape, 4000)
    start = time.perf_counter()
    RECIPIENT_TAG.search("본문\n[[RECIPIENT:OWNER]]" + gap)
    search_tail_tag(RECIPIENT_TAG, "본문\n[[RECIPIENT:OWNER]]" + gap + "\n[[WATCH:" + gap + "]]")
    strip_control_tags("본문\n[[WATCH:" + gap + "]]\n끝]]")
    strip_control_tags("본문\n[[WATCH:" + gap + "]]" + gap)
    assert time.perf_counter() - start < 2.0


def test_watch_re_desc_is_captured_without_surrounding_whitespace():
    from slack_cli_agent.guard.watch import WATCH_RE

    m = search_tail_tag(WATCH_RE, "본문\n[[WATCH:  배포 확인  ]]")
    assert m is not None
    assert m.group("desc") == "배포 확인"
