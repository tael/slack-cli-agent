
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import ClassVar

import pytest

from slack_cli_agent.config import settings as config_settings
from slack_cli_agent.config.channel import (
    TOOL_ENFORCEMENT_STRICT,
    ChannelConfig,
    ChannelRegistry,
)
from slack_cli_agent.config.paths import StatePaths
from slack_cli_agent.config.profile import EngineSpec, McpServerSpec, Profile, default_work_root
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.errors import ConfigError

MINIMAL = {
    "name": "example",
    "primary_engine": {"type": "claude", "binary": "claude", "model": "m"},
    "owner_user_id": "U1",
    "troubleshoot_channel": "C1",
}


def channel(registry: ChannelRegistry, channel_id: str) -> ChannelConfig:
    config = registry.get(channel_id)
    assert config is not None
    return config


def write(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")
    os.utime(path, (0, 0))


class TestEngineSpec:
    def test_uses_default_model_without_owner_model(self) -> None:
        spec = EngineSpec.from_dict({"type": "claude", "binary": "c", "model": "m"})
        assert spec.model_for_owner() == "m"

    def test_uses_owner_model_when_present(self) -> None:
        spec = EngineSpec.from_dict(
            {"type": "claude", "binary": "c", "model": "m", "model_owner": "big"}
        )
        assert spec.model_for_owner() == "big"

    def test_uses_owner_model_if_no_postmortem_model(self) -> None:
        spec = EngineSpec.from_dict(
            {"type": "claude", "binary": "c", "model": "m", "model_owner": "big"}
        )
        assert spec.model_for_postmortem() == "big"

    def test_uses_postmortem_model_if_present(self) -> None:
        spec = EngineSpec.from_dict(
            {"type": "claude", "binary": "c", "model": "m", "model_owner": "big",
             "postmortem_model": "deep"}
        )
        assert spec.model_for_postmortem() == "deep"

    def test_config_error_when_a_required_item_is_missing(self) -> None:
        with pytest.raises(ConfigError, match="model"):
            EngineSpec.from_dict({"type": "claude", "binary": "c"})

    def test_expands_tilde_in_executable_file_path(self, tmp_path: Path) -> None:
        spec = EngineSpec.from_dict(
            {"type": "claude", "binary": "~/bin/claude", "model": "m"}
        )
        assert spec.binary == tmp_path / "bin" / "claude"


class TestProfile:
    def test_state_directory_default_is_dot_name_under_home(self, tmp_path: Path) -> None:
        profile = Profile.from_dict(MINIMAL)
        assert profile.state_dir == tmp_path / ".example"

    def test_derived_path_follows_state_directory(self, tmp_path: Path) -> None:
        profile = Profile.from_dict({**MINIMAL, "state_dir": str(tmp_path / "st")})
        assert profile.work_root == default_work_root("example")
        assert profile.data_dir == tmp_path / "st" / "data"
        assert profile.attach_dir == tmp_path / "st" / "attachments"

    def test_launch_label_default_is_local_dot_name(self) -> None:
        assert Profile.from_dict(MINIMAL).launch_label == "local.example"

    def test_missing_engine_block_is_config_error(self) -> None:
        with pytest.raises(ConfigError, match="primary_engine"):
            Profile.from_dict({"name": "x"})

    def test_config_error_when_no_name(self) -> None:
        with pytest.raises(ConfigError, match="name"):
            Profile.from_dict({"primary_engine": MINIMAL["primary_engine"]})

    def test_uses_the_first_found_in_search_path(self, tmp_path: Path) -> None:
        first, second = tmp_path / "a", tmp_path / "b"
        first.mkdir()
        second.mkdir()
        write(second / "example.json", MINIMAL)
        write(first / "example.json", {**MINIMAL, "display_name": "앞"})

        assert Profile.load("example", [first, second]).display_name == "앞"

    def test_found_nowhere_reports_search_path(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match=str(tmp_path)):
            Profile.load("없음", [tmp_path])

    def test_validation_fails_when_owner_and_problem_channel_are_empty(self) -> None:
        profile = Profile.from_dict(
            {**MINIMAL, "owner_user_id": "", "troubleshoot_channel": ""}
        )
        problems = profile.validate()
        assert len(problems) == 2

    def test_fallback_of_the_same_category_as_primary_is_caught_by_validation(self) -> None:
        profile = Profile.from_dict(
            {**MINIMAL, "fallback_engine": MINIMAL["primary_engine"]}
        )
        assert any("같은 종류" in p for p in profile.validate())

    def test_a_normal_profile_has_no_problem(self) -> None:
        assert Profile.from_dict(MINIMAL).validate() == []

    def test_a_missing_absolute_path_executable_fails_validation(self, tmp_path: Path) -> None:
        profile = Profile.from_dict(
            {
                **MINIMAL,
                "primary_engine": {
                    "type": "claude",
                    "binary": str(tmp_path / "없는파일"),
                    "model": "m",
                },
            }
        )
        assert any("실행 파일" in p for p in profile.validate())


class TestMcpServerSpec:
    def test_command_form_needs_only_command(self) -> None:
        spec = McpServerSpec.from_dict("서버", {"command": "node", "args": ["a.js"]})
        assert spec.command == "node"
        assert spec.args == ("a.js",)
        assert spec.is_remote is False

    def test_url_shape_needs_only_the_url(self) -> None:
        spec = McpServerSpec.from_dict("서버", {"url": "https://example.com/mcp/"})
        assert spec.url == "https://example.com/mcp/"
        assert spec.is_remote is True

    def test_neither_command_nor_url_is_config_error(self) -> None:
        with pytest.raises(ConfigError, match="command"):
            McpServerSpec.from_dict("서버", {})

    def test_both_command_and_url_is_config_error(self) -> None:
        with pytest.raises(ConfigError, match="동시에"):
            McpServerSpec.from_dict(
                "서버", {"command": "node", "url": "https://example.com/mcp/"}
            )

    def test_env_and_headers_default_is_empty_dict(self) -> None:
        spec = McpServerSpec.from_dict("서버", {"command": "node"})
        assert spec.env == {}
        assert spec.headers == {}

    def test_preserves_env_as_is(self) -> None:
        spec = McpServerSpec.from_dict(
            "서버", {"command": "node", "env": {"KEY": "value"}}
        )
        assert spec.env == {"KEY": "value"}

    def test_disabled_default_is_false(self) -> None:
        assert McpServerSpec.from_dict("서버", {"command": "node"}).disabled is False

    def test_disabled_tools_default_is_empty_tuple(self) -> None:
        spec = McpServerSpec.from_dict("서버", {"command": "node"})
        assert spec.disabled_tools == ()

    def test_disabled_tools_accepted_as_tuple(self) -> None:
        spec = McpServerSpec.from_dict(
            "서버", {"command": "node", "disabled_tools": ["a", "b"]}
        )
        assert spec.disabled_tools == ("a", "b")

    def test_expands_tilde_in_cwd(self, tmp_path: Path) -> None:
        spec = McpServerSpec.from_dict(
            "서버", {"command": "node", "cwd": "~/work"}
        )
        assert spec.cwd == tmp_path / "work"

    def test_none_without_cwd(self) -> None:
        assert McpServerSpec.from_dict("서버", {"command": "node"}).cwd is None


class TestProfileMcpServers:
    def test_default_value_is_empty_dict(self) -> None:
        assert Profile.from_dict(MINIMAL).mcp_servers == {}

    def test_builds_mcpserverspec_per_name(self) -> None:
        profile = Profile.from_dict(
            {**MINIMAL, "mcp_servers": {"a": {"command": "node"}}}
        )
        assert isinstance(profile.mcp_servers["a"], McpServerSpec)
        assert profile.mcp_servers["a"].name == "a"

    def test_invalid_server_config_leads_to_config_error(self) -> None:
        with pytest.raises(ConfigError, match="command"):
            Profile.from_dict({**MINIMAL, "mcp_servers": {"a": {}}})

    def test_installed_default_profile_has_no_server_name(self) -> None:
        assert Profile.from_dict(MINIMAL).mcp_servers == {}

    def test_a_nonexistent_cwd_fails_validation(self, tmp_path: Path) -> None:
        profile = Profile.from_dict(
            {
                **MINIMAL,
                "mcp_servers": {
                    "a": {"command": "node", "cwd": str(tmp_path / "없음")}
                },
            }
        )
        assert any("cwd" in p for p in profile.validate())

    def test_a_normal_server_config_passes_validation(self, tmp_path: Path) -> None:
        profile = Profile.from_dict(
            {**MINIMAL, "mcp_servers": {"a": {"command": "node", "cwd": str(tmp_path)}}}
        )
        assert profile.validate() == []


class TestStatePaths:
    def test_makes_home_path_by_bot_name(self, tmp_path: Path) -> None:
        paths = StatePaths.for_bot("example")
        assert paths.root == tmp_path / ".example"

    def test_sub_path_follows_the_root(self, tmp_path: Path) -> None:
        paths = StatePaths(tmp_path / "st")
        assert paths.database == tmp_path / "st" / "state.db"
        assert paths.prompts == tmp_path / "st" / "prompts"
        assert paths.engine_settings("codex") == (
            tmp_path / "st" / "engine" / "settings-codex.json"
        )

    def test_creates_the_needed_directories(self, tmp_path: Path) -> None:
        paths = StatePaths(tmp_path / "st")
        paths.ensure()
        assert paths.prompts.is_dir() and paths.engine_dir.is_dir()


class TestRuntimeSettings:
    def test_only_the_designated_items_are_overwritten(self) -> None:
        settings = RuntimeSettings().override({"max_concurrent": 3})
        assert settings.max_concurrent == 3
        assert settings.request_timeout_sec == 900

    def test_an_unknown_key_is_ignored(self) -> None:
        assert RuntimeSettings().override({"없는항목": 1}).max_concurrent == 10

    def test_does_not_change_the_source(self) -> None:
        original = RuntimeSettings()
        original.override({"max_concurrent": 3})
        assert original.max_concurrent == 10


class TestSettingsFieldsStayAlive:
    """A setting with no reader is silently ignored and the default applies."""

    pending: ClassVar[set[str]] = set()

    def unread_item(self) -> set[str]:
        import ast
        import re

        settings_file = Path(config_settings.__file__)
        tree = ast.parse(settings_file.read_text(encoding="utf-8"))
        fields = [
            item.target.id
            for node in ast.walk(tree)
            if isinstance(node, ast.ClassDef) and node.name == "RuntimeSettings"
            for item in node.body
            if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name)
        ]
        src_root = settings_file.parent.parent
        source = "\n".join(
            f.read_text(encoding="utf-8")
            for f in src_root.rglob("*.py")
            if f != settings_file
        )
        return {name for name in fields if not re.search(r"\b" + name + r"\b", source)}

    def test_does_find_the_item(self) -> None:
        assert len(RuntimeSettings.__dataclass_fields__) > 30

    @pytest.mark.slow
    def test_item_with_no_reading_slot_is_only_in_unresolved_list(self) -> None:
        assert self.unread_item() == self.pending


