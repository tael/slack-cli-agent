
from __future__ import annotations

import json
import os
import stat
from collections.abc import Iterator
from pathlib import Path

import pytest

from slack_cli_agent.config.channel import ChannelRegistry
from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.web.editor import ChannelEditor, ProfileEditor

MINIMAL = {
    "name": "example",
    "primary_engine": {"type": "claude", "binary": "claude", "model": "m"},
    "owner_user_id": "U1",
    "troubleshoot_channel": "C1",
}


def write(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def umask_022() -> Iterator[None]:
    old = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(old)


class TestProfileEditorNames:
    def test_returns_profile_names_found_in_search_path_sorted(self, tmp_path: Path) -> None:
        d1 = tmp_path / "a"
        d2 = tmp_path / "b"
        d1.mkdir()
        d2.mkdir()
        write(d1 / "zeta.json", {**MINIMAL, "name": "zeta"})
        write(d2 / "alpha.json", {**MINIMAL, "name": "alpha"})

        editor = ProfileEditor([d1, d2])

        assert editor.names() == ["alpha", "zeta"]

    def test_same_name_in_several_search_paths_is_emitted_once(self, tmp_path: Path) -> None:
        d1 = tmp_path / "a"
        d2 = tmp_path / "b"
        d1.mkdir()
        d2.mkdir()
        write(d1 / "example.json", MINIMAL)
        write(d2 / "example.json", MINIMAL)

        editor = ProfileEditor([d1, d2])

        assert editor.names() == ["example"]

    def test_missing_search_path_gives_empty_list(self, tmp_path: Path) -> None:
        editor = ProfileEditor([tmp_path / "없음"])

        assert editor.names() == []


    def test_sample_profile_is_left_out_of_list(self, tmp_path: Path) -> None:
        """`*.example.json` are sample files committed to the repo, not real bots, so they
        must not mix into the console bot list."""
        base = tmp_path / "profiles"
        base.mkdir()
        (base / "asuka.json").write_text("{}", encoding="utf-8")
        (base / "example.example.json").write_text("{}", encoding="utf-8")

        assert ProfileEditor([base]).names() == ["asuka"]


class TestProfileEditorRead:
    def test_returns_source_json_as_is(self, tmp_path: Path) -> None:
        write(tmp_path / "example.json", MINIMAL)
        editor = ProfileEditor([tmp_path])

        data = editor.read("example")

        assert data == MINIMAL

    def test_reading_missing_name_raises_exception(self, tmp_path: Path) -> None:
        editor = ProfileEditor([tmp_path])

        with pytest.raises(ConfigError):
            editor.read("없음")


class TestProfileEditorSave:
    def test_passing_validation_returns_empty_error_list_and_writes_file(self, tmp_path: Path) -> None:
        write(tmp_path / "example.json", MINIMAL)
        editor = ProfileEditor([tmp_path])

        errors = editor.save("example", {**MINIMAL, "display_name": "새 이름"})

        assert errors == []
        saved = json.loads((tmp_path / "example.json").read_text(encoding="utf-8"))
        assert saved["display_name"] == "새 이름"

    def test_validation_failure_returns_error_list_and_leaves_file_unchanged(self, tmp_path: Path) -> None:
        path = tmp_path / "example.json"
        write(path, MINIMAL)
        editor = ProfileEditor([tmp_path])
        before = path.read_text(encoding="utf-8")

        broken = {**MINIMAL, "owner_user_id": "", "troubleshoot_channel": ""}
        errors = editor.save("example", broken)

        assert errors != []
        assert path.read_text(encoding="utf-8") == before

    def test_data_with_entirely_wrong_structure_also_carries_config_error_message_as_error(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "example.json"
        write(path, MINIMAL)
        editor = ProfileEditor([tmp_path])
        before = path.read_text(encoding="utf-8")

        errors = editor.save("example", {"name": "example"})

        assert errors != []
        assert path.read_text(encoding="utf-8") == before

    def test_missing_name_is_created_new_in_first_search_path_directory(self, tmp_path: Path) -> None:
        d1 = tmp_path / "a"
        d2 = tmp_path / "b"
        d1.mkdir()
        d2.mkdir()
        editor = ProfileEditor([d1, d2])

        errors = editor.save("new", {**MINIMAL, "name": "new"})

        assert errors == []
        assert (d1 / "new.json").is_file()
        assert not (d2 / "new.json").exists()

    def test_saving_goes_through_a_temp_file_and_swaps_with_os_replace(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "example.json"
        write(path, MINIMAL)
        editor = ProfileEditor([tmp_path])
        calls: list[tuple[Path, Path]] = []
        real_replace = os.replace

        def spy_replace(src: str | Path, dst: str | Path) -> None:
            calls.append((Path(src), Path(dst)))
            real_replace(src, dst)

        monkeypatch.setattr(os, "replace", spy_replace)

        editor.save("example", {**MINIMAL, "display_name": "이름2"})

        assert len(calls) == 1
        src, dst = calls[0]
        assert src != dst
        assert src.name != path.name
        assert dst == path
        assert sorted(p.name for p in tmp_path.iterdir()) == ["example.json"]

    def test_failure_before_os_replace_leaves_the_source_as_is(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "example.json"
        write(path, MINIMAL)
        editor = ProfileEditor([tmp_path])
        before = path.read_text(encoding="utf-8")

        def failing_replace(src: object, dst: object) -> None:
            raise OSError("디스크 가득 참 흉내")

        monkeypatch.setattr(os, "replace", failing_replace)

        with pytest.raises(OSError):
            editor.save("example", {**MINIMAL, "display_name": "이름2"})

        assert path.read_text(encoding="utf-8") == before


@pytest.mark.usefixtures("umask_022")
class TestProfileEditorFileMode:
    @pytest.mark.parametrize("mode", [0o600, 0o660, 0o644])
    def test_saving_keeps_the_mode_of_the_existing_profile(self, tmp_path: Path, mode: int) -> None:
        path = tmp_path / "example.json"
        write(path, MINIMAL)
        path.chmod(mode)
        data = {**MINIMAL, "display_name": "새 이름"}

        assert ProfileEditor([tmp_path]).save("example", data) == []

        assert stat.S_IMODE(path.stat().st_mode) == mode
        assert json.loads(path.read_text(encoding="utf-8")) == data

    def test_new_profile_is_owner_only(self, tmp_path: Path) -> None:
        data = {**MINIMAL, "name": "new"}

        assert ProfileEditor([tmp_path]).save("new", data) == []

        path = tmp_path / "new.json"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert json.loads(path.read_text(encoding="utf-8")) == data


class TestChannelEditor:
    def test_list_is_a_flat_dict_list_including_channel_id(self, tmp_path: Path) -> None:
        path = tmp_path / "channels.json"
        write(path, {"C1": {"name": "일반", "mode": "default"}})
        registry = ChannelRegistry(path)
        editor = ChannelEditor(registry)

        result = editor.list()

        assert len(result) == 1
        assert result[0]["channel_id"] == "C1"
        assert result[0]["name"] == "일반"

    def test_knowledge_travels_as_a_string_and_is_stored_as_a_string(self, tmp_path: Path) -> None:
        """The original was a single alias. Passing a list would silently drop the second value."""
        path = tmp_path / "channels.json"
        write(path, {"C1": {"name": "개발-비공개", "knowledge": "개발"}})
        editor = ChannelEditor(ChannelRegistry(path))

        assert editor.list()[0]["knowledge"] == "개발"

        result = editor.update("C1", {"knowledge": "운영"})

        assert result["knowledge"] == "운영"
        raw = json.loads(path.read_text(encoding="utf-8"))
        assert raw["C1"]["knowledge"] == "운영"

    def test_update_uses_the_existing_channelregistry_update_as_is(self, tmp_path: Path) -> None:
        path = tmp_path / "channels.json"
        write(path, {"C1": {"name": "일반"}})
        registry = ChannelRegistry(path)
        editor = ChannelEditor(registry)

        result = editor.update("C1", {"mode": "silent"})

        assert result["mode"] == "silent"
        raw = json.loads(path.read_text(encoding="utf-8"))
        assert raw["C1"]["mode"] == "silent"
