"""What an internal failure tells the asker — core/failure_notice.py."""

from __future__ import annotations

from slack_cli_agent.core.errors import MissingPromptError
from slack_cli_agent.core.failure_notice import failure_notice

TS = "1796650103.587419"


class Test사유문구:
    def test_처리하지_못했다고_알린다(self) -> None:
        notice = failure_notice(RuntimeError("어딘가 고장"), ts=TS, source_changed=False)

        assert "처리하지 못했습니다" in notice

    def test_예외_원문은_담지_않는다(self) -> None:
        """An arbitrary exception string can carry a path, a query or a credential."""
        exc = MissingPromptError("프롬프트 파일을 읽지 못했다: /Users/someone/.state/prompts/x.md")

        notice = failure_notice(exc, ts=TS, source_changed=False)

        assert "/Users/someone" not in notice
        assert "x.md" not in notice

    def test_예외_클래스_이름도_담지_않는다(self) -> None:
        notice = failure_notice(MissingPromptError("없다"), ts=TS, source_changed=False)

        assert "MissingPromptError" not in notice

    def test_설정_오류는_재기동이_필요하다고_알린다(self) -> None:
        """ConfigError means every later request fails the same way until a restart."""
        notice = failure_notice(MissingPromptError("없다"), ts=TS, source_changed=False)

        assert "재기동" in notice

    def test_설정_오류가_아니면_재기동을_말하지_않는다(self) -> None:
        notice = failure_notice(RuntimeError("일시 고장"), ts=TS, source_changed=False)

        assert "재기동" not in notice

    def test_기동_뒤_설치물이_바뀌면_그것을_알린다(self) -> None:
        notice = failure_notice(RuntimeError("고장"), ts=TS, source_changed=True)

        assert "설치물" in notice
        assert "재기동" in notice

    def test_요청_식별자를_담아_로그를_찾게_한다(self) -> None:
        notice = failure_notice(RuntimeError("고장"), ts=TS, source_changed=False)

        assert TS in notice

    def test_서식_문자를_넣지_않는다(self) -> None:
        """Posted to both rich and plain channels, so markup would show as literals."""
        notice = failure_notice(MissingPromptError("없다"), ts=TS, source_changed=True)

        assert "*" not in notice
        assert "`" not in notice