class TestChannelRegistry:
    def test_missing_file_gives_empty_list(self, tmp_path: Path) -> None:
        assert ChannelRegistry(tmp_path / "channels.json").channel_ids() == []

    def test_checks_the_registered_channels(self, tmp_path: Path) -> None:
        path = tmp_path / "channels.json"
        write(path, {"C1": {"mode": "helpdesk"}})
        registry = ChannelRegistry(path)
        assert registry.is_registered("C1")
        assert channel(registry, "C1").mode == "helpdesk"

    def test_editing_file_takes_effect_without_restart(self, tmp_path: Path) -> None:
        path = tmp_path / "channels.json"
        write(path, {"C1": {"mode": "default"}})
        registry = ChannelRegistry(path)
        registry.channel_ids()

        path.write_text(json.dumps({"C1": {"mode": "helpdesk"}, "C2": {}}), encoding="utf-8")
        os.utime(path, (100, 100))

        assert registry.is_registered("C2")
        assert channel(registry, "C1").mode == "helpdesk"

    def test_a_broken_file_keeps_the_previous_config(self, tmp_path: Path) -> None:
        path = tmp_path / "channels.json"
        write(path, {"C1": {"mode": "default"}})
        registry = ChannelRegistry(path)
        registry.channel_ids()

        path.write_text("{ 편집 중", encoding="utf-8")
        os.utime(path, (100, 100))

        assert registry.is_registered("C1")

    def test_one_channels_bad_value_does_not_block_other_channels(self, tmp_path: Path) -> None:
        """Lookup parses on every request; one channel's bad edit must not break the others."""
        path = tmp_path / "channels.json"
        write(path, {
            "C1": {"mode": "default", "tool_enforcement": "strcit"},
            "C2": {"mode": "helpdesk"},
        })
        registry = ChannelRegistry(path)
        assert channel(registry, "C2").mode == "helpdesk"

    def test_invalid_value_falls_to_safe_side(self, tmp_path: Path) -> None:
        """Reading an unreadable value as a lenient default would silently remove enforcement
        because of one typo. Only that channel is kept strict.
        """
        path = tmp_path / "channels.json"
        write(path, {"C1": {"tool_enforcement": "strcit"}})
        assert channel(ChannelRegistry(path), "C1").tool_enforcement == TOOL_ENFORCEMENT_STRICT

    def test_reads_the_rest_of_that_channel_config_as_is(self, tmp_path: Path) -> None:
        path = tmp_path / "channels.json"
        write(path, {"C1": {"mode": "helpdesk", "tool_enforcement": 3}})
        read_value = channel(ChannelRegistry(path), "C1")
        assert read_value.mode == "helpdesk"
        assert read_value.tool_enforcement == TOOL_ENFORCEMENT_STRICT

    def test_write_path_rejects_a_malformed_value_as_is(self, tmp_path: Path) -> None:
        """A lookup lowers only that channel and carries on, but a save stops. If a bad value
        settled into the file, every later lookup would keep falling back to the safe value.
        """
        with pytest.raises(ConfigError):
            ChannelConfig.from_dict("C1", {"tool_enforcement": "strcit"})

    def test_an_unknown_key_is_kept_in_extra(self, tmp_path: Path) -> None:
        path = tmp_path / "channels.json"
        write(path, {"C1": {"mode": "default", "플러그인설정": {"a": 1}}})
        assert channel(ChannelRegistry(path), "C1").extra == {"플러그인설정": {"a": 1}}

    def test_expands_tilde_in_working_directory(self, tmp_path: Path) -> None:
        path = tmp_path / "channels.json"
        write(path, {"C1": {"workdir": "~/Projects/x"}})
        assert channel(ChannelRegistry(path), "C1").workdir == tmp_path / "Projects" / "x"


