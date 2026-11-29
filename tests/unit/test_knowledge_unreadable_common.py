"""An unreadable common knowledge file must not fail the request.

A knowledge file can be a symlink into an iCloud vault; reading it before the target is
materialized raises `OSError: [Errno 11] Resource deadlock avoided`. That escaped system
prompt assembly and failed whole requests.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from slack_cli_agent.prompt.knowledge import KnowledgeLoader


def _loader(tmp_path: Path) -> KnowledgeLoader:
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    (knowledge / "_common.md").write_text("공통 지식 원문", encoding="utf-8")
    (knowledge / "general.md").write_text("채널 지식 원문", encoding="utf-8")
    return KnowledgeLoader(tmp_path / "PERSONA.md", knowledge)


def _raise_oserror(_self: Path, **_kwargs: object) -> str:
    raise OSError(11, "Resource deadlock avoided")


def _unreadable_common(tmp_path: Path) -> Path:
    """A `_*.md` that raises `OSError` on read: a directory stands in for the dangling symlink."""
    broken = tmp_path / "knowledge" / "_색인.md"
    broken.mkdir()
    return broken


def test_공통_파일_읽기가_실패해도_나머지_지식이_실린다(tmp_path: Path) -> None:
    loader = _loader(tmp_path)
    _unreadable_common(tmp_path)

    text, _ = loader.knowledge_selection("general", "아무 요청")

    assert "공통 지식 원문" in text
    assert "채널 지식 원문" in text


def test_모든_공통_파일이_Errno11이어도_예외가_나가지_않는다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    loader = _loader(tmp_path)
    monkeypatch.setattr(Path, "read_text", _raise_oserror)

    text, _ = loader.knowledge_selection("general", "아무 요청")

    assert isinstance(text, str)


def test_못_읽은_파일은_싣지_않은_목록에_경로로_남는다(tmp_path: Path) -> None:
    loader = _loader(tmp_path)
    broken = _unreadable_common(tmp_path)

    text, _ = loader.knowledge_selection("general", "아무 요청")

    assert str(broken) in text
