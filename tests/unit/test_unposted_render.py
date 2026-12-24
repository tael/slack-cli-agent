"""A Mermaid diagram rendered but never posted to Slack is recovered.

The render tool only makes a local PNG, so the model may report done while the
person sees nothing.
"""

from __future__ import annotations

from typing import Any

from pipeline_builders import build_pipeline, make_ctx, ok_response

from slack_cli_agent.core.unposted_render import (
    NOTICE_UNPOSTED_RENDER,
    rendered_and_posted,
    rendered_without_posting,
    unposted_render_prompt,
)
from slack_cli_agent.engine.base import EngineResponse
from slack_cli_agent.observability.audit import IncidentKind


def tooled(body: str, tools: list[str], session_id: str = "sess-1") -> EngineResponse:
    base = ok_response(body, session_id)
    return EngineResponse(
        ok=base.ok, body=base.body, session_id=base.session_id,
        model_actual=base.model_actual, elapsed=base.elapsed, turns=base.turns,
        usage=base.usage, raw={"tools": tools},
    )


class TestVerdict:
    def test_true_if_only_rendered_with_codex_notation(self) -> None:
        assert rendered_without_posting(tooled("x", ["mermaid.mermaid_render"]))

    def test_claude_notation_also_read_by_trailing_name(self) -> None:
        assert rendered_without_posting(tooled("x", ["mcp__mermaid__mermaid_render"]))

    def test_false_if_posting_tool_was_also_called(self) -> None:
        resp = tooled("x", ["mermaid.mermaid_render", "mermaid.mermaid_render_and_post"])
        assert not rendered_without_posting(resp)
        assert rendered_and_posted(resp)

    def test_false_if_there_is_no_tool_record(self) -> None:
        assert not rendered_without_posting(ok_response("x"))
        assert not rendered_and_posted(ok_response("x"))

    def test_false_if_the_tool_record_is_not_a_list(self) -> None:
        resp = tooled("x", [])
        resp = EngineResponse(**{**resp.__dict__, "raw": {"tools": "mermaid_render"}})
        assert not rendered_without_posting(resp)

    def test_the_instruction_text_has_the_coordinates_and_the_posting_tool(self) -> None:
        text = unposted_render_prompt("C9", "1700.1")
        assert "mermaid_render_and_post" in text
        assert "channel=C9" in text and "thread_ts=1700.1" in text


def _incidents(parts: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        i for i in parts["audit"].incidents
        if i["kind"] == IncidentKind.RENDER_WITHOUT_POST.value
    ]


class TestPipeline:
    def test_render_only_makes_the_same_session_rerun_once_to_upload(self) -> None:
        pipeline, parts = build_pipeline(responses=[
            tooled("도식을 그렸습니다", ["mermaid.mermaid_render"]),
            tooled("올렸습니다", ["mermaid.mermaid_render_and_post"]),
        ])
        pipeline.handle(make_ctx(channel="C1", thread_ts="1700000001.000100"))
        calls = parts["runner"].calls
        assert len(calls) == 2
        assert calls[1].resume is True
        assert calls[1].session_id == "sess-1"
        assert "mermaid_render_and_post" in calls[1].prompt
        assert "channel=C1" in calls[1].prompt
        assert calls[1].tools == calls[0].tools
        posted = parts["publisher"].posted[-1]["text"]
        assert posted == "도식을 그렸습니다"
        assert _incidents(parts)[0]["recovered"] is True

    def test_if_it_still_cannot_be_posted_after_rerunning_the_fact_is_appended_to_the_body(self) -> None:
        pipeline, parts = build_pipeline(responses=[
            tooled("도식을 그렸습니다", ["mermaid.mermaid_render"]),
            tooled("다시 그렸습니다", ["mermaid.mermaid_render"]),
        ])
        pipeline.handle(make_ctx())
        assert len(parts["runner"].calls) == 2
        posted = parts["publisher"].posted[-1]["text"]
        assert posted.startswith("도식을 그렸습니다")
        assert posted.endswith(NOTICE_UNPOSTED_RENDER)
        assert _incidents(parts)[0]["recovered"] is False

    def test_adds_fact_even_if_rerun_fails(self) -> None:
        from pipeline_builders import fail_response

        pipeline, parts = build_pipeline(responses=[
            tooled("도식을 그렸습니다", ["mermaid.mermaid_render"]),
            fail_response(),
        ])
        pipeline.handle(make_ctx())
        assert parts["publisher"].posted[-1]["text"].endswith(NOTICE_UNPOSTED_RENDER)
        assert _incidents(parts)[0]["recovered"] is False

    def test_if_posted_does_not_run_again(self) -> None:
        pipeline, parts = build_pipeline(responses=[
            tooled("올렸습니다", ["mermaid.mermaid_render", "mermaid.mermaid_render_and_post"]),
        ])
        pipeline.handle(make_ctx())
        assert len(parts["runner"].calls) == 1
        assert not _incidents(parts)

    def test_does_not_touch_an_engine_without_a_tool_record(self) -> None:
        pipeline, parts = build_pipeline(responses=[ok_response("답")])
        pipeline.handle(make_ctx())
        assert len(parts["runner"].calls) == 1
        assert parts["publisher"].posted[-1]["text"] == "답"


