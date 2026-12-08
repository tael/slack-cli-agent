from __future__ import annotations

import os
from pathlib import Path

import pytest

from slack_cli_agent.web.files import FileEditor, PathEscapeError


class TestNameList:
    def test_missing_root_gives_an_empty_list(self, tmp_path: Path) -> None:
        editor = FileEditor(tmp_path / "없음")
        assert editor.names() == []

    def test_returns_names_stripped_of_extensions_sorted(self, tmp_path: Path) -> None:
        (tmp_path / "b.md").write_text("나", encoding="utf-8")
        (tmp_path / "a.md").write_text("가", encoding="utf-8")
        (tmp_path / "c.txt").write_text("다른 확장자", encoding="utf-8")
        editor = FileEditor(tmp_path)
        assert editor.names() == ["a", "b"]


class TestReading:
    def test_reads_existing_file(self, tmp_path: Path) -> None:
        (tmp_path / "greeting.md").write_text("안녕하세요", encoding="utf-8")
        editor = FileEditor(tmp_path)
        assert editor.read("greeting") == "안녕하세요"

    def test_reading_missing_file_is_exception(self, tmp_path: Path) -> None:
        editor = FileEditor(tmp_path)
        with pytest.raises(PathEscapeError):
            editor.read("없는파일")


class TestPathEscapeRejected:
    def test_rejects_parent_directory_reference(self, tmp_path: Path) -> None:
        root = tmp_path / "state" / "prompts"
        root.mkdir(parents=True)
        secret = tmp_path / "secret.md"
        secret.write_text("비밀", encoding="utf-8")
        editor = FileEditor(root)
        with pytest.raises(PathEscapeError):
            editor.read("../../secret")

    def test_an_absolute_path_is_rejected(self, tmp_path: Path) -> None:
        root = tmp_path / "state" / "prompts"
        root.mkdir(parents=True)
        outside = tmp_path / "outside.md"
        outside.write_text("바깥", encoding="utf-8")
        editor = FileEditor(root)
        with pytest.raises(PathEscapeError):
            editor.read(str(outside))

    def test_rejects_symbolic_link_pointing_outside(self, tmp_path: Path) -> None:
        root = tmp_path / "state" / "prompts"
        root.mkdir(parents=True)
        outside = tmp_path / "outside.md"
        outside.write_text("바깥", encoding="utf-8")
        link = root / "link.md"
        os.symlink(outside, link)
        editor = FileEditor(root)
        with pytest.raises(PathEscapeError):
            editor.read("link")

    def test_same_rejection_applies_to_writes(self, tmp_path: Path) -> None:
        root = tmp_path / "state" / "prompts"
        root.mkdir(parents=True)
        editor = FileEditor(root)
        with pytest.raises(PathEscapeError):
            editor.write("../escape", "내용")


class TestWriting:
    def test_replaces_through_temporary_file(self, tmp_path: Path) -> None:
        editor = FileEditor(tmp_path)
        editor.write("guide", "새 내용")
        assert (tmp_path / "guide.md").read_text(encoding="utf-8") == "새 내용"
        assert list(tmp_path.glob("*.tmp")) == []

    def test_creates_the_root_when_missing(self, tmp_path: Path) -> None:
        root = tmp_path / "state" / "prompts"
        editor = FileEditor(root)
        editor.write("guide", "내용")
        assert (root / "guide.md").read_text(encoding="utf-8") == "내용"

    def test_rejects_saving_empty_body(self, tmp_path: Path) -> None:
        (tmp_path / "guide.md").write_text("기존 내용", encoding="utf-8")
        editor = FileEditor(tmp_path)
        with pytest.raises(ValueError):
            editor.write("guide", "")
        assert (tmp_path / "guide.md").read_text(encoding="utf-8") == "기존 내용"

    def test_whitespace_only_body_is_rejected(self, tmp_path: Path) -> None:
        editor = FileEditor(tmp_path)
        with pytest.raises(ValueError):
            editor.write("guide", "   \n  ")
