from __future__ import annotations

import json
from pathlib import Path

import pytest

from slack_cli_agent.admin.channel_commands import (
    ApiModeCommand,
    ChannelUnregisterCommand,
    ChatActiveCommand,
    ChatNormalCommand,
    ChatQuietCommand,
    CoachModeCommand,
    DefaultModeCommand,
    UnaddressedOffCommand,
    UnaddressedOnCommand,
)
from slack_cli_agent.admin.command import AdminContext
from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.config.channel import ChannelRegistry
from slack_cli_agent.config.profile import Profile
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
    channel: str = "C1",
    channels_path: Path | None = None,
    registered: bool = True,
) -> AdminContext:
    profile = make_profile(tmp_path)
    path = channels_path or (tmp_path / "channels.json")
    if channels_path is None and registered:
        path.write_text(json.dumps({channel: {"name": channel}}, ensure_ascii=False), encoding="utf-8")
    registry = ChannelRegistry(path)
    principal = Principal(user_id="U_OWNER", channel=channel, trust=TrustLevel.OWNER, is_direct_message=False)
    return AdminContext(principal=principal, channel=channel, thread_ts="1.0", channels=registry, profile=profile)


def read_channel(tmp_path: Path, channel: str = "C1") -> dict:
    path = tmp_path / "channels.json"
    return json.loads(path.read_text(encoding="utf-8"))[channel]




class TestChatActiveCommand:
    @pytest.mark.parametrize("text", ["말수 많게", "적극 모드", "말 많이", "수다 모드"])
    def test_accepts_all_source_aliases(self, text: str) -> None:
        cmd = ChatActiveCommand(NoticeCatalog())
        assert cmd.matches(text) is True

    def test_running_saves_chat_as_active(self, tmp_path: Path) -> None:
        ctx = make_context(tmp_path)
        cmd = ChatActiveCommand(NoticeCatalog())
        result = cmd.execute(ctx)
        assert read_channel(tmp_path)["chat"] == "active"
        assert result.applied is True
        assert result.message


class TestChatNormalCommand:
    @pytest.mark.parametrize("text", ["말수 보통", "기본 말수"])
    def test_accepts_all_source_aliases(self, text: str) -> None:
        cmd = ChatNormalCommand(NoticeCatalog())
        assert cmd.matches(text) is True

    def test_running_saves_chat_as_normal(self, tmp_path: Path) -> None:
        ctx = make_context(tmp_path)
        cmd = ChatNormalCommand(NoticeCatalog())
        cmd.execute(ctx)
        assert read_channel(tmp_path)["chat"] == "normal"


class TestChatQuietCommand:
    @pytest.mark.parametrize("text", ["말수 적게", "조용 모드", "조용히"])
    def test_accepts_all_source_aliases(self, text: str) -> None:
        cmd = ChatQuietCommand(NoticeCatalog())
        assert cmd.matches(text) is True

    def test_running_saves_chat_as_quiet(self, tmp_path: Path) -> None:
        ctx = make_context(tmp_path)
        cmd = ChatQuietCommand(NoticeCatalog())
        cmd.execute(ctx)
        assert read_channel(tmp_path)["chat"] == "quiet"


class TestChatCommandsAreMutuallyExclusive:
    def test_at_most_normal_at_least_does_not_take_the_phrase(self) -> None:
        cmd = ChatActiveCommand(NoticeCatalog())
        assert cmd.matches("말수 보통") is False
        assert cmd.matches("말수 적게") is False




class TestUnaddressedOnCommand:
    @pytest.mark.parametrize("text", ["끼어들기 허용", "끼어들기허용", "호명 없이 응답", "멘션 없이 응답"])
    def test_it_accepts_an_alias(self, text: str) -> None:
        assert UnaddressedOnCommand(NoticeCatalog()).matches(text) is True

    def test_running_turns_on_answer_unaddressed(self, tmp_path: Path) -> None:
        ctx = make_context(tmp_path)
        result = UnaddressedOnCommand(NoticeCatalog()).execute(ctx)
        assert read_channel(tmp_path)["answer_unaddressed"] is True
        assert result.applied is True
        assert result.message


class TestUnaddressedOffCommand:
    @pytest.mark.parametrize("text", ["멘션 전용", "멘션전용", "호명 전용", "불러야 답해"])
    def test_it_accepts_an_alias(self, text: str) -> None:
        assert UnaddressedOffCommand(NoticeCatalog()).matches(text) is True

    def test_already_on_channel_is_also_turned_off(self, tmp_path: Path) -> None:
        channels_path = tmp_path / "channels.json"
        channels_path.write_text(
            json.dumps({"C1": {"answer_unaddressed": True}}), encoding="utf-8"
        )
        ctx = make_context(tmp_path, channels_path=channels_path)
        UnaddressedOffCommand(NoticeCatalog()).execute(ctx)
        assert json.loads(channels_path.read_text(encoding="utf-8"))["C1"]["answer_unaddressed"] is False


