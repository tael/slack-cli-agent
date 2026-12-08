from __future__ import annotations

from slack_cli_agent.core.channel_kind import is_direct_message_channel


class TestDM여부판정:
    def test_D로_시작하면_DM이다(self) -> None:
        assert is_direct_message_channel("D12345")

    def test_C로_시작하면_DM이_아니다(self) -> None:
        assert not is_direct_message_channel("C12345")

    def test_G로_시작하는_그룹_DM도_DM이_아니다(self) -> None:
        assert not is_direct_message_channel("G12345")

    def test_빈_문자열은_DM이_아니다(self) -> None:
        assert not is_direct_message_channel("")
