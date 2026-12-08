"""Tests for PostmortemTask in review/postmortem.py.

Prompt and header text copy the literals of the original _run_postmortem(). Expected values of
missing_split_prompt() come from running the original function (AST-extracted) in a namespace
with POSTMORTEM_SPLIT injected.
"""

from __future__ import annotations

from typing import Any

from review_support import assert_header_is_one_table

from slack_cli_agent.review.base import ReviewTarget
from slack_cli_agent.review.postmortem import PostmortemTask


def make_task(**overrides) -> PostmortemTask:
    kwargs: dict[str, Any] = {
        "ledger": None,
        "message_lookup": None,
        "transcript": None,
        "answer_finder": None,
        "reactions": None,
        "permalinks": None,
        "publisher": None,
        "engine": None,
        "troubleshoot_channel": "TS",
        "bot_display_name": "테스트봇",
        "code_dir": "/code",
        "persona_dir": "/persona",
    }
    kwargs.update(overrides)
    return PostmortemTask(**kwargs)


class TestClassVariables:
    def test_log_name_is_postmortem(self) -> None:
        assert PostmortemTask.log_name == "postmortem"

    def test_retries_when_no_divider(self) -> None:
        task = make_task()
        assert task.retry_on_missing_split() is True


class TestPrompt:
    def test_contains_the_transcript_and_the_pointed_out_response(self) -> None:
        task = make_task()
        target = ReviewTarget(channel="C1", ts="1.1", by_user="U1", channel_name="회의방", rich=True)
        prompt = task.build_prompt(target, transcript="[대화록]", flagged="지목한 답변", question="")
        assert "회의방" in prompt
        assert "[대화록]" in prompt
        assert "지목한 답변" in prompt
        assert "테스트봇" in prompt
        assert "/code" in prompt
        assert "/persona" in prompt
        assert "그 답을 부른 요청" not in prompt

    def test_includes_request_that_called_that_reply_together(self) -> None:
        task = make_task()
        target = ReviewTarget(channel="C1", ts="1.1", by_user="U1", channel_name="회의방", rich=True)
        prompt = task.build_prompt(target, transcript="[대화록]", flagged="답변", question="원 질문")
        assert "그 답을 부른 요청" in prompt
        assert "원 질문" in prompt


class TestHeader:
    def test_shows_model_and_duration_when_execution_record_exists(self) -> None:
        task = make_task()
        target = ReviewTarget(channel="C1", ts="1.1", by_user="U1", channel_name="회의방", rich=True)
        record = {"model": "opus", "effort": "high", "elapsed": 12.3, "num_turns": 4}
        header = task.build_header(target, record, "https://slack/x")
        assert header.startswith("# 부검 : 회의방\n")
        assert "opus / high" in header
        assert "12.3초, 4턴" in header
        assert "https://slack/x" in header
        assert "<@U1>" in header

    def test_says_not_found_when_no_execution_record(self) -> None:
        task = make_task()
        target = ReviewTarget(channel="C1", ts="1.1", by_user="U1", channel_name="회의방", rich=True)
        header = task.build_header(target, None, "")
        assert "감사 기록에서 이 답변을 찾지 못해 뺐습니다" in header

    def test_the_pointer_is_shown_in_a_form_inside_the_table(self) -> None:
        task = make_task()
        target = ReviewTarget(channel="C1", ts="1.1", by_user="U1", channel_name="회의방", rich=True)
        header = task.build_header(target, {"model": "opus", "effort": "high"}, "https://slack/x")
        assert "| 지적한 사람 | <@U1> |" in header
        assert_header_is_one_table(header)


class TestRetryPromptWhenNoSeparator:
    def test_missing_split_prompt_equals_the_source(self) -> None:
        task = make_task()
        assert task.missing_split_prompt() == (
            "방금 낸 부검에 `===상세===` 구분선이 없다.\n"
            "요약과 상세를 가르지 못해 그대로 올리면 채널이 긴 보고서로 덮인다.\n\n"
            "같은 내용을 시스템 프롬프트의 부검 형식대로 다시 쓴다.\n"
            "구분선 앞에는 요약을, 뒤에는 상세를 둔다.\n"
            "내용을 새로 지어내지 않는다. 방금 쓴 것을 형식에 맞춰 다시 담는다."
        )


class Test5WhyCheck:

    def test_returns_a_broken_5_why_as_a_problem(self) -> None:
        task = make_task()
        detail = "## 5 Why\n| 단계 | 물음 | 답 | 근거 |\n|---|---|---|---|\n| Why 1 | 왜 | 그냥 | |\n"
        assert task.content_problems(detail)

    def test_no_5_why_section_means_no_problem(self) -> None:
        assert make_task().content_problems("## 원인\n본문") == []

    def test_a_rewrite_that_loses_the_5_why_section_is_rejected(self) -> None:
        task = make_task()
        source = "## 5 Why\n| Why 1 | a | b | c |\n| Why 2 | d | e | f |\n"
        assert task.rewrite_rejected("## 원인\n본문", source)
        assert task.rewrite_rejected("## 5 Why 분석\n" + source.split("\n", 1)[1], source)
        assert not task.rewrite_rejected(source, source)

    def test_a_rewrite_that_keeps_only_the_title_and_drops_the_table_is_rejected(self) -> None:
        task = make_task()
        source = "## 5 Why\n| Why 1 | a | b | c |\n| Why 2 | d | e | f |\n"
        assert task.rewrite_rejected("## 5 Why\n원인을 특정하지 못했다.\n\n## 근본원인\n알 수 없다.", source)

    def test_a_rewrite_with_fewer_why_rows_is_rejected(self) -> None:
        task = make_task()
        source = "## 5 Why\n| Why 1 | a | b | c |\n| Why 2 | d | e | f |\n| Why 3 | g | h | i |\n"
        assert task.rewrite_rejected("## 5 Why\n| Why 1 | a | b | c |\n| Why 2 | d | e | f |\n", source)
        assert not task.rewrite_rejected(source + "| Why 4 | j | k | l |\n", source)

    def test_a_rewrite_request_uses_the_postmortem_divider(self) -> None:
        prompt = make_task().content_retry_prompt(["Why 2 의 근거 칸이 비어 있다."])
        assert "===상세===" in prompt
        assert "5 Why 가 사슬로 이어지지 않는다" in prompt

    def test_warning_header_states_5_why_not_passed(self) -> None:
        warning = make_task().content_warning(["가", "나"])
        assert warning.startswith("5 Why 점검을 통과하지 못했습니다.\n- 가\n- 나")