class TestUnaddressedCommandsAreMutuallyExclusive:
    def test_allowed_command_does_not_get_the_dedicated_phrase(self) -> None:
        assert UnaddressedOnCommand(NoticeCatalog()).matches("멘션 전용") is False
        assert UnaddressedOffCommand(NoticeCatalog()).matches("끼어들기 허용") is False




class TestCoachModeCommand:
    @pytest.mark.parametrize("text", ["코치 모드", "코치모드", "에이전트 코치"])
    def test_it_accepts_an_alias(self, text: str) -> None:
        cmd = CoachModeCommand(NoticeCatalog())
        assert cmd.matches(text) is True

    def test_running_turns_on_config_matching_mode_and_mention_only(self, tmp_path: Path) -> None:
        ctx = make_context(tmp_path)
        cmd = CoachModeCommand(NoticeCatalog())
        result = cmd.execute(ctx)
        saved = read_channel(tmp_path)
        assert saved["mode"] == "agent_coach"
        assert saved["answer_unaddressed"] is False
        assert saved["light_context"] is True
        assert result.applied is True




class TestDefaultModeCommand:
    @pytest.mark.parametrize("text", ["기본 모드", "기본모드"])
    def test_it_accepts_an_alias(self, text: str) -> None:
        cmd = DefaultModeCommand(NoticeCatalog())
        assert cmd.matches(text) is True

    def test_running_saves_mode_as_private(self, tmp_path: Path) -> None:
        ctx = make_context(tmp_path)
        cmd = DefaultModeCommand(NoticeCatalog())
        cmd.execute(ctx)
        assert read_channel(tmp_path)["mode"] == "private"




class TestChannelUnregisterCommand:
    @pytest.mark.parametrize("text", ["채널 해제", "채널해제", "여기서 나가", "응답 중지"])
    def test_it_accepts_an_alias(self, text: str) -> None:
        cmd = ChannelUnregisterCommand(NoticeCatalog())
        assert cmd.matches(text) is True

    def test_if_the_channel_is_unregistered_that_fact_is_answered(self, tmp_path: Path) -> None:
        ctx = make_context(tmp_path, registered=False)
        cmd = ChannelUnregisterCommand(NoticeCatalog())
        result = cmd.execute(ctx)
        assert "목록에 없습니다" in result.message
        assert result.applied is False

    def test_writes_as_applied_if_removed(self, tmp_path: Path) -> None:
        channels_path = tmp_path / "channels.json"
        channels_path.write_text(json.dumps({"C1": {"name": "테스트채널"}}), encoding="utf-8")
        ctx = make_context(tmp_path, channels_path=channels_path)
        result = ChannelUnregisterCommand(NoticeCatalog()).execute(ctx)
        assert result.applied is True

    def test_removes_it_from_the_list_if_it_is_a_registered_channel(self, tmp_path: Path) -> None:
        channels_path = tmp_path / "channels.json"
        channels_path.write_text(json.dumps({"C1": {"name": "테스트채널"}}), encoding="utf-8")
        ctx = make_context(tmp_path, channels_path=channels_path)
        cmd = ChannelUnregisterCommand(NoticeCatalog())
        result = cmd.execute(ctx)
        assert ctx.channels.is_registered("C1") is False
        assert "테스트채널" in result.message


class TestApiModeCommand:
    @pytest.mark.parametrize("text", ["api 모드", "api모드", "API 모드"])
    def test_it_accepts_an_alias(self, text: str) -> None:
        assert ApiModeCommand(NoticeCatalog()).matches(text) is True

    def test_records_channel_mode_as_api_helpdesk(self, tmp_path: Path) -> None:
        ctx = make_context(tmp_path)
        result = ApiModeCommand(NoticeCatalog()).execute(ctx)
        assert read_channel(tmp_path)["mode"] == "api_helpdesk"
        assert result.message

    def test_is_among_known_modes(self) -> None:
        from slack_cli_agent.core.application import KNOWN_MODES

        assert "api_helpdesk" in KNOWN_MODES




SETTING_COMMANDS = [
    ApiModeCommand, CoachModeCommand, DefaultModeCommand,
    ChatActiveCommand, ChatNormalCommand, ChatQuietCommand,
    UnaddressedOnCommand, UnaddressedOffCommand,
]


class TestSettingsNotChangedInUnregisteredChannel:
    """ChannelRegistry.update creates unknown channels, so a setting command must not run on an unregistered one."""

    @pytest.mark.parametrize("cmd_class", SETTING_COMMANDS)
    def test_writes_nothing_to_the_channel_file(self, tmp_path: Path, cmd_class: type) -> None:
        ctx = make_context(tmp_path, registered=False)
        result = cmd_class(NoticeCatalog()).execute(ctx)
        assert (tmp_path / "channels.json").exists() is False
        assert ctx.channels.is_registered("C1") is False
        assert "목록에 없습니다" in result.message
        assert result.applied is False

    def test_dm_identifier_not_left_in_channel_file(self, tmp_path: Path) -> None:
        ctx = make_context(tmp_path, channel="D1", registered=False)
        ApiModeCommand(NoticeCatalog()).execute(ctx)
        assert (tmp_path / "channels.json").exists() is False
