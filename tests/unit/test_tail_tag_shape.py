"""Tail marker patterns and the handlers after them must agree on bold, indent, newlines and examples."""

from __future__ import annotations

import time

import pytest

from slack_cli_agent.core.markers import (
    RECIPIENT_TAG,
    search_tail_tag,
    strip_control_tags,
    take_continue_tag,
    take_nowatch_tag,
    take_recipient_tag,
)
from slack_cli_agent.guard import figurative
from slack_cli_agent.guard.base import GuardContext
from slack_cli_agent.guard.watch import WATCH_RE, WatchPromiseGuard

CTX = GuardContext()


def test_bold_nowatch_after_watch_cancels_the_watch() -> None:
    result = WatchPromiseGuard().apply("본문\n[[WATCH: 확인]]\n\n**[[NOWATCH]]**", CTX)
    assert result.detail == {"watch_conflict": "확인"}
    assert "[[WATCH" not in result.body


@pytest.mark.parametrize("tag", ["NOWATCH", "CONTINUE"])
def test_bold_wrapped_signal_tags_are_taken(tag: str) -> None:
    text = f"본문\n**[[{tag}]]**"
    taker = take_nowatch_tag if tag == "NOWATCH" else take_continue_tag
    assert taker(text) == ("본문", True)


def test_bold_unknown_and_known_tag_lines_never_reach_the_channel() -> None:
    cleaned, dropped = strip_control_tags("본문\n**[[ASK]]**\n  **[[만든표식]]**")
    assert cleaned == "본문"
    assert len(dropped) == 2


INDENTED_BOLD = ["본문\n[[WATCH: 확인]]\n  **[[RECIPIENT:OWNER]]**", "본문\n  **[[RECIPIENT:OWNER]]**"]


@pytest.mark.parametrize("text", INDENTED_BOLD)
def test_indented_bold_recipient_is_found(text: str) -> None:
    assert search_tail_tag(RECIPIENT_TAG, text) is not None
    clean, recipient = take_recipient_tag(text)
    assert recipient is not None
    assert "RECIPIENT" not in clean


def test_recipient_before_multiline_watch_is_found() -> None:
    text = "본문\n[[RECIPIENT:BOT:U123]]\n[[WATCH: 1번\n2번]]"
    clean, recipient = take_recipient_tag(text)
    assert recipient is not None
    assert recipient.bot_id == "U123"
    assert clean == "본문\n[[WATCH: 1번\n2번]]"


def test_figurative_tail_keeps_multiline_watch_out_of_the_body() -> None:
    main, tail, _ = figurative.prepare("본문\n[[WATCH: 1번\n2번]]\n[[RECIPIENT:OWNER]]")
    assert "[[" not in main
    assert tail.count("[[") == 2


@pytest.mark.parametrize(
    "text",
    [
        "태그 예시:\n* [[WATCH: 배포 확인]]",
        "> 예시: [[WATCH: 배포 확인]]",
        "예시:\n```\n[[WATCH: 배포 확인]]",
    ],
)
def test_example_watch_is_not_registered(text: str) -> None:
    assert search_tail_tag(WATCH_RE, text) is None
    assert "watch_desc" not in WatchPromiseGuard().apply(text, CTX).detail


EXAMPLE_RECIPIENTS = ["> 예시: [[RECIPIENT:OWNER]]"]


@pytest.mark.parametrize("text", EXAMPLE_RECIPIENTS)
def test_example_recipient_is_not_taken(text: str) -> None:
    assert take_recipient_tag(text) == (text, None)


@pytest.mark.parametrize(
    "text",
    ["본문 끝 [[WATCH: x]]", "- 항목 [[WATCH: x]]", "본문\n  **[[WATCH: x]]**", "본문\n```\ncode\n```\n[[WATCH: x]]"],
)
def test_real_watch_still_registers(text: str) -> None:
    assert search_tail_tag(WATCH_RE, text) is not None


@pytest.mark.parametrize("text", ["코드:\n```\n[[RECIPIENT:OWNER]]", "* [[RECIPIENT:OWNER]]"])
def test_recipient_after_an_unclosed_fence_is_still_read(text: str) -> None:
    assert take_recipient_tag(text)[1] is not None


def test_a_code_span_closed_on_its_own_line_does_not_open_a_fence() -> None:
    text = "본문\n```ok```\n[[WATCH: x]]\n[[RECIPIENT:OWNER]]"
    assert search_tail_tag(WATCH_RE, text) is not None
    assert take_recipient_tag(text)[1] is not None


def test_an_unclosed_tag_does_not_swallow_the_body_after_it() -> None:
    text = "본문\n[[WATCH: x]]\n[[미완성\n실제 본문\n[[CONTINUE]]"
    assert search_tail_tag(WATCH_RE, text) is None
    main, _, _ = figurative.prepare(text)
    assert "실제 본문" in main


def test_strip_control_tags_reads_a_bold_multiline_watch_and_keeps_a_quoted_example() -> None:
    cleaned, dropped = strip_control_tags("본문\n**[[WATCH: a\nb]]**")
    assert cleaned == "본문" and len(dropped) == 1
    quoted = "> 예시: [[WATCH: 배포 확인]]"
    assert strip_control_tags(quoted) == (quoted, [])


def test_a_long_run_of_example_tags_stays_fast() -> None:
    text = "```\n" + "[[WATCH: x]]\n" * 3000 + "끝"
    started = time.perf_counter()
    search_tail_tag(WATCH_RE, text)
    search_tail_tag(RECIPIENT_TAG, text)
    figurative.prepare(text)
    strip_control_tags(text)
    assert time.perf_counter() - started < 0.2


@pytest.mark.parametrize("junk", ["\nend", "\nend]]"])
def test_a_long_run_of_real_tags_before_junk_stays_fast(junk: str) -> None:
    text = "본문" + ("\n\n[[WATCH: x]]") * 3000 + junk
    started = time.perf_counter()
    search_tail_tag(WATCH_RE, text)
    assert time.perf_counter() - started < 0.1
