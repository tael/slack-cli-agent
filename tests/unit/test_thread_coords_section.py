from __future__ import annotations

from pipeline_builders import build_pipeline, make_ctx, ok_response

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.prompt.sections import CompositionContext, ThreadCoordsSection

_P = Principal(user_id="U1", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False)


class TestCoordinateSection:
    def test_with_coordinates_channel_and_thread_ts_are_included(self) -> None:
        section = ThreadCoordsSection()
        ctx = CompositionContext(principal=_P, channel="C9", thread_ts="1700000009.000900")
        assert section.applies_to(ctx)
        out = section.render(ctx)
        assert "channel=C9" in out
        assert "thread_ts=1700000009.000900" in out

    def test_the_coordinates_line_is_told_not_to_be_copied_into_the_answer(self) -> None:
        section = ThreadCoordsSection()
        ctx = CompositionContext(principal=_P, channel="C9", thread_ts="1.1")
        assert "옮겨 적지 않는다" in section.render(ctx)

    def test_no_channel_means_section_is_dropped(self) -> None:
        section = ThreadCoordsSection()
        assert not section.applies_to(CompositionContext(principal=_P))


class TestCoordinateWiring:
    def test_pipeline_passes_conversation_coordinates_to_prompt_assembly(self) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response()])
        pipeline.handle(make_ctx(channel="C9", thread_ts="1700000009.000900"))
        composed = deps["composer"].contexts[0]
        assert composed.channel == "C9"
        assert composed.thread_ts == "1700000009.000900"
