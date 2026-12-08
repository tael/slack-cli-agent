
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
from slack_cli_agent.config.profile import EngineSpec, McpServerSpec, Profile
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
    def test_소유자용_모델이_없으면_기본_모델을_쓴다(self) -> None:
        spec = EngineSpec.from_dict({"type": "claude", "binary": "c", "model": "m"})
        assert spec.model_for_owner() == "m"

    def test_소유자용_모델이_있으면_그것을_쓴다(self) -> None:
        spec = EngineSpec.from_dict(
            {"type": "claude", "binary": "c", "model": "m", "model_owner": "big"}
        )
        assert spec.model_for_owner() == "big"

    def test_부검_모델이_없으면_소유자용_모델을_쓴다(self) -> None:
        spec = EngineSpec.from_dict(
            {"type": "claude", "binary": "c", "model": "m", "model_owner": "big"}
        )
        assert spec.model_for_postmortem() == "big"

    def test_부검_모델이_있으면_그것을_쓴다(self) -> None:
        spec = EngineSpec.from_dict(
            {"type": "claude", "binary": "c", "model": "m", "model_owner": "big",
             "postmortem_model": "deep"}
        )
        assert spec.model_for_postmortem() == "deep"

    def test_필수_항목이_없으면_설정_오류다(self) -> None:
        with pytest.raises(ConfigError, match="model"):
            EngineSpec.from_dict({"type": "claude", "binary": "c"})

    def test_실행_파일_경로의_물결표를_확장한다(self, tmp_path: Path) -> None:
        spec = EngineSpec.from_dict(
            {"type": "claude", "binary": "~/bin/claude", "model": "m"}
        )
        assert spec.binary == tmp_path / "bin" / "claude"


class TestProfile:
    def test_상태_디렉터리_기본값은_홈_아래_점_이름이다(self, tmp_path: Path) -> None:
        profile = Profile.from_dict(MINIMAL)
        assert profile.state_dir == tmp_path / ".example"

    def test_파생_경로가_상태_디렉터리를_따른다(self, tmp_path: Path) -> None:
        profile = Profile.from_dict({**MINIMAL, "state_dir": str(tmp_path / "st")})
        assert profile.work_root == tmp_path / "st" / "work"
        assert profile.data_dir == tmp_path / "st" / "data"
        assert profile.attach_dir == tmp_path / "st" / "attachments"

    def test_launch_label_기본값은_local_점_이름이다(self) -> None:
        assert Profile.from_dict(MINIMAL).launch_label == "local.example"

    def test_엔진_블록이_없으면_설정_오류다(self) -> None:
        with pytest.raises(ConfigError, match="primary_engine"):
            Profile.from_dict({"name": "x"})

    def test_이름이_없으면_설정_오류다(self) -> None:
        with pytest.raises(ConfigError, match="name"):
            Profile.from_dict({"primary_engine": MINIMAL["primary_engine"]})

    def test_검색_경로에서_먼저_찾은_것을_쓴다(self, tmp_path: Path) -> None:
        first, second = tmp_path / "a", tmp_path / "b"
        first.mkdir()
        second.mkdir()
        write(second / "example.json", MINIMAL)
        write(first / "example.json", {**MINIMAL, "display_name": "앞"})

        assert Profile.load("example", [first, second]).display_name == "앞"

    def test_어디에도_없으면_검색_경로를_알린다(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match=str(tmp_path)):
            Profile.load("없음", [tmp_path])

    def test_소유자와_문제_채널이_비면_검증에_걸린다(self) -> None:
        profile = Profile.from_dict(
            {**MINIMAL, "owner_user_id": "", "troubleshoot_channel": ""}
        )
        problems = profile.validate()
        assert len(problems) == 2

    def test_폴백이_1차와_같은_종류면_검증에_걸린다(self) -> None:
        profile = Profile.from_dict(
            {**MINIMAL, "fallback_engine": MINIMAL["primary_engine"]}
        )
        assert any("같은 종류" in p for p in profile.validate())

    def test_정상_프로필은_문제가_없다(self) -> None:
        assert Profile.from_dict(MINIMAL).validate() == []

    def test_절대경로_실행_파일이_없으면_검증에_걸린다(self, tmp_path: Path) -> None:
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
    def test_command_형은_command만_있으면_된다(self) -> None:
        spec = McpServerSpec.from_dict("서버", {"command": "node", "args": ["a.js"]})
        assert spec.command == "node"
        assert spec.args == ("a.js",)
        assert spec.is_remote is False

    def test_url_형은_url만_있으면_된다(self) -> None:
        spec = McpServerSpec.from_dict("서버", {"url": "https://example.com/mcp/"})
        assert spec.url == "https://example.com/mcp/"
        assert spec.is_remote is True

    def test_command과_url이_둘_다_없으면_설정_오류다(self) -> None:
        with pytest.raises(ConfigError, match="command"):
            McpServerSpec.from_dict("서버", {})

    def test_command과_url이_둘_다_있으면_설정_오류다(self) -> None:
        with pytest.raises(ConfigError, match="동시에"):
            McpServerSpec.from_dict(
                "서버", {"command": "node", "url": "https://example.com/mcp/"}
            )

    def test_env와_headers_기본값은_빈_딕셔너리다(self) -> None:
        spec = McpServerSpec.from_dict("서버", {"command": "node"})
        assert spec.env == {}
        assert spec.headers == {}

    def test_env를_그대로_보존한다(self) -> None:
        spec = McpServerSpec.from_dict(
            "서버", {"command": "node", "env": {"KEY": "value"}}
        )
        assert spec.env == {"KEY": "value"}

    def test_disabled_기본값은_거짓이다(self) -> None:
        assert McpServerSpec.from_dict("서버", {"command": "node"}).disabled is False

    def test_disabled_tools_기본값은_빈_튜플이다(self) -> None:
        spec = McpServerSpec.from_dict("서버", {"command": "node"})
        assert spec.disabled_tools == ()

    def test_disabled_tools를_튜플로_받는다(self) -> None:
        spec = McpServerSpec.from_dict(
            "서버", {"command": "node", "disabled_tools": ["a", "b"]}
        )
        assert spec.disabled_tools == ("a", "b")

    def test_cwd의_물결표를_확장한다(self, tmp_path: Path) -> None:
        spec = McpServerSpec.from_dict(
            "서버", {"command": "node", "cwd": "~/work"}
        )
        assert spec.cwd == tmp_path / "work"

    def test_cwd가_없으면_None이다(self) -> None:
        assert McpServerSpec.from_dict("서버", {"command": "node"}).cwd is None


