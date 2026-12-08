"""Channel config writes go through a temp file and replace, so a concurrent read never sees truncated JSON."""

from __future__ import annotations

import json

import pytest

from slack_cli_agent.config.channel import ChannelRegistry
from slack_cli_agent.core.errors import ConfigError


@pytest.fixture
def 설정파일(tmp_path):
    경로 = tmp_path / "channels.json"
    경로.write_text(
        json.dumps({"C1": {"mode": "default", "chat": "normal"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    return 경로


class Test채널설정쓰기:
    def test_일부항목만바꾸고나머지는유지한다(self, 설정파일) -> None:
        registry = ChannelRegistry(설정파일)
        registry.update("C1", {"chat": "quiet"})

        저장된 = json.loads(설정파일.read_text(encoding="utf-8"))
        assert 저장된["C1"]["chat"] == "quiet"
        assert 저장된["C1"]["mode"] == "default"

    def test_쓴값이곧바로읽힌다(self, 설정파일) -> None:
        """With 1-second mtime resolution, two quick writes can leave mtime unchanged.
        A retained cache would then return the first value.
        """
        registry = ChannelRegistry(설정파일)
        registry.update("C1", {"chat": "quiet"})
        registry.update("C1", {"chat": "active"})

        설정 = registry.get("C1")
        assert 설정 is not None
        assert 설정.chat == "active"

    def test_없는채널을바꾸면새로만든다(self, 설정파일) -> None:
        registry = ChannelRegistry(설정파일)
        registry.update("C2", {"mode": "review"})

        설정 = registry.get("C2")
        assert 설정 is not None
        assert 설정.mode == "review"

    def test_알수없는키는보존된다(self, tmp_path) -> None:
        경로 = tmp_path / "c.json"
        경로.write_text(
            json.dumps({"C1": {"mode": "default", "org_admins": ["U1"]}}),
            encoding="utf-8",
        )
        registry = ChannelRegistry(경로)
        registry.update("C1", {"chat": "quiet"})

        저장된 = json.loads(경로.read_text(encoding="utf-8"))
        assert 저장된["C1"]["org_admins"] == ["U1"]

    def test_채널을해제한다(self, 설정파일) -> None:
        registry = ChannelRegistry(설정파일)
        assert registry.remove("C1") is True
        assert registry.get("C1") is None
        assert json.loads(설정파일.read_text(encoding="utf-8")) == {}

    def test_없는채널해제는거짓을돌려준다(self, 설정파일) -> None:
        registry = ChannelRegistry(설정파일)
        assert registry.remove("C_NONE") is False

    def test_파일이없으면만든다(self, tmp_path) -> None:
        경로 = tmp_path / "새디렉터리" / "c.json"
        registry = ChannelRegistry(경로)
        registry.update("C1", {"mode": "default"})
        assert 경로.exists()

    def test_쓰기는원자적이다(self, 설정파일) -> None:
        registry = ChannelRegistry(설정파일)
        원본크기 = 설정파일.stat().st_size
        큰값 = {"persona": "x" * 100_000}
        registry.update("C1", 큰값)

        읽은것 = json.loads(설정파일.read_text(encoding="utf-8"))
        assert len(읽은것["C1"]["persona"]) == 100_000
        assert 설정파일.stat().st_size > 원본크기
        assert list(설정파일.parent.glob("*.tmp*")) == []


class Test채널이름:
    def test_이름을읽는다(self, tmp_path) -> None:
        경로 = tmp_path / "c.json"
        경로.write_text(json.dumps({"C1": {"name": "팀-채널"}}), encoding="utf-8")
        설정 = ChannelRegistry(경로).get("C1")
        assert 설정 is not None
        assert 설정.name == "팀-채널"

    def test_이름이없으면채널ID를쓴다(self, tmp_path) -> None:
        경로 = tmp_path / "c.json"
        경로.write_text(json.dumps({"C1": {}}), encoding="utf-8")
        설정 = ChannelRegistry(경로).get("C1")
        assert 설정 is not None
        assert 설정.name == "C1"


class Test못읽는파일을덮지않는다:
    def test_JSON_오타가_있으면_다른_채널을_안_지운다(self, tmp_path) -> None:
        경로 = tmp_path / "channels.json"
        깨진것 = '{"C1": {"chat": "normal"}, "C2": {"chat": "quiet"},}'
        경로.write_text(깨진것, encoding="utf-8")
        registry = ChannelRegistry(경로)

        with pytest.raises(ConfigError, match="채널 설정"):
            registry.update("C3", {"chat": "quiet"})

        assert 경로.read_text(encoding="utf-8") == 깨진것

    def test_해제도_못_읽는_파일에는_손대지_않는다(self, tmp_path) -> None:
        경로 = tmp_path / "channels.json"
        깨진것 = '{"C1": {"chat": "normal"},}'
        경로.write_text(깨진것, encoding="utf-8")
        registry = ChannelRegistry(경로)

        with pytest.raises(ConfigError):
            registry.remove("C1")

        assert 경로.read_text(encoding="utf-8") == 깨진것

    def test_파일이_아예_없으면_새로_만든다(self, tmp_path) -> None:
        """A missing file is not an unreadable file; it must not block the first registration."""
        registry = ChannelRegistry(tmp_path / "channels.json")

        registry.update("C1", {"chat": "quiet"})

        assert json.loads((tmp_path / "channels.json").read_text(encoding="utf-8"))["C1"]

    def test_최상위가_사전이_아니면_거부한다(self, tmp_path) -> None:
        경로 = tmp_path / "channels.json"
        경로.write_text("[]", encoding="utf-8")
        registry = ChannelRegistry(경로)

        with pytest.raises(ConfigError):
            registry.update("C1", {"chat": "quiet"})
