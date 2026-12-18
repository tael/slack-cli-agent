"""Closing marker lines separated by blank lines, spaces or bold wrappers must parse like adjacent ones."""

from __future__ import annotations

import time

import pytest

from slack_cli_agent.core.markers import RECIPIENT_TAG as CORE_RECIPIENT_TAG
from slack_cli_agent.core.markers import strip_control_tags, take_recipient_tag
from slack_cli_agent.guard import figurative, mentions
from slack_cli_agent.guard.finish_checks import handed_off
from slack_cli_agent.guard.watch import WATCH_RE

BODY = "확인해 보겠습니다. 반영되면 알려 드릴게요."
# Descriptions copied from the control_tag_leak audit rows of the failing turns.
AUDIT_DESCS = [
    (
        "슬랙 테스트 채널 C0EXAMPLE04 의 다음 응답이 sonnet 모델로 처리되는지 확인한다. "
        "~/.shinji/channels.json 의 C0EXAMPLE04.model 값이 sonnet 으로 남아 있는지, "
        "그리고 그 채널의 최근 턴 메타에 기록된 모델명이 opus 가 아니라 sonnet 인지 본다"
    ),
    (
        "디버그 흐름 수정 반영 재기동을 확인한다. /Users/x/.shinji/apply-request 파일이 사라졌는지, "
        'worker.pid 값이 바뀌었는지, 로드된 파일에 "적용한 규칙" 문구가 들어가 있는지를 모두 본다. '
        "하나라도 확인되지 않으면 완료로 쓰지 않는다"
    ),
    (
        "신지 봇 재기동으로 어드민 채널 변경이 반영됐는지 확인한다. launchctl list 종료 코드가 0 인 것, "
        "pid 가 바뀌고 새 프로세스가 살아 있는 것을 모두 확인한다"
    ),
]
GAPS = ["\n", "\n\n", "\n\n\n\n", " \n \n", "\n\t\n", "\n \n\n"]


@pytest.mark.parametrize("desc", AUDIT_DESCS)
@pytest.mark.parametrize("gap", GAPS)
def test_watch_then_recipient_with_blank_lines_registers(desc: str, gap: str) -> None:
    text = f"{BODY}\n\n[[WATCH: {desc}]]{gap}[[RECIPIENT:ASKER]]"
    m = WATCH_RE.search(text)
    assert m is not None
    assert m.group("desc") == desc
    rest = WATCH_RE.sub(lambda w: w.group("trailing") or "", text).rstrip()
    clean, recipient = take_recipient_tag(rest)
    assert clean == BODY
    assert recipient is not None and recipient.kind == "asker"


@pytest.mark.parametrize("gap", GAPS)
def test_watch_then_several_tags_keeps_all_trailing(gap: str) -> None:
    text = f"{BODY}\n\n[[WATCH: x 확인]]{gap}[[RECIPIENT:OWNER]]{gap}[[NOWATCH]]"
    m = WATCH_RE.search(text)
    assert m is not None
    assert "[[RECIPIENT:OWNER]]" in m.group("trailing")
    assert "[[NOWATCH]]" in m.group("trailing")


@pytest.mark.parametrize(
    "text",
    [
        f"{BODY}\n\n**[[WATCH: x 확인]]**\n\n**[[RECIPIENT:ASKER]]**",
        f"{BODY}\n\n[[WATCH: x 확인]]\n\n\n**[[RECIPIENT:ASKER]]** ",
        f"{BODY}\n\n **[[WATCH: x 확인]]** \n \n[[RECIPIENT:ASKER]]",
    ],
)
def test_bold_wrapped_tags_still_register_and_strip(text: str) -> None:
    m = WATCH_RE.search(text)
    assert m is not None
    assert m.group("desc") == "x 확인"
    rest = WATCH_RE.sub(lambda w: w.group("trailing") or "", text).rstrip()
    clean, recipient = take_recipient_tag(rest)
    assert clean == BODY
    assert recipient is not None


def test_watch_mid_text_still_does_not_match() -> None:
    assert WATCH_RE.search("[[WATCH: x]]\n\n뒤에 본문이 더 있다") is None