class TestProfileMcpServers:
    def test_기본값은_빈_딕셔너리다(self) -> None:
        assert Profile.from_dict(MINIMAL).mcp_servers == {}

    def test_이름별로_McpServerSpec을_만든다(self) -> None:
        profile = Profile.from_dict(
            {**MINIMAL, "mcp_servers": {"a": {"command": "node"}}}
        )
        assert isinstance(profile.mcp_servers["a"], McpServerSpec)
        assert profile.mcp_servers["a"].name == "a"

    def test_잘못된_서버_설정은_설정_오류로_이어진다(self) -> None:
        with pytest.raises(ConfigError, match="command"):
            Profile.from_dict({**MINIMAL, "mcp_servers": {"a": {}}})

    def test_설치물_기본_프로필에는_서버_이름이_없다(self) -> None:
        assert Profile.from_dict(MINIMAL).mcp_servers == {}

    def test_존재하지_않는_cwd는_검증에_걸린다(self, tmp_path: Path) -> None:
        profile = Profile.from_dict(
            {
                **MINIMAL,
                "mcp_servers": {
                    "a": {"command": "node", "cwd": str(tmp_path / "없음")}
                },
            }
        )
        assert any("cwd" in p for p in profile.validate())

    def test_정상_서버_설정은_검증을_통과한다(self, tmp_path: Path) -> None:
        profile = Profile.from_dict(
            {**MINIMAL, "mcp_servers": {"a": {"command": "node", "cwd": str(tmp_path)}}}
        )
        assert profile.validate() == []


