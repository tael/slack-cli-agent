
from __future__ import annotations

import json
from pathlib import Path

import pytest

from slack_cli_agent.admin.command import AdminCommand, AdminContext, AdminResult
from slack_cli_agent.admin.commands import (
    ChannelListCommand,
    EngineStatusCommand,
    HelpCommand,
    InflightStatusCommand,
)
from slack_cli_agent.admin.defaults import default_admin_commands
from slack_cli_agent.admin.router import AdminRouter
from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.config.channel import ChannelRegistry
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.observability.notices import NoticeCatalog


def make_profile(tmp_path: Path) -> Profile:
    return Profile.from_dict(
        {
            "name": "example",
            "display_name": "예시봇",
            "primary_engine": {"type": "claude", "binary": "claude", "model": "m"},
            "owner_user_id": "U_OWNER",
            "troubleshoot_channel": "C1",
            "state_dir": str(tmp_path / "state"),
        }
    )


def make_context(
    tmp_path: Path,
    *,
    trust: TrustLevel = TrustLevel.OWNER,
    channel: str = "C1",
    channels_path: Path | None = None,
) -> AdminContext:
    profile = make_profile(tmp_path)
    registry = ChannelRegistry(channels_path or (tmp_path / "channels.json"))
    principal = Principal(user_id="U_OWNER", channel=channel, trust=trust, is_direct_message=False)
    return AdminContext(principal=principal, channel=channel, thread_ts="1.0", channels=registry, profile=profile)




class TestAdminCommandContract:
    def test_abc_cannot_be_instantiated_directly(self) -> None:
        with pytest.raises(TypeError):
            AdminCommand()  # type: ignore[abstract]

    def test_default_required_trust_grade_is_owner(self) -> None:
        class _Cmd(AdminCommand):
            name = "x"

            def matches(self, text: str) -> bool:
                return False

            def execute(self, ctx: AdminContext) -> AdminResult:
                return AdminResult(message="")

        assert _Cmd.required_trust is TrustLevel.OWNER


class TestAdminResult:
    def test_default_is_applied_true(self) -> None:
        assert AdminResult(message="x").applied is True




class _EchoCommand(AdminCommand):
    name = "echo"
    usage = "에코"
    description = "말한 것을 그대로 돌려준다"
    required_trust = TrustLevel.TRUSTED

    def matches(self, text: str) -> bool:
        return text.strip() == "에코"

    def execute(self, ctx: AdminContext) -> AdminResult:
        return AdminResult(message="에코 응답")


class TestAdminRouter:
    def test_without_a_matching_command_it_is_none(self, tmp_path: Path) -> None:
        router = AdminRouter([_EchoCommand()])
        result = router.dispatch("아무 말", make_context(tmp_path))
        assert result is None

    def test_executes_when_permission_is_sufficient(self, tmp_path: Path) -> None:
        router = AdminRouter([_EchoCommand()])
        ctx = make_context(tmp_path, trust=TrustLevel.TRUSTED)
        result = router.dispatch("에코", ctx)
        assert result is not None
        assert result.applied is True
        assert result.message == "에코 응답"

    def test_rejects_without_executing_when_permission_is_insufficient(self, tmp_path: Path) -> None:
        router = AdminRouter([_EchoCommand()])
        ctx = make_context(tmp_path, trust=TrustLevel.GENERAL)
        result = router.dispatch("에코", ctx)
        assert result is not None
        assert result.applied is False

    def test_owner_also_uses_trusted_requirement_command(self, tmp_path: Path) -> None:
        router = AdminRouter([_EchoCommand()])
        ctx = make_context(tmp_path, trust=TrustLevel.OWNER)
        result = router.dispatch("에코", ctx)
        assert result is not None
        assert result.applied is True




class TestHelpCommand:
    @pytest.mark.parametrize("text", ["도움말", "help", "명령어"])
    def test_accepts_all_these_shapes(self, text: str) -> None:
        assert HelpCommand().matches(text) is True

    def test_bot_display_name_is_included(self, tmp_path: Path) -> None:
        result = HelpCommand().execute(make_context(tmp_path))
        assert "예시봇" in result.message

    def test_guides_all_registered_commands(self, tmp_path: Path) -> None:
        """A fixed help text would hide newly added commands; output what is actually registered."""
        router = AdminRouter([HelpCommand(), _EchoCommand()])
        result = router.dispatch("도움말", make_context(tmp_path))
        assert result is not None
        assert "에코" in result.message
        assert "말한 것을 그대로 돌려준다" in result.message


class TestApplicationHelpCoverage:
    def test_guidance_has_all_actual_commands(self, tmp_path: Path) -> None:
        """A new admin command missing from the help is unknown to users."""
        commands = default_admin_commands(NoticeCatalog())
        result = AdminRouter(commands).dispatch("도움말", make_context(tmp_path))
        assert result is not None
        for command in commands:
            assert command.usage in result.message, command.name




class TestChannelListCommand:
    def test_says_so_if_there_are_no_registered_channels(self, tmp_path: Path) -> None:
        ctx = make_context(tmp_path)
        result = ChannelListCommand().execute(ctx)
        assert "등록된 채널이 없습니다" in result.message

    def test_lists_the_registered_channels(self, tmp_path: Path) -> None:
        channels_path = tmp_path / "channels.json"
        channels_path.write_text(
            json.dumps({"C1": {"mode": "agent_coach", "chat": "active"}}),
            encoding="utf-8",
        )
        ctx = make_context(tmp_path, channels_path=channels_path)
        result = ChannelListCommand().execute(ctx)
        assert "C1" in result.message
        assert "코치" in result.message
        assert "많음" in result.message

    def test_shows_naming_policy_and_session_unit_together(self, tmp_path: Path) -> None:
        channels_path = tmp_path / "channels.json"
        channels_path.write_text(
            json.dumps({
                "C1": {"answer_unaddressed": True, "session_scope": "channel"},
                "C2": {"answer_unaddressed": False},
            }),
            encoding="utf-8",
        )
        ctx = make_context(tmp_path, channels_path=channels_path)
        result = ChannelListCommand().execute(ctx)
        assert "호명 : 없어도 답함, 세션 : 채널" in result.message
        assert "호명 : 불러야 답함, 세션 : 스레드" in result.message




