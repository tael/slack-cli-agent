"""is_silent() tests.

Silent means the body starts with the marker or any standalone line is only the marker.
Lines inside code fences are skipped. The double-bracket marker is canonical; the legacy
single-bracket form is still accepted.
"""

from __future__ import annotations

from pathlib import Path

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.prompt.library import PromptLibrary
from slack_cli_agent.prompt.sections import (
    SILENT_MARK,
    SILENT_MARK_LEGACY,
    AskSection,
    CompositionContext,
    ParallelToolCallsSection,
    WorkStyleSection,
    is_silent,
)

_PRINCIPAL = Principal(user_id="U1", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False)


def _ctx(**overrides: object) -> CompositionContext:
    base: dict[str, object] = {
        "principal": _PRINCIPAL,
        # The package-bundled defaults are enough — ASK_NOTE ships there and
        # this test doesn't need a profile-specific override.
        "library": PromptLibrary(Path("/does/not/exist")),
    }
    base.update(overrides)
    return CompositionContext(**base)  # type: ignore[arg-type]


class TestMarkerNotation:
    def test_default_marker_is_double_brackets(self) -> None:
        assert SILENT_MARK == "[[침묵]]"

    def test_the_legacy_marker_is_a_single_bracket(self) -> None:
        assert SILENT_MARK_LEGACY == "[침묵]"


class TestPrefixMatch:

    def test_silence_when_only_the_marker_exists(self) -> None:
        assert is_silent(SILENT_MARK) is True

    def test_a_legacy_marker_alone_is_silent(self) -> None:
        assert is_silent(SILENT_MARK_LEGACY) is True

    def test_silence_even_with_a_reason_attached_after_the_marker(self) -> None:
        assert is_silent(f"{SILENT_MARK} 부를 이유가 없어 보입니다") is True

    def test_surrounding_whitespace_is_ignored(self) -> None:
        assert is_silent(f"\n\n  {SILENT_MARK}\n") is True


class TestLineLevelVerdict:
    """A line consisting only of the marker, anywhere in the body, means silent."""

    def test_marker_on_its_own_line_after_description_sentence_is_also_silence(self) -> None:
        body = (
            "이 호출은 메타몽을 부르는 말이에요. 마메치가 나설 자리가 아니에요.\n\n"
            f"{SILENT_MARK}"
        )
        assert is_silent(body) is True

    def test_a_legacy_marker_on_its_own_line_is_silent(self) -> None:
        body = f"설명 문장입니다.\n{SILENT_MARK_LEGACY}"
        assert is_silent(body) is True

    def test_ignores_whitespace_around_the_marker_line(self) -> None:
        body = f"설명입니다.\n   {SILENT_MARK}   \n"
        assert is_silent(body) is True

    def test_other_characters_on_same_line_means_not_silence(self) -> None:
        body = f"답하지 않을 때는 {SILENT_MARK} 를 씁니다"
        assert is_silent(body) is False

    def test_an_explanation_that_merely_mentions_the_marker_is_not_silence(self) -> None:
        """A marker at line start matches by prefix first, so test it quoted mid-body instead."""
        body = f"답하지 않을 때는 {SILENT_MARK} 표식을 쓴다."
        assert is_silent(body) is False


class TestCodeFenceException:

    def test_marker_only_line_in_code_block_is_not_silence(self) -> None:
        body = f"예시입니다.\n```\n{SILENT_MARK}\n```\n설명을 더 답니다."
        assert is_silent(body) is False

    def test_marker_only_line_outside_code_block_is_still_silence(self) -> None:
        body = f"```\n예시\n```\n\n{SILENT_MARK}"
        assert is_silent(body) is True

    def test_after_an_unclosed_fence_is_seen_as_code(self) -> None:
        body = f"```\n{SILENT_MARK}"
        assert is_silent(body) is False


class TestEmptyBody:
    def test_empty_string_is_not_silence(self) -> None:
        assert is_silent("") is False

    def test_whitespace_only_is_not_silence(self) -> None:
        assert is_silent("   \n  ") is False


class TestAskSection:
    def test_always_applies(self) -> None:
        section = AskSection()
        assert section.applies_to(_ctx()) is True

    def test_is_excluded_from_postmortem(self) -> None:
        section = AskSection()
        assert section.applies_to(_ctx(postmortem=True)) is False

    def test_dropped_from_debug_trace(self) -> None:
        section = AskSection()
        assert section.applies_to(_ctx(debug_trace=True)) is False

    def test_dropped_from_format_review(self) -> None:
        section = AskSection()
        assert section.applies_to(_ctx(format_review=True)) is False

    def test_emits_guidance_text_explaining_ask_marker(self) -> None:
        section = AskSection()
        text = section.render(_ctx())
        assert "[[ASK]]" in text


class TestWorkStyleSection:
    def test_applies_to_normal_turn(self) -> None:
        assert WorkStyleSection().applies_to(_ctx()) is True

    def test_dropped_in_the_review_turn(self) -> None:
        for flag in ("postmortem", "debug_trace", "format_review"):
            assert WorkStyleSection().applies_to(_ctx(**{flag: True})) is False

    def test_includes_script_single_run_and_bundled_calls(self) -> None:
        text = WorkStyleSection().render(_ctx())
        assert "스크립트" in text
        assert "1회 실행" in text
        assert "한 Bash 에 모두 묶어" in text

    def test_does_not_repeat_the_parallel_calls_rule(self) -> None:
        # The rule lives in ParallelToolCallsSection only.
        assert "한 응답에 함께" not in WorkStyleSection().render(_ctx())

    def test_the_number_lookup_uses_one_exact_match_column(self) -> None:
        text = WorkStyleSection().render(_ctx())
        assert "컬럼 하나에 `=`" in text
        assert "OR" in text
        assert "기간 조건" in text

    def test_related_lookups_are_bundled_in_one_bash(self) -> None:
        text = WorkStyleSection().render(_ctx())
        assert "한 Bash 에 모두 묶어" in text
        assert "SHOW COLUMNS" in text
        assert "JOIN" in text

    def test_keeps_it_short(self) -> None:
        # This instruction is re-sent every turn, so keep it to a few lines.
        text = WorkStyleSection().render(_ctx())
        assert len(text.encode("utf-8")) < 1900


class TestParallelToolCallsSection:
    def test_bundled_note_carries_the_rule_and_the_dependency_limit(self) -> None:
        text = ParallelToolCallsSection().render(_ctx())
        assert "independent" in text
        assert "simultaneously" in text
        assert "Only batch tool calls that are independent" in text

    def test_dropped_in_aside_and_chat_turns(self) -> None:
        for flag in ("postmortem", "debug_trace", "format_review"):
            assert ParallelToolCallsSection().applies_to(_ctx(**{flag: True})) is False
        assert ParallelToolCallsSection().applies_to(_ctx(channel_mode="chat")) is False
        assert ParallelToolCallsSection().applies_to(_ctx()) is True


def test_code_term_notation_attached_to_work_method_guideline() -> None:
    text = WorkStyleSection().render(_ctx())
    assert "escape hatch 는 예외" in text