class TestRuntimeSettingsSetItems:
    """A list from the profile JSON going straight into a set field.

    `owner_only_channels` is a `frozenset[str]`, but JSON has no set form so it arrives
    as a list. Left as a list, membership checks work but the type contract breaks and
    duplicates are not filtered.
    """

    def test_a_value_given_as_a_list_becomes_a_frozenset(self) -> None:
        settings = RuntimeSettings().override({"owner_only_channels": ["A", "B", "A"]})
        assert settings.owner_only_channels == frozenset({"A", "B"})
        assert isinstance(settings.owner_only_channels, frozenset)

    def test_items_that_are_not_sets_are_left_as_is(self) -> None:
        settings = RuntimeSettings().override({"context_limit": {"m": 100}})
        assert settings.context_limit == {"m": 100}


class TestRuntimeSettingsPhrasesToEraseList:
    """dropped_line_heads: the setting ConfiguredLineDropGuard reads.

    For the same reason as owner_only_channels, a list must come in as a tuple to keep
    the type contract. The default is empty so that no organization-specific phrase lives in code.
    """

    def test_default_value_is_empty_list(self) -> None:
        assert RuntimeSettings().dropped_line_heads == ()

    def test_a_value_given_as_a_list_becomes_a_tuple(self) -> None:
        settings = RuntimeSettings().override({"dropped_line_heads": ["문구1", "문구2"]})
        assert settings.dropped_line_heads == ("문구1", "문구2")
        assert isinstance(settings.dropped_line_heads, tuple)


