"""Slug for knowledge files and reply archives, in order: DM, knowledge alias, channel name."""

from __future__ import annotations

from slack_cli_agent.config.channel import ChannelConfig, channel_slug


def _config(**data):
    return ChannelConfig.from_dict("C1", data)


class Test슬러그_산출:
    def test_DM_은_한_이름을_공유한다(self) -> None:
        assert channel_slug("D0AAA", None) == "dm"

    def test_DM_은_설정이_있어도_공유한다(self) -> None:
        """Registering a DM must not split the knowledge file per conversation."""
        assert channel_slug("D0AAA", _config(name="누구와의대화")) == "dm"

    def test_DM_은_knowledge_보다도_앞선다(self) -> None:
        assert channel_slug("D0AAA", _config(name="n", knowledge="개발")) == "dm"

    def test_그룹_DM_은_묶지_않는다(self) -> None:
        """Group DMs are read by many people, so they must not share 1:1 knowledge."""
        assert channel_slug("G0AAA", _config(name="그룹")) == "그룹"

    def test_knowledge_가_이름보다_앞선다(self) -> None:
        assert channel_slug("C1", _config(name="개발-비공개", knowledge="개발")) == "개발"

    def test_knowledge_가_없으면_이름을_쓴다(self) -> None:
        assert channel_slug("C1", _config(name="개발")) == "개발"

    def test_설정이_없으면_채널_ID_를_쓴다(self) -> None:
        assert channel_slug("C1", None) == "C1"

    def test_이름도_없으면_채널_ID_를_쓴다(self) -> None:
        assert channel_slug("C1", _config(mode="default")) == "C1"


class Test_knowledge_는_별칭_하나다:
    def test_문자열을_그대로_읽는다(self) -> None:
        assert _config(knowledge="개발").knowledge == "개발"

    def test_목록으로_적혀_있으면_첫_항목을_쓴다(self) -> None:
        """The slug is one alias, but lists already written in config must not become errors."""
        assert _config(knowledge=["개발", "무시됨"]).knowledge == "개발"

    def test_빈_목록은_없는_것과_같다(self) -> None:
        assert _config(knowledge=[]).knowledge == ""
