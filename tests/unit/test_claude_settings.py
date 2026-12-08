"""Merging the bot's settings into the single value claude accepts.

`claude --settings` takes exactly one value, so the bot's base settings, the per-trust-level
overlay and the per-request progress hook have to be merged into one JSON here.
"""

from __future__ import annotations

import pytest

from slack_cli_agent.engine.claude_settings import merge_settings


class TestMergeRules:
    def test_missing_key_is_left_as_is(self) -> None:
        assert merge_settings({"a": 1}, {"b": 2}) == {"a": 1, "b": 2}

    def test_nested_dicts_are_merged_recursively(self) -> None:
        merged_item = merge_settings({"permissions": {"deny": ["Bash"]}}, {"permissions": {"defaultMode": "dontAsk"}})
        assert merged_item == {"permissions": {"deny": ["Bash"], "defaultMode": "dontAsk"}}

    def test_lists_are_joined_on(self) -> None:
        """Order carries no meaning in deny, and overwriting drops one side entirely."""
        merged_item = merge_settings({"permissions": {"deny": ["Bash"]}}, {"permissions": {"deny": ["Write"]}})
        assert merged_item["permissions"]["deny"] == ["Bash", "Write"]

    def test_same_item_remains_only_once(self) -> None:
        merged_item = merge_settings({"deny": ["Bash", "Write"]}, {"deny": ["Write", "Edit"]})
        assert merged_item["deny"] == ["Bash", "Write", "Edit"]

    def test_list_holding_dict_also_filters_duplicates(self) -> None:
        """Hook groups are dicts, so a set cannot dedupe them."""
        group = {"matcher": "*", "hooks": []}
        assert merge_settings({"h": [group]}, {"h": [dict(group)]})["h"] == [group]

    def test_hook_groups_are_appended(self) -> None:
        """Both the operator hook and the progress hook must survive, or progress dies silently."""
        default = {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"command": "운영자"}]}]}}
        hook_config = {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"command": "진행"}]}]}}
        assert len(merge_settings(default, hook_config)["hooks"]["PreToolUse"]) == 2

    def test_later_value_wins_for_scalar(self) -> None:
        assert merge_settings({"m": "a"}, {"m": "b"})["m"] == "b"

    def test_leaves_the_source_unedited(self) -> None:
        default = {"permissions": {"deny": ["Bash"]}}
        merge_settings(default, {"permissions": {"deny": ["Write"]}})
        assert default == {"permissions": {"deny": ["Bash"]}}

    def test_merges_multiple_fragments_from_the_left(self) -> None:
        assert merge_settings({"m": "a"}, {"m": "b"}, {"m": "c"})["m"] == "c"

    def test_skips_empty_fragment(self) -> None:
        assert merge_settings({}, {"a": 1}, {}) == {"a": 1}

    def test_with_different_categories_the_later_one_wins(self) -> None:
        """A badly written settings file must not make merging raise."""
        assert merge_settings({"a": {"b": 1}}, {"a": [1]})["a"] == [1]


class TestReplacedKeys:
    """claude does not concatenate every list: model-selection keys are replaced, not appended.

    Appending would leave the base file's models in a list the trust overlay meant to narrow.
    """

    @pytest.mark.parametrize("key", ["availableModels", "modelPicker", "modelSettings", "fallbackModel"])
    def test_a_later_value_replaces_an_earlier_one(self, key: str) -> None:
        from slack_cli_agent.engine.claude_settings import merge_settings

        merged_item = merge_settings({key: ["a", "b"]}, {key: ["c"]})
        assert merged_item[key] == ["c"]

    def test_other_lists_are_appended_as_is(self) -> None:
        from slack_cli_agent.engine.claude_settings import merge_settings

        merged_item = merge_settings(
            {"permissions": {"deny": ["a"]}}, {"permissions": {"deny": ["b"]}},
        )
        assert merged_item["permissions"]["deny"] == ["a", "b"]


class TestReadsFile:
    def test_missing_file_is_empty_fragment(self, tmp_path) -> None:
        """A missing operational file must not block startup."""
        from slack_cli_agent.engine.claude_settings import load_settings_file

        assert load_settings_file(tmp_path / "없다.json") == {}

    def test_emits_content_read_as_is(self, tmp_path) -> None:
        from slack_cli_agent.engine.claude_settings import load_settings_file

        path = tmp_path / "s.json"
        path.write_text('{"permissions": {"deny": ["Bash"]}}', encoding="utf-8")
        assert load_settings_file(path) == {"permissions": {"deny": ["Bash"]}}

    def test_a_broken_file_is_a_config_error(self, tmp_path) -> None:
        """Ignoring it would run without deny and log no failure at all."""
        from slack_cli_agent.core.errors import ConfigError
        from slack_cli_agent.engine.claude_settings import load_settings_file

        path = tmp_path / "s.json"
        path.write_text("json 이 아니다", encoding="utf-8")
        with pytest.raises(ConfigError):
            load_settings_file(path)

    def test_config_error_if_not_dict(self, tmp_path) -> None:
        from slack_cli_agent.core.errors import ConfigError
        from slack_cli_agent.engine.claude_settings import load_settings_file

        path = tmp_path / "s.json"
        path.write_text("[1, 2]", encoding="utf-8")
        with pytest.raises(ConfigError):
            load_settings_file(path)


