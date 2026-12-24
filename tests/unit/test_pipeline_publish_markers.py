"""Wiring of pre-publish marker cleanup.

Checks that core/pipeline.py applies strip_unknown_tags and resolve_recipient on the
output path. The marker functions themselves are covered by test_markers.py and
test_markers_recipient.py; here only the call right before posting is checked.
"""

from __future__ import annotations

from pathlib import Path

from pipeline_builders import build_pipeline, make_ctx, ok_response


class TestPrePostMarkerCleanup:
    def test_undeclared_marker_alone_on_a_line_disappears_from_human_screen(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="처리했습니다.\n[[깜짝표식]]")],
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())
        posted = deps["publisher"].posted[0]["text"]
        assert "[[깜짝표식]]" not in posted
        assert posted == "처리했습니다."

    def test_an_undeclared_marker_is_recorded_in_the_audit(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="처리했습니다.\n[[깜짝표식]]")],
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())
        kinds = [i["kind"] for i in deps["audit"].incidents]
        assert "unknown_tag" in kinds

    def test_recipient_marker_does_not_leak_into_post_body(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="핵심 한 줄입니다.\n[[RECIPIENT:OWNER]]")],
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())
        posted = deps["publisher"].posted[0]["text"]
        assert "RECIPIENT" not in posted
        assert posted == "핵심 한 줄입니다."

    def test_marker_in_code_block_is_preserved(self, tmp_path: Path) -> None:
        body = "표식 예시입니다:\n```\n[[WATCH: 예시]]\n```"
        pipeline, deps = build_pipeline(
            responses=[ok_response(body=body)], tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())
        posted = deps["publisher"].posted[0]["text"]
        assert "[[WATCH: 예시]]" in posted

    def test_body_without_a_marker_is_unchanged(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="그냥 평범한 답변입니다.")],
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())
        assert deps["publisher"].posted[0]["text"] == "그냥 평범한 답변입니다."
        kinds = [i["kind"] for i in deps["audit"].incidents]
        assert "unknown_tag" not in kinds
