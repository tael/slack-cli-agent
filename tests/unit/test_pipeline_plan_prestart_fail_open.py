"""A plan prestart stage that cannot be built must not end the turn."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from test_pipeline import build_pipeline, make_ctx, ok_response


def _broken_stage(_turn: Any) -> Any:
    raise RuntimeError("stage construction failed")


class TestPlanPrestartFailOpen:
    def test_turn_succeeds_on_the_serial_path_and_audit_records_the_error(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline._plan_prestart_stage = _broken_stage  # type: ignore[method-assign]

        outcome = pipeline.handle(make_ctx())

        assert outcome.ok is True
        assert len(deps["audit"].records) == 1
        record = deps["audit"].records[0]
        assert record["ok"] is True
        assert record["plan_prestart_status"] == "error"
        assert record["plan_prestart_error"] == "RuntimeError"

    def test_a_healthy_stage_leaves_no_error_field(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)

        pipeline.handle(make_ctx())

        assert "plan_prestart_error" not in deps["audit"].records[0]

    def test_an_engine_error_inside_the_with_block_is_not_swallowed(self, tmp_path: Path) -> None:
        pipeline, _deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline._plan_prestart_stage = _broken_stage  # type: ignore[method-assign]
        calls: list[int] = []

        def boom(_turn: Any) -> None:
            calls.append(1)
            raise ValueError("engine call failed")

        pipeline._invoke = boom  # type: ignore[method-assign]

        outcome = pipeline.handle(make_ctx())

        assert calls == [1]
        assert outcome.ok is False