class TestEngineStatusCommand:
    def test_with_no_switch_record_there_is_no_switch(self, tmp_path: Path) -> None:
        ctx = make_context(tmp_path)
        result = EngineStatusCommand().execute(ctx)
        assert "전환 : 없음" in result.message
        assert "claude" in result.message

    def test_with_a_switch_record_the_approval_state_is_shown(self, tmp_path: Path) -> None:
        ctx = make_context(tmp_path)
        ctx.profile.paths.root.mkdir(parents=True)
        ctx.profile.paths.engine_state.write_text(
            json.dumps({"engine": "codex", "approval": "approved", "detail": "한도 소진"}),
            encoding="utf-8",
        )
        result = EngineStatusCommand().execute(ctx)
        assert "codex" in result.message
        assert "승인됨" in result.message
        assert "한도 소진" in result.message




class TestInflightStatusCommand:
    def _write_snapshot(self, ctx: AdminContext, data: dict) -> None:
        ctx.profile.paths.root.mkdir(parents=True, exist_ok=True)
        ctx.profile.paths.state_snapshot.write_text(
            json.dumps(data), encoding="utf-8"
        )

    def test_tells_it_is_absent_if_no_state_file(self, tmp_path: Path) -> None:
        ctx = make_context(tmp_path)
        result = InflightStatusCommand().execute(ctx)
        assert "상태 파일이 아직 없습니다" in result.message

    def test_no_in_progress_requests_reports_none(self, tmp_path: Path) -> None:
        ctx = make_context(tmp_path)
        self._write_snapshot(ctx, {"written_at": 100.0, "active": []})
        result = InflightStatusCommand(now=lambda: 100.0).execute(ctx)
        assert "처리 중인 요청이 없습니다" in result.message

    def test_shows_in_progress_requests_with_channel_ts_elapsed(self, tmp_path: Path) -> None:
        ctx = make_context(tmp_path)
        self._write_snapshot(
            ctx,
            {
                "written_at": 100.0,
                "active": [{"channel": "C9", "ts": "7.7", "elapsed_sec": 42.0}],
            },
        )
        result = InflightStatusCommand(now=lambda: 103.0).execute(ctx)
        assert "C9:7.7" in result.message
        assert "경과 42초" in result.message
        assert "3초 전 기준" in result.message

    def test_corrupted_state_file_is_treated_as_absent(self, tmp_path: Path) -> None:
        ctx = make_context(tmp_path)
        ctx.profile.paths.root.mkdir(parents=True, exist_ok=True)
        ctx.profile.paths.state_snapshot.write_text("{깨진", encoding="utf-8")
        result = InflightStatusCommand().execute(ctx)
        assert "상태 파일이 아직 없습니다" in result.message

    def test_the_help_includes_the_handling_status(self) -> None:
        router = AdminRouter(default_admin_commands(NoticeCatalog()))
        assert "처리 현황" in router.help_text()

    def test_processing_status_command_is_registered_in_default_list(self) -> None:
        commands = default_admin_commands(NoticeCatalog())
        assert any(isinstance(c, InflightStatusCommand) for c in commands)


class TestChannelListShowsNames:
    """Shows the stored channel name and falls back to the channel ID only when there is none.

    An ID alone does not tell a person which channel it is.
    """

    def test_named_uses_the_name(self, tmp_path: Path) -> None:
        channels_path = tmp_path / "channels.json"
        channels_path.write_text(
            json.dumps({"C1": {"name": "일반", "mode": "private"}}), encoding="utf-8"
        )
        ctx = make_context(tmp_path, channels_path=channels_path)
        result = ChannelListCommand().execute(ctx)
        assert "- 일반" in result.message
        assert "- C1" not in result.message

    def test_falls_back_to_channel_id_when_nameless(self, tmp_path: Path) -> None:
        channels_path = tmp_path / "channels.json"
        channels_path.write_text(json.dumps({"C1": {"mode": "private"}}), encoding="utf-8")
        ctx = make_context(tmp_path, channels_path=channels_path)
        result = ChannelListCommand().execute(ctx)
        assert "- C1" in result.message


class TestSettingsErrorReportedToUser:
    """A command stopped by an unreadable config must still answer the user; silence looks like success."""

    class _raising_command(AdminCommand):
        name = "터짐"
        usage = "터짐"
        description = "설정 오류를 낸다"
        required_trust = TrustLevel.TRUSTED

        def matches(self, text: str) -> bool:
            return text.strip() == "터짐"

        def execute(self, ctx: AdminContext) -> AdminResult:
            raise ConfigError("채널 설정을 읽지 못해 쓰기를 멈춘다 : /경로")

    def test_config_error_carries_reason_back(self, tmp_path: Path) -> None:
        router = AdminRouter([self._raising_command()])
        ctx = make_context(tmp_path, trust=TrustLevel.TRUSTED)

        result = router.dispatch("터짐", ctx)

        assert result is not None
        assert result.applied is False
        assert "채널 설정을 읽지 못해" in result.message
