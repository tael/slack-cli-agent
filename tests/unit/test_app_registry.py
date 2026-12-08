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


class TestRegistry:
    def test_a_registered_item_is_found_again_by_name(self, tmp_path: Path) -> None:
        registry = AppRegistry(tmp_path / "registry.json")
        registry.register(AppEntry("shinji", "example", "A01", tmp_path / "shinji.json"))
        item = registry.get("shinji")
        assert item is not None
        assert item.app_id == "A01"
        assert item.workspace == "example"

    def test_a_nonexistent_file_gives_an_empty_list(self, tmp_path: Path) -> None:
        assert AppRegistry(tmp_path / "없다.json").entries() == []

    def test_reregistering_same_name_overwrites(self, tmp_path: Path) -> None:
        registry = AppRegistry(tmp_path / "registry.json")
        registry.register(AppEntry("shinji", "example", "A01", tmp_path / "s.json"))
        registry.register(AppEntry("shinji", "example", "A02", tmp_path / "s.json"))
        item = registry.get("shinji")
        assert item is not None
        assert item.app_id == "A02"
        assert len(registry.entries()) == 1

    def test_emits_in_name_order(self, tmp_path: Path) -> None:
        # Write the file directly: going through register would measure its sorting on save, not the sorting in
        # entries().
        path = tmp_path / "registry.json"
        path.write_text(json.dumps({
            name: {"workspace": "example", "app_id": "A1", "manifest": f"{name}.json"}
            for name in ("shinji", "rei", "asuka")
        }, ensure_ascii=False), encoding="utf-8")
        assert [item.name for item in AppRegistry(path).entries()] == ["asuka", "rei", "shinji"]

    def test_app_id_included_so_only_owner_can_read(self, tmp_path: Path) -> None:
        path = tmp_path / "registry.json"
        AppRegistry(path).register(AppEntry("shinji", "example", "A01", tmp_path / "s.json"))
        assert path.stat().st_mode & 0o777 == 0o600

    def test_a_corrupted_file_is_read_as_an_empty_list(self, tmp_path: Path) -> None:
        path = tmp_path / "registry.json"
        path.write_text("{ 깨짐", encoding="utf-8")
        assert AppRegistry(path).entries() == []

    def test_the_save_form_is_human_readable_json(self, tmp_path: Path) -> None:
        path = tmp_path / "registry.json"
        AppRegistry(path).register(AppEntry("신지", "example", "A01", tmp_path / "s.json"))
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["신지"]["app_id"] == "A01"
        assert "신지" in path.read_text(encoding="utf-8")


class TestAudit:
    def _item(self, name: str) -> AppEntry:
        return AppEntry(name, "example", f"A-{name}", Path(f"/tmp/{name}.json"))

    def test_no_difference_means_nothing_to_report(self) -> None:
        result = audit([self._item("shinji")], compare=lambda entry: [])
        assert result == []

    def test_emits_the_difference_with_the_bot_name(self) -> None:
        result = audit([self._item("shinji")], compare=lambda entry: ["features.app_home 없음"])
        assert result == [
            AuditFinding(name="shinji", differences=("features.app_home 없음",), error=""),
        ]

    def test_keeps_watching_the_rest_even_if_one_bot_fails(self) -> None:
        def compare(entry: AppEntry) -> list[str]:
            if entry.name == "rei":
                raise RuntimeError("토큰 만료")
            return []

        result = audit([self._item("asuka"), self._item("rei"), self._item("shinji")], compare=compare)
        assert [(item.name, item.error) for item in result] == [("rei", "토큰 만료")]

    def test_failure_is_distinguished_from_no_difference(self) -> None:
        result = audit([self._item("rei")], compare=_throws)
        assert result[0].differences == ()
        assert result[0].error


def _throws(entry: AppEntry) -> list[str]:
    raise RuntimeError("조회 실패")


class TestBotTokenReading:
    """A bot that lost its app ID recovers it with its own bot token. The token location differs per bot: the old form
    (.slack_bot_token) and credentials.json both exist.
    """

    def test_reads_from_old_shape_file(self, tmp_path: Path) -> None:
        (tmp_path / ".slack_bot_token").write_text("xoxb-옛것\n", encoding="utf-8")
        assert read_bot_token(tmp_path) == "xoxb-옛것"

    def test_reads_from_credentials_json(self, tmp_path: Path) -> None:
        (tmp_path / "credentials.json").write_text(
            json.dumps({"bot_token": "xoxb-새것"}), encoding="utf-8")
        assert read_bot_token(tmp_path) == "xoxb-새것"

    def test_if_both_exist_the_old_shape_is_used(self, tmp_path: Path) -> None:
        """run.sh passes the environment variables in this order; choosing differently would look up a
        different app than the running bot.
        """
        (tmp_path / ".slack_bot_token").write_text("xoxb-옛것", encoding="utf-8")
        (tmp_path / "credentials.json").write_text(
            json.dumps({"bot_token": "xoxb-새것"}), encoding="utf-8")
        assert read_bot_token(tmp_path) == "xoxb-옛것"

    def test_nowhere_found_is_empty_string(self, tmp_path: Path) -> None:
        assert read_bot_token(tmp_path) == ""


class TestDistinguishesAbsentFromUnreadable:
    """If zero entries cannot be told from a read failure, the audit passes silently."""

    def test_missing_file_means_never_configured(self, tmp_path: Path) -> None:
        assert AppRegistry(tmp_path / "없다.json").is_configured() is False

    def test_file_present_is_seen_as_configured(self, tmp_path: Path) -> None:
        path = tmp_path / "registry.json"
        path.write_text("{}", encoding="utf-8")

        assert AppRegistry(path).is_configured() is True

    def test_a_corrupted_file_leaves_a_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        path = tmp_path / "registry.json"
        path.write_text("{망가짐", encoding="utf-8")

        with caplog.at_level(logging.WARNING):
            assert AppRegistry(path).entries() == []

        assert str(path) in caplog.text

    def test_missing_file_leaves_no_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            AppRegistry(tmp_path / "없다.json").entries()

        assert caplog.text == ""

    def test_reveals_the_path(self, tmp_path: Path) -> None:
        path = tmp_path / "registry.json"

        assert AppRegistry(path).path == path