def failing(body: str, tools: list[str], errors: list[str]) -> EngineResponse:
    resp = tooled(body, tools)
    return EngineResponse(**{**resp.__dict__, "raw": {"tools": tools, "tool_errors": errors}})


class TestFailedCall:
    """codex also puts MCP calls with status=failed into tools and again into tool_errors."""

    def test_post_rejected_is_not_seen_as_posted(self) -> None:
        resp = failing(
            "x", ["mermaid.mermaid_render", "mermaid.mermaid_render_and_post"],
            ["mermaid.mermaid_render_and_post : POST_CHANNEL 밖이다"],
        )
        assert not rendered_and_posted(resp)
        assert rendered_without_posting(resp)

    def test_one_failure_in_two_same_name_runs_counts_as_posted(self) -> None:
        resp = failing(
            "x", ["mermaid.mermaid_render_and_post", "mermaid.mermaid_render_and_post"],
            ["mermaid.mermaid_render_and_post : 실패"],
        )
        assert rendered_and_posted(resp)

    def test_a_failed_render_is_not_a_drawn_one(self) -> None:
        resp = failing("x", ["mermaid.mermaid_render"], ["mermaid.mermaid_render : 문법 오류"])
        assert not rendered_without_posting(resp)

    def test_first_turn_post_failure_reruns_and_reports_if_rerun_fails_too(self) -> None:
        pipeline, parts = build_pipeline(responses=[
            failing(
                "도식을 올렸습니다",
                ["mermaid.mermaid_render", "mermaid.mermaid_render_and_post"],
                ["mermaid.mermaid_render_and_post : 거부"],
            ),
            failing(
                "올렸습니다", ["mermaid.mermaid_render_and_post"],
                ["mermaid.mermaid_render_and_post : 거부"],
            ),
        ])
        pipeline.handle(make_ctx())
        assert len(parts["runner"].calls) == 2
        assert parts["publisher"].posted[-1]["text"].endswith(NOTICE_UNPOSTED_RENDER)
        assert _incidents(parts)[0]["recovered"] is False


class TestJudgedTogetherWithRerun:

    def test_does_not_rerun_if_addendum_rerun_posted(self) -> None:
        from pipeline_builders import FakeLateAddendum

        pipeline, parts = build_pipeline(
            responses=[
                tooled("도식을 그렸습니다", ["mermaid.mermaid_render"]),
                tooled("추가 말 반영해 올렸습니다", ["mermaid.mermaid_render_and_post"]),
                tooled("또 올렸습니다", ["mermaid.mermaid_render_and_post"]),
            ],
            late_addendum=FakeLateAddendum("이것도 그려줘", "1700000009.000000"),
        )
        pipeline.handle(make_ctx())
        assert len(parts["runner"].calls) == 2
        assert not _incidents(parts)

    def test_reclaims_if_addendum_rerun_only_rendered(self) -> None:
        from pipeline_builders import FakeLateAddendum

        pipeline, parts = build_pipeline(
            responses=[
                ok_response("답"),
                tooled("그렸습니다", ["mermaid.mermaid_render"]),
                tooled("올렸습니다", ["mermaid.mermaid_render_and_post"]),
            ],
            late_addendum=FakeLateAddendum("그려줘", "1700000009.000000"),
        )
        pipeline.handle(make_ctx())
        assert len(parts["runner"].calls) == 3
        assert _incidents(parts)[0]["recovered"] is True


class TestFallbackEngineTurn:
    def test_notifies_without_rerunning_when_session_cannot_be_continued(self) -> None:
        from dataclasses import replace
        from types import SimpleNamespace

        pipeline, parts = build_pipeline(responses=[
            replace(tooled("도식을 그렸습니다", ["mermaid.mermaid_render"]), engine="codex"),
            tooled("올렸습니다", ["mermaid.mermaid_render_and_post"]),
        ])
        pipeline._engine.secondary = SimpleNamespace(name="codex")  # type: ignore[attr-defined]
        pipeline.handle(make_ctx())
        assert len(parts["runner"].calls) == 1
        assert parts["publisher"].posted[-1]["text"].endswith(NOTICE_UNPOSTED_RENDER)
        incident = _incidents(parts)[0]
        assert incident["recovered"] is False and incident["rerun"] is False

    def test_primary_engine_turn_runs_again(self) -> None:
        from dataclasses import replace
        from types import SimpleNamespace

        pipeline, parts = build_pipeline(responses=[
            replace(tooled("도식을 그렸습니다", ["mermaid.mermaid_render"]), engine="claude"),
            tooled("올렸습니다", ["mermaid.mermaid_render_and_post"]),
        ])
        pipeline._engine.secondary = SimpleNamespace(name="codex")  # type: ignore[attr-defined]
        pipeline.handle(make_ctx())
        assert len(parts["runner"].calls) == 2


class TestQuestionDeletion:
    def test_if_the_question_was_erased_it_is_not_rerun_and_posted(self) -> None:
        from pipeline_builders import FakeQuestionLiveness

        pipeline, parts = build_pipeline(
            responses=[
                tooled("도식을 그렸습니다", ["mermaid.mermaid_render"]),
                tooled("올렸습니다", ["mermaid.mermaid_render_and_post"]),
            ],
            origin_alive=FakeQuestionLiveness(False),
        )
        pipeline.handle(make_ctx())
        assert len(parts["runner"].calls) == 1
        assert not parts["publisher"].posted