class TestRejectsMalformedShape:
    """Because a type mismatch lets the later value win, an overlay whose `permissions` is a
    list by mistake would erase the base file's deny, so it is rejected before merging.
    """

    @staticmethod
    def writes(tmp_path, content: str):
        path = tmp_path / "s.json"
        path.write_text(content, encoding="utf-8")
        return path

    @pytest.mark.parametrize("content", [
        '{"permissions": []}',
        '{"permissions": "dontAsk"}',
        '{"permissions": {"deny": "Bash"}}',
        '{"permissions": {"allow": {"a": 1}}}',
        '{"permissions": {"ask": 1}}',
        '{"hooks": []}',
        '{"hooks": {"PreToolUse": {"matcher": "*"}}}',
        '{"env": []}',
        # null is a type mismatch, not an absent value: merging would erase the base deny.
        '{"permissions": null}',
        '{"permissions": {"deny": null}}',
        '{"hooks": null}',
        '{"env": null}',
    ])
    def test_rejects(self, tmp_path, content: str) -> None:
        from slack_cli_agent.core.errors import ConfigError
        from slack_cli_agent.engine.claude_settings import load_settings_file

        with pytest.raises(ConfigError):
            load_settings_file(self.writes(tmp_path, content))

    @pytest.mark.parametrize("content", [
        '{"permissions": {"deny": ["Bash"], "allow": [], "ask": []}}',
        '{"hooks": {"PreToolUse": [{"matcher": "*"}]}}',
        '{"env": {"A": "1"}}',
        '{"모르는키": 1}',
    ])
    def test_passes(self, tmp_path, content: str) -> None:
        from slack_cli_agent.engine.claude_settings import load_settings_file

        assert load_settings_file(self.writes(tmp_path, content))

    def test_writes_which_key_is_the_problem(self, tmp_path) -> None:
        """Without the key name the operator cannot find it among the many keys in the file."""
        from slack_cli_agent.core.errors import ConfigError
        from slack_cli_agent.engine.claude_settings import load_settings_file

        with pytest.raises(ConfigError, match="deny"):
            load_settings_file(self.writes(tmp_path, '{"permissions": {"deny": "Bash"}}'))


class TestFileVanishedAfterStartupRejected:
    """A settings file deleted after the startup check would let requests run with no deny.

    EngineSettingsCheck only looks at startup, so a later deletion or emptied deny would run
    unconstrained and unlogged; running silently is the worst outcome, so the turn is stopped.
    """

    @staticmethod
    def writes(tmp_path, content: str):
        path = tmp_path / "s.json"
        path.write_text(content, encoding="utf-8")
        return path

    def test_config_error_when_a_file_once_seen_disappears(self, tmp_path) -> None:
        from slack_cli_agent.core.errors import ConfigError
        from slack_cli_agent.engine.claude_settings import load_settings_file

        path = self.writes(tmp_path, '{"permissions": {"deny": ["Bash"]}}')
        load_settings_file(path)
        path.unlink()
        with pytest.raises(ConfigError, match="사라"):
            load_settings_file(path)

    def test_path_is_written_in_exception(self, tmp_path) -> None:
        """The operator has to know which file to restore."""
        from slack_cli_agent.core.errors import ConfigError
        from slack_cli_agent.engine.claude_settings import load_settings_file

        path = self.writes(tmp_path, "{}")
        load_settings_file(path)
        path.unlink()
        with pytest.raises(ConfigError, match=str(path)):
            load_settings_file(path)

    def test_a_file_that_never_existed_stays_an_empty_fragment(self, tmp_path) -> None:
        """A trust-level overlay is normally absent, and a freshly installed bot must start."""
        from slack_cli_agent.engine.claude_settings import load_settings_file

        path = tmp_path / "없다.json"
        assert load_settings_file(path) == {}
        assert load_settings_file(path) == {}

    def test_does_not_block_deny_shrinking_by_looking_at_one_file_only(self, tmp_path) -> None:
        """One fragment's empty deny proves nothing: the shared file's deny still ships that turn."""
        from slack_cli_agent.engine.claude_settings import load_settings_file

        path = self.writes(tmp_path, '{"permissions": {"deny": ["Bash"]}}')
        load_settings_file(path)
        path.write_text('{"permissions": {"deny": []}}', encoding="utf-8")
        assert load_settings_file(path) == {"permissions": {"deny": []}}

    def test_file_without_deny_keeps_passing(self, tmp_path) -> None:
        """An overlay file holding only hooks must not be required to carry deny."""
        from slack_cli_agent.engine.claude_settings import load_settings_file

        path = self.writes(tmp_path, '{"env": {"A": "1"}}')
        load_settings_file(path)
        assert load_settings_file(path) == {"env": {"A": "1"}}

    def test_passes_even_when_deny_increases(self, tmp_path) -> None:
        from slack_cli_agent.engine.claude_settings import load_settings_file

        path = self.writes(tmp_path, '{"permissions": {"deny": ["Bash"]}}')
        load_settings_file(path)
        path.write_text('{"permissions": {"deny": ["Bash", "Write"]}}', encoding="utf-8")
        assert load_settings_file(path)["permissions"]["deny"] == ["Bash", "Write"]

    def test_clearing_memory_makes_it_an_empty_fragment_again(self, tmp_path) -> None:
        """Restarting the bot makes what it sees then the new baseline; tests use it to isolate."""
        from slack_cli_agent.engine.claude_settings import (
            load_settings_file,
            reset_settings_ledger,
        )

        path = self.writes(tmp_path, '{"permissions": {"deny": ["Bash"]}}')
        load_settings_file(path)
        path.unlink()
        reset_settings_ledger()
        assert load_settings_file(path) == {}