class TestStatePaths:
    def test_봇_이름으로_홈_아래_경로를_만든다(self, tmp_path: Path) -> None:
        paths = StatePaths.for_bot("example")
        assert paths.root == tmp_path / ".example"

    def test_하위_경로가_루트를_따른다(self, tmp_path: Path) -> None:
        paths = StatePaths(tmp_path / "st")
        assert paths.database == tmp_path / "st" / "state.db"
        assert paths.prompts == tmp_path / "st" / "prompts"
        assert paths.engine_settings("codex") == (
            tmp_path / "st" / "engine" / "settings-codex.json"
        )

    def test_필요한_디렉터리를_만든다(self, tmp_path: Path) -> None:
        paths = StatePaths(tmp_path / "st")
        paths.ensure()
        assert paths.prompts.is_dir() and paths.engine_dir.is_dir()


class TestRuntimeSettings:
    def test_지정한_항목만_덮어쓴다(self) -> None:
        settings = RuntimeSettings().override({"max_concurrent": 3})
        assert settings.max_concurrent == 3
        assert settings.request_timeout_sec == 900

    def test_모르는_키는_무시한다(self) -> None:
        assert RuntimeSettings().override({"없는항목": 1}).max_concurrent == 10

    def test_원본을_바꾸지_않는다(self) -> None:
        original = RuntimeSettings()
        original.override({"max_concurrent": 3})
        assert original.max_concurrent == 10


class Test설정항목이살아있다:
    """A setting with no reader is silently ignored and the default applies."""

    미결: ClassVar[set[str]] = set()

    def 읽히지_않는_항목(self) -> set[str]:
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

    def test_항목을_찾기는_한다(self) -> None:
        assert len(RuntimeSettings.__dataclass_fields__) > 30

    def test_읽는_자리가_없는_항목은_미결_목록에만_있다(self) -> None:
        assert self.읽히지_않는_항목() == self.미결


class TestChannelRegistry:
    def test_파일이_없으면_빈_목록이다(self, tmp_path: Path) -> None:
        assert ChannelRegistry(tmp_path / "channels.json").channel_ids() == []

    def test_등록된_채널을_확인한다(self, tmp_path: Path) -> None:
        path = tmp_path / "channels.json"
        write(path, {"C1": {"mode": "helpdesk"}})
        registry = ChannelRegistry(path)
        assert registry.is_registered("C1")
        assert channel(registry, "C1").mode == "helpdesk"

    def test_파일을_고치면_재기동_없이_반영된다(self, tmp_path: Path) -> None:
        path = tmp_path / "channels.json"
        write(path, {"C1": {"mode": "default"}})
        registry = ChannelRegistry(path)
        registry.channel_ids()

        path.write_text(json.dumps({"C1": {"mode": "helpdesk"}, "C2": {}}), encoding="utf-8")
        os.utime(path, (100, 100))

        assert registry.is_registered("C2")
        assert channel(registry, "C1").mode == "helpdesk"

    def test_깨진_파일은_직전_설정을_유지한다(self, tmp_path: Path) -> None:
        path = tmp_path / "channels.json"
        write(path, {"C1": {"mode": "default"}})
        registry = ChannelRegistry(path)
        registry.channel_ids()

        path.write_text("{ 편집 중", encoding="utf-8")
        os.utime(path, (100, 100))

        assert registry.is_registered("C1")

    def test_한_채널의_잘못된_값이_다른_채널을_막지_않는다(self, tmp_path: Path) -> None:
        """Lookup parses on every request; one channel's bad edit must not break the others."""
        path = tmp_path / "channels.json"
        write(path, {
            "C1": {"mode": "default", "tool_enforcement": "strcit"},
            "C2": {"mode": "helpdesk"},
        })
        registry = ChannelRegistry(path)
        assert channel(registry, "C2").mode == "helpdesk"

    def test_잘못된_값은_안전한_쪽으로_떨어진다(self, tmp_path: Path) -> None:
        """Reading an unreadable value as a lenient default would silently remove enforcement
        because of one typo. Only that channel is kept strict.
        """
        path = tmp_path / "channels.json"
        write(path, {"C1": {"tool_enforcement": "strcit"}})
        assert channel(ChannelRegistry(path), "C1").tool_enforcement == TOOL_ENFORCEMENT_STRICT

    def test_그_채널의_나머지_설정은_그대로_읽는다(self, tmp_path: Path) -> None:
        path = tmp_path / "channels.json"
        write(path, {"C1": {"mode": "helpdesk", "tool_enforcement": 3}})
        읽은값 = channel(ChannelRegistry(path), "C1")
        assert 읽은값.mode == "helpdesk"
        assert 읽은값.tool_enforcement == TOOL_ENFORCEMENT_STRICT

    def test_쓰기_경로는_잘못된_값을_그대로_거부한다(self, tmp_path: Path) -> None:
        """A lookup lowers only that channel and carries on, but a save stops. If a bad value
        settled into the file, every later lookup would keep falling back to the safe value.
        """
        with pytest.raises(ConfigError):
            ChannelConfig.from_dict("C1", {"tool_enforcement": "strcit"})

    def test_모르는_키는_extra_에_보존한다(self, tmp_path: Path) -> None:
        path = tmp_path / "channels.json"
        write(path, {"C1": {"mode": "default", "플러그인설정": {"a": 1}}})
        assert channel(ChannelRegistry(path), "C1").extra == {"플러그인설정": {"a": 1}}

    def test_작업_디렉터리의_물결표를_확장한다(self, tmp_path: Path) -> None:
        path = tmp_path / "channels.json"
        write(path, {"C1": {"workdir": "~/Projects/x"}})
        assert channel(ChannelRegistry(path), "C1").workdir == tmp_path / "Projects" / "x"


