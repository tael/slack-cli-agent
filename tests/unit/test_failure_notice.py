"""What an internal failure tells the asker — core/failure_notice.py."""

from __future__ import annotations

from slack_cli_agent.core.errors import MissingPromptError
from slack_cli_agent.core.failure_notice import failure_notice

TS = "1796650103.587419"


class TestReasonPhrasing:
    def test_reports_it_could_not_be_processed(self) -> None:
        notice = failure_notice(RuntimeError("어딘가 고장"), ts=TS, source_changed=False)

        assert "처리하지 못했습니다" in notice

    def test_exception_original_text_is_not_carried(self) -> None:
        """An arbitrary exception string can carry a path, a query or a credential."""
        exc = MissingPromptError("프롬프트 파일을 읽지 못했다: /Users/someone/.state/prompts/x.md")

        notice = failure_notice(exc, ts=TS, source_changed=False)

        assert "/Users/someone" not in notice
        assert "x.md" not in notice

    def test_exception_class_name_is_not_carried_either(self) -> None:
        notice = failure_notice(MissingPromptError("없다"), ts=TS, source_changed=False)

        assert "MissingPromptError" not in notice

    def test_config_error_says_restart_is_needed(self) -> None:
        """ConfigError means every later request fails the same way until a restart."""
        notice = failure_notice(MissingPromptError("없다"), ts=TS, source_changed=False)

        assert "재기동" in notice

    def test_non_config_error_does_not_mention_restart(self) -> None:
        notice = failure_notice(RuntimeError("일시 고장"), ts=TS, source_changed=False)

        assert "재기동" not in notice

    def test_reports_when_installed_artifact_changes_after_startup(self) -> None:
        notice = failure_notice(RuntimeError("고장"), ts=TS, source_changed=True)

        assert "설치물" in notice
        assert "재기동" in notice

    def test_carries_request_identifier_so_log_can_be_found(self) -> None:
        notice = failure_notice(RuntimeError("고장"), ts=TS, source_changed=False)

        assert TS in notice

    def test_does_not_insert_format_characters(self) -> None:
        """Posted to both rich and plain channels, so markup would show as literals."""
        notice = failure_notice(MissingPromptError("없다"), ts=TS, source_changed=True)

        assert "*" not in notice
        assert "`" not in notice
