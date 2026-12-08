from __future__ import annotations

from slack_cli_agent.core.channel_kind import is_direct_message_channel


class TestDmDetermination:
    def test_starting_with_d_is_dm(self) -> None:
        assert is_direct_message_channel("D12345")

    def test_starting_with_c_is_not_dm(self) -> None:
        assert not is_direct_message_channel("C12345")

    def test_group_dm_starting_with_g_is_not_dm(self) -> None:
        assert not is_direct_message_channel("G12345")

    def test_empty_string_is_not_dm(self) -> None:
        assert not is_direct_message_channel("")
