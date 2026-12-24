from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from pipeline_builders import FakeToolPostMerge, build_pipeline, make_ctx, ok_response
from pipeline_support import swap


def _claude(body: str = "답") -> Any:
    return replace(ok_response(body), engine="claude")


def _usage(called: tuple[str, ...], blocked: tuple[str, ...] = ()) -> Any:
    seen: list[tuple[str, str]] = []

    def usage(engine: str, session: str, workdir: Any, start: float) -> Any:
        seen.append((engine, session))
        return called, blocked

    usage.seen = seen  # type: ignore[attr-defined]
    return usage


def _run(tmp_path: Path, usage: Any, response: Any, merger: FakeToolPostMerge) -> Any:
    pipeline, parts = build_pipeline(responses=[response], tool_post_merger=merger, tmp_path=tmp_path)
    swap(pipeline, turn_tool_usage=usage)
    pipeline.handle(make_ctx())
    return parts


class TestToolPostLookupIsSkippedWhenNoToolRan:
    def test_a_claude_turn_with_no_tool_call_does_not_look_for_a_file_post(self, tmp_path: Path) -> None:
        merger = FakeToolPostMerge("1700000000.000999")
        parts = _run(tmp_path, _usage(()), _claude(), merger)
        assert merger.calls == []
        assert parts["publisher"].posted[-1]["text"] == "답"

    def test_a_turn_that_called_a_tool_still_looks(self, tmp_path: Path) -> None:
        merger = FakeToolPostMerge("1700000000.000999")
        _run(tmp_path, _usage(("mcp__x__csv_post_from_sql",)), _claude(), merger)
        assert len(merger.calls) == 1

    def test_an_unreadable_transcript_still_looks(self, tmp_path: Path) -> None:
        merger = FakeToolPostMerge(None)
        _run(tmp_path, lambda *a: None, _claude(), merger)
        assert len(merger.calls) == 1

    def test_an_engine_that_reports_no_tools_still_looks(self, tmp_path: Path) -> None:
        merger = FakeToolPostMerge(None)
        _run(tmp_path, _usage(()), replace(ok_response(), engine="codex"), merger)
        assert len(merger.calls) == 1

    def test_a_turn_without_a_tool_reader_still_looks(self, tmp_path: Path) -> None:
        merger = FakeToolPostMerge(None)
        pipeline, _ = build_pipeline(responses=[_claude()], tool_post_merger=merger, tmp_path=tmp_path)
        swap(pipeline, turn_tool_usage=None)
        pipeline.handle(make_ctx())
        assert len(merger.calls) == 1
