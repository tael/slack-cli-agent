"""ASK, NOWATCH and CONTINUE signals shown as examples (code fence, quote) are not signals."""

from __future__ import annotations

import pytest

from slack_cli_agent.core.markers import (
    ASK_RE,
    CONTINUE_RE,
    has_signal_line,
    take_ask_tag,
    take_continue_tag,
    take_nowatch_tag,
)

CASES = [
    ("[[ASK]]", take_ask_tag),
    ("[[NOWATCH]]", take_nowatch_tag),
    ("[[CONTINUE]]", take_continue_tag),
]


@pytest.mark.parametrize(("tag", "take"), CASES)
def test_a_tag_inside_a_code_fence_is_not_consumed(tag: str, take) -> None:
    text = f"형식은 다음과 같다.\n```\n{tag}\n```\n끝"
    assert take(text) == (text, False)


@pytest.mark.parametrize(("tag", "take"), CASES)
def test_a_tag_inside_an_unclosed_fence_is_not_consumed(tag: str, take) -> None:
    text = f"예시:\n```\n{tag}"
    assert take(text) == (text, False)


@pytest.mark.parametrize(("tag", "take"), CASES)
def test_a_quoted_tag_is_not_consumed(tag: str, take) -> None:
    text = f"> {tag}\n본문"
    assert take(text) == (text, False)


@pytest.mark.parametrize(("tag", "take"), CASES)
def test_a_real_tail_tag_is_still_consumed(tag: str, take) -> None:
    assert take(f"본문\n{tag}") == ("본문", True)


@pytest.mark.parametrize(("tag", "take"), CASES)
def test_a_real_tag_after_a_closed_fence_is_consumed_and_the_example_kept(tag: str, take) -> None:
    text = f"```\n{tag}\n```\n본문\n{tag}"
    assert take(text) == (f"```\n{tag}\n```\n본문", True)


def test_has_signal_line_ignores_examples() -> None:
    assert not has_signal_line(CONTINUE_RE, "```\n[[CONTINUE]]\n```")
    assert has_signal_line(CONTINUE_RE, "본문\n[[CONTINUE]]")
    assert not has_signal_line(ASK_RE, "")


@pytest.mark.parametrize(("tag", "take"), CASES)
def test_gemini_review3_r3_fenced_example_is_kept(tag: str, take) -> None:
    text = f"예시:\n```\n{tag}\n```"
    assert take(text) == (text, False)
