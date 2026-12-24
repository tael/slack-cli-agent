"""A watch verdict is left in the audit for every posted answer.

For the `[[NOWATCH]]` verdict-rate tally. The audit log records whether the model
explicitly said no watch is needed (`[[NOWATCH]]`), set a watch, or did neither
(missing), so the verdict rate can be aggregated. Silent responses post nothing, so
they are excluded.
"""

from __future__ import annotations

from pathlib import Path

from pipeline_builders import build_pipeline, make_ctx, ok_response

from slack_cli_agent.observability.audit import IncidentKind


def _verdicts(deps: dict) -> list[str]:
    return [
        inc["verdict"]
        for inc in deps["audit"].incidents
        if inc["kind"] == IncidentKind.WATCH_VERDICT.value
    ]


class TestWatchVerdictAudit:
    def test_nowatch_marker_gives_nowatch_verdict(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="끝났습니다.\n[[NOWATCH]]")], tmp_path=tmp_path
        )
        pipeline.handle(make_ctx())
        assert _verdicts(deps) == ["nowatch"]
        # # The marker itself is not shown on the human-facing screen.
        assert "[[NOWATCH]]" not in deps["publisher"].posted[0]["text"]

    def test_without_watch_or_marker_verdict_is_missing(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="그냥 평범한 답변입니다.")], tmp_path=tmp_path
        )
        pipeline.handle(make_ctx())
        assert _verdicts(deps) == ["missing"]

    def test_one_verdict_is_recorded_per_posted_reply(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="답변입니다")], tmp_path=tmp_path
        )
        pipeline.handle(make_ctx())
        assert len(_verdicts(deps)) == 1
