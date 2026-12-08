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


class Test표식_표기:
    def test_기본_표식은_이중_대괄호다(self) -> None:
        assert SILENT_MARK == "[[침묵]]"

    def test_레거시_표식은_단일_대괄호다(self) -> None:
        assert SILENT_MARK_LEGACY == "[침묵]"


class Test접두_일치:

    def test_표식만_있으면_침묵이다(self) -> None:
        assert is_silent(SILENT_MARK) is True

    def test_레거시_표식만_있어도_침묵이다(self) -> None:
        assert is_silent(SILENT_MARK_LEGACY) is True

    def test_표식_뒤에_사유가_붙어도_침묵이다(self) -> None:
        assert is_silent(f"{SILENT_MARK} 부를 이유가 없어 보입니다") is True

    def test_앞뒤_공백은_무시한다(self) -> None:
        assert is_silent(f"\n\n  {SILENT_MARK}\n") is True


class Test줄단위_판정:
    """A line consisting only of the marker, anywhere in the body, means silent."""

    def test_설명_문장_뒤_독립된_줄의_표식도_침묵이다(self) -> None:
        body = (
            "이 호출은 메타몽을 부르는 말이에요. 마메치가 나설 자리가 아니에요.\n\n"
            f"{SILENT_MARK}"
        )
        assert is_silent(body) is True

    def test_레거시_표식도_독립된_줄이면_침묵이다(self) -> None:
        body = f"설명 문장입니다.\n{SILENT_MARK_LEGACY}"
        assert is_silent(body) is True

    def test_표식_줄_앞뒤_공백은_무시한다(self) -> None:
        body = f"설명입니다.\n   {SILENT_MARK}   \n"
        assert is_silent(body) is True

    def test_같은_줄에_다른_글자가_있으면_침묵이_아니다(self) -> None:
        body = f"답하지 않을 때는 {SILENT_MARK} 를 씁니다"
        assert is_silent(body) is False

    def test_표식을_언급만_하는_설명은_침묵이_아니다(self) -> None:
        """A marker at line start matches by prefix first, so test it quoted mid-body instead."""
        body = f"답하지 않을 때는 {SILENT_MARK} 표식을 쓴다."
        assert is_silent(body) is False


class Test코드펜스_예외:

    def test_코드블록_안의_표식_단독_줄은_침묵이_아니다(self) -> None:
        body = f"예시입니다.\n```\n{SILENT_MARK}\n```\n설명을 더 답니다."
        assert is_silent(body) is False

    def test_코드블록_밖의_표식_단독_줄은_여전히_침묵이다(self) -> None:
        body = f"```\n예시\n```\n\n{SILENT_MARK}"
        assert is_silent(body) is True

    def test_닫히지_않은_펜스_뒤는_코드로_본다(self) -> None:
        body = f"```\n{SILENT_MARK}"
        assert is_silent(body) is False


class Test빈_본문:
    def test_빈_문자열은_침묵이_아니다(self) -> None:
        assert is_silent("") is False

    def test_공백만_있어도_침묵이_아니다(self) -> None:
        assert is_silent("   \n  ") is False


class TestAskSection:
    def test_항상_적용된다(self) -> None:
        section = AskSection()
        assert section.applies_to(_ctx()) is True

    def test_postmortem_에서는_빠진다(self) -> None:
        section = AskSection()
        assert section.applies_to(_ctx(postmortem=True)) is False

    def test_debug_trace_에서는_빠진다(self) -> None:
        section = AskSection()
        assert section.applies_to(_ctx(debug_trace=True)) is False

    def test_format_review_에서는_빠진다(self) -> None:
        section = AskSection()
        assert section.applies_to(_ctx(format_review=True)) is False

    def test_ASK_표식_설명을_담은_안내문을_낸다(self) -> None:
        section = AskSection()
        text = section.render(_ctx())
        assert "[[ASK]]" in text


class TestWorkStyleSection:
    def test_보통_턴에는_적용된다(self) -> None:
        assert WorkStyleSection().applies_to(_ctx()) is True

    def test_돌아보는_턴에서는_빠진다(self) -> None:
        for flag in ("postmortem", "debug_trace", "format_review"):
            assert WorkStyleSection().applies_to(_ctx(**{flag: True})) is False

    def test_스크립트_1회_실행과_묶어_부르기를_담는다(self) -> None:
        text = WorkStyleSection().render(_ctx())
        assert "스크립트" in text
        assert "1회 실행" in text
        assert "한 응답에 함께" in text

    def test_번호_조회는_정확_일치_컬럼_하나로_한다(self) -> None:
        text = WorkStyleSection().render(_ctx())
        assert "컬럼 하나에 `=`" in text
        assert "OR" in text
        assert "기간 조건" in text

    def test_연관_조회는_한_Bash_에_묶는다(self) -> None:
        text = WorkStyleSection().render(_ctx())
        assert "한 Bash 에 모두 묶어" in text
        assert "SHOW COLUMNS" in text
        assert "JOIN" in text

    def test_짧게_유지한다(self) -> None:
        # This instruction is re-sent every turn, so keep it to a few lines.
        text = WorkStyleSection().render(_ctx())
        assert len(text.encode("utf-8")) < 1900


def test_작업_방식_지침에_코드_용어_표기가_붙는다() -> None:
    text = WorkStyleSection().render(_ctx())
    assert "escape hatch 는 예외" in text