@pytest.mark.parametrize("pattern", [CORE_RECIPIENT_TAG, mentions.RECIPIENT_TAG])
@pytest.mark.parametrize("gap", GAPS)
def test_recipient_then_other_tag_after_blank_lines(pattern, gap: str) -> None:
    m = pattern.search(f"{BODY}\n[[RECIPIENT:ASKER]]{gap}[[NOWATCH]]")
    assert m is not None
    assert "[[NOWATCH]]" in m.group("trailing")


@pytest.mark.parametrize("gap", GAPS)
def test_tail_tag_regex_takes_every_tag_across_blank_lines(gap: str) -> None:
    text = f"{BODY}\n[[WATCH: x]]{gap}[[RECIPIENT:ASKER]]"
    m = figurative._TAIL_TAG_RE.search(text)
    assert m is not None
    assert text[: m.start()] == BODY


@pytest.mark.parametrize("gap", GAPS)
def test_handed_off_sees_watch_before_recipient_gap(gap: str) -> None:
    assert handed_off(f"{BODY}\n\n[[WATCH: x 확인]]{gap}[[RECIPIENT:ASKER]]")


def test_unregistered_watch_is_not_published_as_text() -> None:
    cleaned, dropped = strip_control_tags(f"{BODY}\n\n[[WATCH: x 확인]]\n\n[[RECIPIENT:ASKER]]")
    assert "[[" not in cleaned
    assert dropped


@pytest.mark.parametrize("pattern", [WATCH_RE, CORE_RECIPIENT_TAG, mentions.RECIPIENT_TAG])
def test_long_star_runs_do_not_blow_up(pattern) -> None:
    started = time.perf_counter()
    pattern.search("*" * 40000 + "[[RECIPIENT:ASKER" + "*" * 40000)
    assert time.perf_counter() - started < 0.5


def test_midline_bold_recipient_is_not_swallowed_as_a_wrapped_tag() -> None:
    m = CORE_RECIPIENT_TAG.search("본문 설명 **[[RECIPIENT:ASKER]]**")
    assert m is None or m.group("lead") is None


def test_midline_bold_watch_is_taken_with_its_wrapper() -> None:
    text = "본문 설명 **[[WATCH: x]]**"
    m = WATCH_RE.search(text)
    assert m is not None and m.group("lead") == "**"
    assert text[: m.start()].rstrip() == "본문 설명"


def test_long_blank_runs_do_not_blow_up_watch() -> None:
    started = time.perf_counter()
    WATCH_RE.search("\n \n" * 20000 + "[[WATCH: x")
    figurative._TAIL_TAG_RE.search("\n \n" * 20000 + "x")
    assert time.perf_counter() - started < 0.5


STALLING_INPUTS = [
    "본문\n[[WATCH: x]]\n" + "[[A]]   \n" * 20 + "끝",
    "본문\n[[RECIPIENT:OWNER]]\n" + "[[A]]   \n" * 20 + "끝",
    "본문\n[[WATCH: x]]" + " " * 5000 + "\n끝",
    "본문\n[[RECIPIENT:OWNER]]" + " " * 5000 + "\n끝",
    "본문" + " " * 5000 + "끝",
]


@pytest.mark.parametrize("pattern", [WATCH_RE, CORE_RECIPIENT_TAG, mentions.RECIPIENT_TAG])
@pytest.mark.parametrize("text", STALLING_INPUTS)
def test_padded_tag_lines_finish_within_budget(pattern, text: str) -> None:
    started = time.perf_counter()
    pattern.search(text)
    assert time.perf_counter() - started < 0.05


@pytest.mark.parametrize("pattern", [WATCH_RE, CORE_RECIPIENT_TAG, mentions.RECIPIENT_TAG])
def test_padded_trailing_tags_still_match(pattern) -> None:
    tag = "[[WATCH: x]]" if pattern is WATCH_RE else "[[RECIPIENT:OWNER]]"
    m = pattern.search(f"본문\n{tag}  \n  [[NOWATCH]]  \n\n  [[A]]  \n")
    assert m is not None
    assert m.group("trailing").count("[[") == 2
