"""Channel config writes go through a temp file and replace, so a concurrent read never sees truncated JSON."""

from __future__ import annotations

import json

import pytest

from slack_cli_agent.config.channel import ChannelRegistry
from slack_cli_agent.core.errors import ConfigError


@pytest.fixture
def config_file(tmp_path):
    path = tmp_path / "channels.json"
    path.write_text(
        json.dumps({"C1": {"mode": "default", "chat": "normal"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


class TestChannelSettingsWriting:
    def test_changes_only_some_items_and_keeps_rest(self, config_file) -> None:
        registry = ChannelRegistry(config_file)
        registry.update("C1", {"chat": "quiet"})

        stored = json.loads(config_file.read_text(encoding="utf-8"))
        assert stored["C1"]["chat"] == "quiet"
        assert stored["C1"]["mode"] == "default"

    def test_written_value_is_read_back_immediately(self, config_file) -> None:
        """With 1-second mtime resolution, two quick writes can leave mtime unchanged.
        A retained cache would then return the first value.
        """
        registry = ChannelRegistry(config_file)
        registry.update("C1", {"chat": "quiet"})
        registry.update("C1", {"chat": "active"})

        config = registry.get("C1")
        assert config is not None
        assert config.chat == "active"

    def test_changing_missing_channel_creates_new(self, config_file) -> None:
        registry = ChannelRegistry(config_file)
        registry.update("C2", {"mode": "review"})

        config = registry.get("C2")
        assert config is not None
        assert config.mode == "review"

    def test_unknown_keys_are_preserved(self, tmp_path) -> None:
        path = tmp_path / "c.json"
        path.write_text(
            json.dumps({"C1": {"mode": "default", "org_admins": ["U1"]}}),
            encoding="utf-8",
        )
        registry = ChannelRegistry(path)
        registry.update("C1", {"chat": "quiet"})

        stored = json.loads(path.read_text(encoding="utf-8"))
        assert stored["C1"]["org_admins"] == ["U1"]

    def test_unregisters_the_channel(self, config_file) -> None:
        registry = ChannelRegistry(config_file)
        assert registry.remove("C1") is True
        assert registry.get("C1") is None
        assert json.loads(config_file.read_text(encoding="utf-8")) == {}

    def test_releasing_missing_channel_returns_false(self, config_file) -> None:
        registry = ChannelRegistry(config_file)
        assert registry.remove("C_NONE") is False

    def test_creates_if_file_missing(self, tmp_path) -> None:
        path = tmp_path / "새디렉터리" / "c.json"
        registry = ChannelRegistry(path)
        registry.update("C1", {"mode": "default"})
        assert path.exists()

    def test_write_is_atomic(self, config_file) -> None:
        registry = ChannelRegistry(config_file)
        source_size = config_file.stat().st_size
        large_value = {"persona": "x" * 100_000}
        registry.update("C1", large_value)

        read_item = json.loads(config_file.read_text(encoding="utf-8"))
        assert len(read_item["C1"]["persona"]) == 100_000
        assert config_file.stat().st_size > source_size
        assert list(config_file.parent.glob("*.tmp*")) == []


class TestChannelName:
    def test_reads_name(self, tmp_path) -> None:
        path = tmp_path / "c.json"
        path.write_text(json.dumps({"C1": {"name": "팀-채널"}}), encoding="utf-8")
        config = ChannelRegistry(path).get("C1")
        assert config is not None
        assert config.name == "팀-채널"

    def test_nameless_uses_channel_id(self, tmp_path) -> None:
        path = tmp_path / "c.json"
        path.write_text(json.dumps({"C1": {}}), encoding="utf-8")
        config = ChannelRegistry(path).get("C1")
        assert config is not None
        assert config.name == "C1"


class TestUnreadableFileNotOverwritten:
    def test_json_typo_does_not_erase_other_channels(self, tmp_path) -> None:
        path = tmp_path / "channels.json"
        broken_item = '{"C1": {"chat": "normal"}, "C2": {"chat": "quiet"},}'
        path.write_text(broken_item, encoding="utf-8")
        registry = ChannelRegistry(path)

        with pytest.raises(ConfigError, match="채널 설정"):
            registry.update("C3", {"chat": "quiet"})

        assert path.read_text(encoding="utf-8") == broken_item

    def test_does_not_touch_a_file_the_release_cannot_read_either(self, tmp_path) -> None:
        path = tmp_path / "channels.json"
        broken_item = '{"C1": {"chat": "normal"},}'
        path.write_text(broken_item, encoding="utf-8")
        registry = ChannelRegistry(path)

        with pytest.raises(ConfigError):
            registry.remove("C1")

        assert path.read_text(encoding="utf-8") == broken_item

    def test_creates_new_if_file_does_not_exist_at_all(self, tmp_path) -> None:
        """A missing file is not an unreadable file; it must not block the first registration."""
        registry = ChannelRegistry(tmp_path / "channels.json")

        registry.update("C1", {"chat": "quiet"})

        assert json.loads((tmp_path / "channels.json").read_text(encoding="utf-8"))["C1"]

    def test_top_level_not_a_dict_is_rejected(self, tmp_path) -> None:
        path = tmp_path / "channels.json"
        path.write_text("[]", encoding="utf-8")
        registry = ChannelRegistry(path)

        with pytest.raises(ConfigError):
            registry.update("C1", {"chat": "quiet"})


class TestInvalidWriteIsRejectedBeforeSaving:
    def test_bad_tool_enforcement_leaves_file_and_memory_unchanged(self, config_file) -> None:
        registry = ChannelRegistry(config_file)
        before = config_file.read_text(encoding="utf-8")

        with pytest.raises(ConfigError):
            registry.update("C1", {"tool_enforcement": "nonsense"})

        assert config_file.read_text(encoding="utf-8") == before
        config = registry.get("C1")
        assert config is not None
        assert config.tool_enforcement != "nonsense"
