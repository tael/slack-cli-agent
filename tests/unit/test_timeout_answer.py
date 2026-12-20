"""timeout_answer: the text a turn gives when the time limit cut it off."""

from __future__ import annotations

from slack_cli_agent.core.timeout_answer import PROGRESS_NONE, FirstAttempt, timeout_answer
from slack_cli_agent.engine.turn_progress import LAST_TEXT_MAX_CHARS, TurnProgress


def test_the_answer_is_never_empty() -> None:
    assert timeout_answer(None, None, "").strip()
    assert timeout_answer(900, None, "") == "900초 상한에 걸려 끊김.\n" + PROGRESS_NONE


def test_the_resume_note_ends_the_answer() -> None:
    progress = TurnProgress(last_text="", tool_counts=(("Read", 2),), tool_errors=0)
    assert timeout_answer(30, progress, "이어감") == "30초 상한에 걸려 끊김.\n끝낸 도구 호출 : Read 2\n이어감"


def test_last_words_lose_control_tag_lines_and_mentions() -> None:
    progress = TurnProgress(
        last_text="확인 중 <@U0BOT123> 에게 물어봄\n[[RECIPIENT:OWNER]]\n[[CONTINUE]]\n<!here> 끝",
        tool_counts=(), tool_errors=0,
    )
    answer = timeout_answer(30, progress, "")
    assert "[[" not in answer and "<@" not in answer and "<!" not in answer
    assert "> 확인 중 에게 물어봄" in answer and "> 끝" in answer


def test_last_words_made_only_of_tags_leave_no_empty_quote() -> None:
    progress = TurnProgress(last_text="[[CONTINUE]]", tool_counts=(("Read", 1),), tool_errors=0)
    assert timeout_answer(30, progress, "") == "30초 상한에 걸려 끊김.\n끝낸 도구 호출 : Read 1"


def test_a_retried_turn_shows_the_whole_wait_and_both_attempts_progress() -> None:
    first = FirstAttempt(900, TurnProgress(last_text="처음 말", tool_counts=(("Read", 3),), tool_errors=1))
    retry = TurnProgress(last_text="", tool_counts=(("Bash", 2),), tool_errors=0)
    assert timeout_answer(225, retry, "", first) == "\n".join([
        "새 세션 재시도도 상한에 걸려 끊김 (합계 1125초: 첫 시도 900초, 재시도 225초).",
        "첫 시도 마지막 말 :", "> 처음 말", "첫 시도 도구 호출 : Read 3 (오류 1건)",
        "재시도 도구 호출 : Bash 2",
    ])


def test_a_retried_turn_without_first_attempt_progress_says_so() -> None:
    answer = timeout_answer(225, None, "이어감", FirstAttempt(900, None))
    assert answer.splitlines()[1:] == ["첫 시도 진행 내역은 확인되지 않음.", PROGRESS_NONE, "이어감"]


def test_a_mention_or_tag_on_the_cut_line_is_cleaned_before_the_cut() -> None:
    mention = TurnProgress(last_text="가" * 494 + "<@U0EXAMPLE7> 확인 중입니다", tool_counts=(), tool_errors=0)
    tag = TurnProgress(last_text="가" * 488 + "\n[[WATCH: 배포 완료 확인]]", tool_counts=(), tool_errors=0)
    for progress in (mention, tag):
        answer = timeout_answer(30, progress, "")
        assert "<@" not in answer and "[[" not in answer


def test_a_long_last_text_is_cut_with_a_mark() -> None:
    answer = timeout_answer(30, TurnProgress(last_text="가" * 2000, tool_counts=(), tool_errors=0), "")
    quote = answer.splitlines()[2]
    assert len(quote) - len("> ") == LAST_TEXT_MAX_CHARS and quote.endswith("가…")


def test_a_cut_inside_a_code_fence_closes_the_fence() -> None:
    text = "```\n" + "가\n" * 400
    progress = TurnProgress(last_text=text, tool_counts=(("Read", 1),), tool_errors=0)
    answer = timeout_answer(30, progress, "이어감")
    assert answer.count("```") % 2 == 0 and answer.splitlines()[-2].startswith("끝낸 도구")


def test_last_words_made_only_of_tags_and_no_tools_say_no_progress() -> None:
    progress = TurnProgress(last_text="<@U0EXAMPLE7>", tool_counts=(), tool_errors=0)
    assert timeout_answer(30, progress, "") == "30초 상한에 걸려 끊김.\n" + PROGRESS_NONE


def test_a_triple_backtick_inside_a_line_is_not_a_fence() -> None:
    text = "가" * 300 + " ``` " + "나" * 400
    answer = timeout_answer(30, TurnProgress(last_text=text, tool_counts=(), tool_errors=0), "")
    assert not answer.rstrip().endswith("```")