class TestDenyDisappearanceJudgedByMergedResult:
    """The unit of judgement is the document claude actually receives: judging per file blocks
    a legitimate narrowing and cannot tell narrowing apart from disappearance.
    """

    @staticmethod
    def writes(tmp_path, name: str, content: str):
        path = tmp_path / name
        path.write_text(content, encoding="utf-8")
        return path

    def test_passes_if_only_the_overlay_deny_is_empty(self, tmp_path) -> None:
        from slack_cli_agent.engine.claude_settings import load_merged_settings

        common = self.writes(tmp_path, "공통.json", '{"permissions": {"deny": ["Bash"]}}')
        overlay = self.writes(tmp_path, "덧.json", '{"permissions": {"deny": ["Write"]}}')
        load_merged_settings(common, overlay)
        overlay.write_text('{"permissions": {"deny": []}}', encoding="utf-8")
        assert load_merged_settings(common, overlay)["permissions"]["deny"] == ["Bash"]

    def test_an_empty_merge_result_is_a_config_error(self, tmp_path) -> None:
        from slack_cli_agent.core.errors import ConfigError
        from slack_cli_agent.engine.claude_settings import load_merged_settings

        common = self.writes(tmp_path, "공통.json", '{"permissions": {"deny": ["Bash"]}}')
        overlay = self.writes(tmp_path, "덧.json", "{}")
        load_merged_settings(common, overlay)
        common.write_text('{"permissions": {"deny": []}}', encoding="utf-8")
        with pytest.raises(ConfigError, match="deny"):
            load_merged_settings(common, overlay)

    def test_path_is_written_in_exception(self, tmp_path) -> None:
        """The operator has to know which file to restore."""
        from slack_cli_agent.core.errors import ConfigError
        from slack_cli_agent.engine.claude_settings import load_merged_settings

        common = self.writes(tmp_path, "공통.json", '{"permissions": {"deny": ["Bash"]}}')
        load_merged_settings(common)
        common.write_text("{}", encoding="utf-8")
        with pytest.raises(ConfigError, match=str(common)):
            load_merged_settings(common)

    def test_a_different_fragment_set_gives_a_different_baseline(self, tmp_path) -> None:
        """Each trust level is a different document; one shared baseline would trip a level that
        carries no deny of its own."""
        from slack_cli_agent.engine.claude_settings import load_merged_settings

        common = self.writes(tmp_path, "공통.json", '{"env": {"A": "1"}}')
        owner = self.writes(tmp_path, "owner.json", '{"permissions": {"deny": ["Bash"]}}')
        general = self.writes(tmp_path, "general.json", "{}")
        load_merged_settings(common, owner)
        assert load_merged_settings(common, general) == {"env": {"A": "1"}}

    def test_increased_deny_becomes_new_baseline(self, tmp_path) -> None:
        from slack_cli_agent.core.errors import ConfigError
        from slack_cli_agent.engine.claude_settings import load_merged_settings

        common = self.writes(tmp_path, "공통.json", "{}")
        load_merged_settings(common)
        common.write_text('{"permissions": {"deny": ["Bash"]}}', encoding="utf-8")
        load_merged_settings(common)
        common.write_text("{}", encoding="utf-8")
        with pytest.raises(ConfigError, match="deny"):
            load_merged_settings(common)
