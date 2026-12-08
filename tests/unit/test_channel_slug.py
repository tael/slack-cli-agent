"""Slug for knowledge files and reply archives, in order: DM, knowledge alias, channel name."""

from __future__ import annotations

from slack_cli_agent.config.channel import ChannelConfig, channel_slug


def _config(**data):
    return ChannelConfig.from_dict("C1", data)


class TestSlugDerivation:
    def test_dm_shares_one_name(self) -> None:
        assert channel_slug("D0AAA", None) == "dm"

    def test_dm_shared_even_with_config(self) -> None:
        """Registering a DM must not split the knowledge file per conversation."""
        assert channel_slug("D0AAA", _config(name="누구와의대화")) == "dm"

    def test_dm_precedes_even_knowledge(self) -> None:
        assert channel_slug("D0AAA", _config(name="n", knowledge="개발")) == "dm"

    def test_group_dm_is_not_bundled(self) -> None:
        """Group DMs are read by many people, so they must not share 1:1 knowledge."""
        assert channel_slug("G0AAA", _config(name="그룹")) == "그룹"

    def test_knowledge_takes_precedence_over_the_name(self) -> None:
        assert channel_slug("C1", _config(name="개발-비공개", knowledge="개발")) == "개발"

    def test_without_knowledge_uses_the_name(self) -> None:
        assert channel_slug("C1", _config(name="개발")) == "개발"

    def test_channel_id_is_used_without_config(self) -> None:
        assert channel_slug("C1", None) == "C1"

    def test_uses_channel_id_when_no_name_either(self) -> None:
        assert channel_slug("C1", _config(mode="default")) == "C1"


class Test_KnowledgeIsASingleAlias:
    def test_it_reads_the_string_as_is(self) -> None:
        assert _config(knowledge="개발").knowledge == "개발"

    def test_when_written_as_a_list_it_uses_the_first_item(self) -> None:
        """The slug is one alias, but lists already written in config must not become errors."""
        assert _config(knowledge=["개발", "무시됨"]).knowledge == "개발"

    def test_empty_list_is_same_as_absence(self) -> None:
        assert _config(knowledge=[]).knowledge == ""
