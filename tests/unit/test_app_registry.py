"""App registry and daily audit."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from slack_cli_agent.slack.app_registry import (
    AppEntry,
    AppRegistry,
    AuditFinding,
    audit,
    read_bot_token,
)


class Test레지스트리:
    def test_등록한_항목을_이름으로_되찾는다(self, tmp_path: Path) -> None:
        registry = AppRegistry(tmp_path / "registry.json")
        registry.register(AppEntry("shinji", "example", "A01", tmp_path / "shinji.json"))
        항목 = registry.get("shinji")
        assert 항목 is not None
        assert 항목.app_id == "A01"
        assert 항목.workspace == "example"

    def test_없는_파일이면_빈_목록이다(self, tmp_path: Path) -> None:
        assert AppRegistry(tmp_path / "없다.json").entries() == []

    def test_같은_이름을_다시_등록하면_덮어쓴다(self, tmp_path: Path) -> None:
        registry = AppRegistry(tmp_path / "registry.json")
        registry.register(AppEntry("shinji", "example", "A01", tmp_path / "s.json"))
        registry.register(AppEntry("shinji", "example", "A02", tmp_path / "s.json"))
        항목 = registry.get("shinji")
        assert 항목 is not None
        assert 항목.app_id == "A02"
        assert len(registry.entries()) == 1

    def test_이름순으로_낸다(self, tmp_path: Path) -> None:
        # Write the file directly: going through register would measure its sorting on save, not the sorting in
        # entries().
        path = tmp_path / "registry.json"
        path.write_text(json.dumps({
            name: {"workspace": "example", "app_id": "A1", "manifest": f"{name}.json"}
            for name in ("shinji", "rei", "asuka")
        }, ensure_ascii=False), encoding="utf-8")
        assert [항목.name for 항목 in AppRegistry(path).entries()] == ["asuka", "rei", "shinji"]

    def test_app_id_가_담기므로_소유자만_읽게_한다(self, tmp_path: Path) -> None:
        path = tmp_path / "registry.json"
        AppRegistry(path).register(AppEntry("shinji", "example", "A01", tmp_path / "s.json"))
        assert path.stat().st_mode & 0o777 == 0o600

    def test_망가진_파일은_빈_목록으로_읽는다(self, tmp_path: Path) -> None:
        path = tmp_path / "registry.json"
        path.write_text("{ 깨짐", encoding="utf-8")
        assert AppRegistry(path).entries() == []

    def test_저장_형식이_사람이_읽을_수_있는_json이다(self, tmp_path: Path) -> None:
        path = tmp_path / "registry.json"
        AppRegistry(path).register(AppEntry("신지", "example", "A01", tmp_path / "s.json"))
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["신지"]["app_id"] == "A01"
        assert "신지" in path.read_text(encoding="utf-8")


class Test감사:
    def _항목(self, name: str) -> AppEntry:
        return AppEntry(name, "example", f"A-{name}", Path(f"/tmp/{name}.json"))

    def test_차이가_없으면_보고할_것이_없다(self) -> None:
        결과 = audit([self._항목("shinji")], compare=lambda entry: [])
        assert 결과 == []

    def test_차이를_봇_이름과_함께_낸다(self) -> None:
        결과 = audit([self._항목("shinji")], compare=lambda entry: ["features.app_home 없음"])
        assert 결과 == [
            AuditFinding(name="shinji", differences=("features.app_home 없음",), error=""),
        ]

    def test_한_봇이_실패해도_나머지를_계속_본다(self) -> None:
        def compare(entry: AppEntry) -> list[str]:
            if entry.name == "rei":
                raise RuntimeError("토큰 만료")
            return []

        결과 = audit([self._항목("asuka"), self._항목("rei"), self._항목("shinji")], compare=compare)
        assert [(항목.name, 항목.error) for 항목 in 결과] == [("rei", "토큰 만료")]

    def test_실패는_차이_없음과_구분된다(self) -> None:
        결과 = audit([self._항목("rei")], compare=_던진다)
        assert 결과[0].differences == ()
        assert 결과[0].error


def _던진다(entry: AppEntry) -> list[str]:
    raise RuntimeError("조회 실패")


class Test봇토큰읽기:
    """A bot that lost its app ID recovers it with its own bot token. The token location differs per bot: the old form
    (.slack_bot_token) and credentials.json both exist.
    """

    def test_옛_형태_파일에서_읽는다(self, tmp_path: Path) -> None:
        (tmp_path / ".slack_bot_token").write_text("xoxb-옛것\n", encoding="utf-8")
        assert read_bot_token(tmp_path) == "xoxb-옛것"

    def test_credentials_json_에서_읽는다(self, tmp_path: Path) -> None:
        (tmp_path / "credentials.json").write_text(
            json.dumps({"bot_token": "xoxb-새것"}), encoding="utf-8")
        assert read_bot_token(tmp_path) == "xoxb-새것"

    def test_둘_다_있으면_옛_형태를_쓴다(self, tmp_path: Path) -> None:
        """run.sh passes the environment variables in this order; choosing differently would look up a
        different app than the running bot.
        """
        (tmp_path / ".slack_bot_token").write_text("xoxb-옛것", encoding="utf-8")
        (tmp_path / "credentials.json").write_text(
            json.dumps({"bot_token": "xoxb-새것"}), encoding="utf-8")
        assert read_bot_token(tmp_path) == "xoxb-옛것"

    def test_아무_데도_없으면_빈_문자열이다(self, tmp_path: Path) -> None:
        assert read_bot_token(tmp_path) == ""


class Test없음과못읽음을가른다:
    """If zero entries cannot be told from a read failure, the audit passes silently."""

    def test_파일이_없으면_설정된_적이_없다(self, tmp_path: Path) -> None:
        assert AppRegistry(tmp_path / "없다.json").is_configured() is False

    def test_파일이_있으면_설정된_것으로_본다(self, tmp_path: Path) -> None:
        path = tmp_path / "registry.json"
        path.write_text("{}", encoding="utf-8")

        assert AppRegistry(path).is_configured() is True

    def test_망가진_파일은_경고를_남긴다(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        path = tmp_path / "registry.json"
        path.write_text("{망가짐", encoding="utf-8")

        with caplog.at_level(logging.WARNING):
            assert AppRegistry(path).entries() == []

        assert str(path) in caplog.text

    def test_없는_파일은_경고를_안_남긴다(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            AppRegistry(tmp_path / "없다.json").entries()

        assert caplog.text == ""

    def test_경로를_드러낸다(self, tmp_path: Path) -> None:
        path = tmp_path / "registry.json"

        assert AppRegistry(path).path == path