class TestRuntimeSettings집합항목:
    """A list from the profile JSON going straight into a set field.

    `owner_only_channels` is a `frozenset[str]`, but JSON has no set form so it arrives
    as a list. Left as a list, membership checks work but the type contract breaks and
    duplicates are not filtered.
    """

    def test_목록으로_준_값이_frozenset이_된다(self) -> None:
        settings = RuntimeSettings().override({"owner_only_channels": ["A", "B", "A"]})
        assert settings.owner_only_channels == frozenset({"A", "B"})
        assert isinstance(settings.owner_only_channels, frozenset)

    def test_집합이_아닌_항목은_그대로_둔다(self) -> None:
        settings = RuntimeSettings().override({"context_limit": {"m": 100}})
        assert settings.context_limit == {"m": 100}


class TestRuntimeSettings지울문구목록:
    """dropped_line_heads: the setting ConfiguredLineDropGuard reads.

    For the same reason as owner_only_channels, a list must come in as a tuple to keep
    the type contract. The default is empty so that no organization-specific phrase lives in code.
    """

    def test_기본값은_빈_목록이다(self) -> None:
        assert RuntimeSettings().dropped_line_heads == ()

    def test_목록으로_준_값이_튜플이_된다(self) -> None:
        settings = RuntimeSettings().override({"dropped_line_heads": ["문구1", "문구2"]})
        assert settings.dropped_line_heads == ("문구1", "문구2")
        assert isinstance(settings.dropped_line_heads, tuple)


class TestRuntimeSettings수신자강제:
    """require_recipient defaults on because every turn's system prompt demands the marker (RECIPIENT_RULE)."""

    def test_기본값은_켜짐이다(self) -> None:
        assert RuntimeSettings().require_recipient is True

    def test_설정으로_끌_수_있다(self) -> None:
        settings = RuntimeSettings().override({"require_recipient": False})
        assert settings.require_recipient is False


class TestStatePaths상태기록:
    def test_상태_기록_파일_경로가_있다(self, tmp_path: Path) -> None:
        from slack_cli_agent.config.paths import StatePaths

        assert StatePaths(tmp_path).state_snapshot == tmp_path / "state.json"


class Test채널_기본값은_리치다:
    def test_아무것도_안_적으면_리치다(self) -> None:
        from slack_cli_agent.config.channel import ChannelConfig

        assert ChannelConfig(channel_id="C1").rich is True

    def test_끄려면_명시해야_한다(self) -> None:
        from slack_cli_agent.config.channel import ChannelConfig

        assert ChannelConfig(channel_id="C1", rich=False).rich is False


class Test등록_안_된_채널도_리치다:
    """A bot with no channels.json still answers mentions; registration and rendering mode are independent."""

    def test_설정이_없으면_기본값을_쓴다(self) -> None:
        from slack_cli_agent.config.channel import channel_is_rich

        assert channel_is_rich(None) is True

    def test_설정에서_끄면_꺼진다(self) -> None:
        from slack_cli_agent.config.channel import ChannelConfig, channel_is_rich

        assert channel_is_rich(ChannelConfig(channel_id="C1", rich=False)) is False
