from __future__ import annotations

import sys
from pathlib import Path

import pytest

from slack_cli_agent.plugin.base import BotPlugin
from slack_cli_agent.plugin.loader import PluginLoader, PluginLoadError


def write_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module_name: str, source: str) -> None:
    (tmp_path / f"{module_name}.py").write_text(source, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop(module_name, None)




class _MinimalPlugin(BotPlugin):
    name = "minimal"


class TestBotPluginDefaults:
    def test_all_defaults_are_empty_tuples(self) -> None:
        plugin = _MinimalPlugin()
        assert plugin.access_extensions() == ()
        assert plugin.admin_commands() == ()
        assert plugin.prompt_sections() == ()
        assert plugin.output_guards() == ()
        assert plugin.preflight_checks() == ()

    def test_abc_without_name_instantiates_like_ordinary_class(self) -> None:
        assert isinstance(_MinimalPlugin(), BotPlugin)




class TestPluginLoaderSuccess:
    def test_loads_in_module_colon_class_name_form(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_module(
            tmp_path,
            monkeypatch,
            "fake_plugin_named",
            "from slack_cli_agent.plugin.base import BotPlugin\n\n"
            "class MyPlugin(BotPlugin):\n    name = 'named'\n",
        )
        result = PluginLoader().load(["fake_plugin_named:MyPlugin"])
        assert result.ok is True
        assert [p.name for p in result.plugins] == ["named"]

    def test_no_colon_looks_up_plugin_attribute(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_module(
            tmp_path,
            monkeypatch,
            "fake_plugin_default_attr",
            "from slack_cli_agent.plugin.base import BotPlugin\n\n"
            "class Plugin(BotPlugin):\n    name = 'default_attr'\n",
        )
        result = PluginLoader().load(["fake_plugin_default_attr"])
        assert result.ok is True
        assert [p.name for p in result.plugins] == ["default_attr"]

    def test_empty_result_if_empty_list(self) -> None:
        result = PluginLoader().load([])
        assert result.plugins == ()
        assert result.failures == ()
        assert result.ok is True




class TestPluginLoaderMissingModule:
    def test_default_only_warns_and_continues(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_module(
            tmp_path,
            monkeypatch,
            "fake_plugin_ok_2",
            "from slack_cli_agent.plugin.base import BotPlugin\n\n"
            "class Plugin(BotPlugin):\n    name = 'ok_2'\n",
        )
        result = PluginLoader(strict=False).load(
            ["no_such_module_at_all", "fake_plugin_ok_2"]
        )
        assert result.ok is False
        assert len(result.failures) == 1
        assert result.failures[0].module_path == "no_such_module_at_all"
        assert [p.name for p in result.plugins] == ["ok_2"]

    def test_strict_raises_at_the_first_failure(self) -> None:
        with pytest.raises(PluginLoadError):
            PluginLoader(strict=True).load(["no_such_module_at_all"])




class TestPluginLoaderWrongType:
    def test_non_botplugin_is_recorded_as_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_module(tmp_path, monkeypatch, "fake_plugin_wrong_type", "class Plugin:\n    name = 'x'\n")
        result = PluginLoader(strict=False).load(["fake_plugin_wrong_type"])
        assert result.ok is False
        assert "BotPlugin" in result.failures[0].reason

    def test_strict_raises_an_exception(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_module(tmp_path, monkeypatch, "fake_plugin_wrong_type_2", "class Plugin:\n    name = 'x'\n")
        with pytest.raises(PluginLoadError):
            PluginLoader(strict=True).load(["fake_plugin_wrong_type_2"])




class TestPluginLoaderNameCollision:
    def test_same_name_records_the_later_one_as_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_module(
            tmp_path,
            monkeypatch,
            "fake_plugin_dup_a",
            "from slack_cli_agent.plugin.base import BotPlugin\n\n"
            "class Plugin(BotPlugin):\n    name = 'dup'\n",
        )
        write_module(
            tmp_path,
            monkeypatch,
            "fake_plugin_dup_b",
            "from slack_cli_agent.plugin.base import BotPlugin\n\n"
            "class Plugin(BotPlugin):\n    name = 'dup'\n",
        )
        result = PluginLoader(strict=False).load(["fake_plugin_dup_a", "fake_plugin_dup_b"])
        assert result.ok is False
        assert [p.name for p in result.plugins] == ["dup"]
        assert len(result.failures) == 1
        assert "dup" in result.failures[0].reason

    def test_strict_also_raises_for_a_name_collision(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_module(
            tmp_path,
            monkeypatch,
            "fake_plugin_dup_c",
            "from slack_cli_agent.plugin.base import BotPlugin\n\n"
            "class Plugin(BotPlugin):\n    name = 'dup2'\n",
        )
        write_module(
            tmp_path,
            monkeypatch,
            "fake_plugin_dup_d",
            "from slack_cli_agent.plugin.base import BotPlugin\n\n"
            "class Plugin(BotPlugin):\n    name = 'dup2'\n",
        )
        with pytest.raises(PluginLoadError):
            PluginLoader(strict=True).load(["fake_plugin_dup_c", "fake_plugin_dup_d"])




class TestPluginLoaderConstructionFailure:
    def test_records_exception_during_generation_as_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_module(
            tmp_path,
            monkeypatch,
            "fake_plugin_boom",
            "from slack_cli_agent.plugin.base import BotPlugin\n\n"
            "class Plugin(BotPlugin):\n"
            "    name = 'boom'\n"
            "    def __init__(self):\n"
            "        raise RuntimeError('설정 오류')\n",
        )
        result = PluginLoader(strict=False).load(["fake_plugin_boom"])
        assert result.ok is False
        assert "설정 오류" in result.failures[0].reason


class TestBotPluginEngineRegistration:

    def test_default_is_empty_tuple(self) -> None:
        class plugin_adding_nothing(BotPlugin):
            name = "plain"

        assert plugin_adding_nothing().engines() == ()
