from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from pipeline_builders import build_pipeline, make_ctx, ok_response
from pipeline_support import swap


def test_missing_model_actual_is_read_from_the_transcript(tmp_path: Path) -> None:
    asked: list[tuple[str, str]] = []

    def turn_model(engine: str, session_id: str, workdir: Any, since_ts: float) -> str | None:
        asked.append((engine, session_id))
        return "gpt-5.6-sol"

    response = replace(ok_response(), model_actual=None, session_id="rollout-1")
    pipeline, deps = build_pipeline(responses=[response], tmp_path=tmp_path)
    swap(pipeline, turn_model=turn_model)
    pipeline.handle(make_ctx(user="U1"))

    assert deps["audit"].records[-1]["model_actual"] == "gpt-5.6-sol"
    assert asked and asked[0][1] == "rollout-1"


def test_engine_reported_model_actual_is_not_overwritten(tmp_path: Path) -> None:
    response = replace(ok_response(), model_actual="claude-haiku-4-5")
    pipeline, deps = build_pipeline(responses=[response], tmp_path=tmp_path)
    swap(pipeline, turn_model=lambda *args: "other")
    pipeline.handle(make_ctx(user="U1"))

    assert deps["audit"].records[-1]["model_actual"] == "claude-haiku-4-5"


def test_failed_lookup_keeps_the_answer(tmp_path: Path) -> None:
    def broken(*args: Any) -> str | None:
        raise OSError("rollout unreadable")

    response = replace(ok_response(), model_actual=None, session_id="rollout-1")
    pipeline, deps = build_pipeline(responses=[response], tmp_path=tmp_path)
    swap(pipeline, turn_model=broken)
    pipeline.handle(make_ctx(user="U1"))

    assert "model_actual" not in deps["audit"].records[-1]