class TestRuntimeSettingsRecipientEnforcement:
    """require_recipient defaults on because every turn's system prompt demands the marker (RECIPIENT_RULE)."""

    def test_default_value_is_on(self) -> None:
        assert RuntimeSettings().require_recipient is True

    def test_can_be_turned_off_by_config(self) -> None:
        settings = RuntimeSettings().override({"require_recipient": False})
        assert settings.require_recipient is False


class TestStatePathsStateRecord:
    def test_state_record_file_has_path(self, tmp_path: Path) -> None:
        from slack_cli_agent.config.paths import StatePaths

        assert StatePaths(tmp_path).state_snapshot == tmp_path / "state.json"


class TestChannelDefaultIsRich:
    def test_writing_nothing_is_rich(self) -> None:
        from slack_cli_agent.config.channel import ChannelConfig

        assert ChannelConfig(channel_id="C1").rich is True

    def test_turning_off_requires_being_explicit(self) -> None:
        from slack_cli_agent.config.channel import ChannelConfig

        assert ChannelConfig(channel_id="C1", rich=False).rich is False


class TestUnregisteredChannelIsAlsoRich:
    """A bot with no channels.json still answers mentions; registration and rendering mode are independent."""

    def test_default_is_used_without_config(self) -> None:
        from slack_cli_agent.config.channel import channel_is_rich

        assert channel_is_rich(None) is True

    def test_turning_off_in_config_turns_it_off(self) -> None:
        from slack_cli_agent.config.channel import ChannelConfig, channel_is_rich

        assert channel_is_rich(ChannelConfig(channel_id="C1", rich=False)) is False
