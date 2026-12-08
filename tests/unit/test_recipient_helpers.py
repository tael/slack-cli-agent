"""Recipient tag helpers: pick_recipient_tag and missing_recipient_prompt."""

from __future__ import annotations

from slack_cli_agent.core.markers import missing_recipient_prompt, pick_recipient_tag


class Test표식_고르기:
    def test_표식이_하나면_그_표식을_돌려준다(self) -> None:
        assert pick_recipient_tag("확인했습니다.\n[[RECIPIENT:OWNER]]") == "[[RECIPIENT:OWNER]]"

    def test_봇_표식도_아이디째_돌려준다(self) -> None:
        assert pick_recipient_tag("검토했습니다.\n[[RECIPIENT:BOT:U123ABC]]") == (
            "[[RECIPIENT:BOT:U123ABC]]"
        )

    def test_표식이_없으면_None(self) -> None:
        assert pick_recipient_tag("그냥 평범한 답변입니다.") is None

    def test_빈_입력도_None(self) -> None:
        assert pick_recipient_tag("") is None
        assert pick_recipient_tag(None) is None  # type: ignore[arg-type]

    def test_서로_다른_표식이_둘이면_None(self) -> None:
        text = "앞줄 [[RECIPIENT:OWNER]]\n뒷줄 [[RECIPIENT:ASKER]]"
        assert pick_recipient_tag(text) is None

    def test_같은_표식이_둘이면_그_표식을_돌려준다(self) -> None:
        text = "[[RECIPIENT:ASKER]] 그리고 또 [[RECIPIENT:ASKER]]"
        assert pick_recipient_tag(text) == "[[RECIPIENT:ASKER]]"


class Test재요청_지시문:
    def test_표식_세_선택지를_안내한다(self) -> None:
        prompt = missing_recipient_prompt()
        assert "[[RECIPIENT:ASKER]]" in prompt
        assert "[[RECIPIENT:OWNER]]" in prompt
        assert "RECIPIENT:BOT" in prompt

    def test_본문을_다시_쓰지_말라고_한다(self) -> None:
        # A rerun receives only the marker; if the body changed, the previous turn's send could repeat.
        prompt = missing_recipient_prompt()
        assert "본문" in prompt

    def test_조직_고정값을_담지_않는다(self) -> None:
        prompt = missing_recipient_prompt()
        assert "오너" not in prompt
