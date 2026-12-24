"""Internal control tags are stripped before sending, and leaks are audited, at three layers.

- core/markers.strip_control_tags: strips all known and undeclared tags
- core/pipeline: records control_tag_leak when a known tag survives in the main reply
- slack/publisher.post: other paths such as watch reports are filtered at the last gate
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pipeline_builders import build_pipeline, make_ctx, ok_response
from test_slack import (  # noqa: F401 - pytest fixtures
    FakeWebClient,
    block_builder,
    make_publisher,
    markdown,
    settings,
    splitter,
    verifier,
)

from slack_cli_agent.core.markers import strip_control_tags


@pytest.fixture
def make_pub(request: pytest.FixtureRequest):
    """Builds a publisher from test_slack's fixtures, looked up by name so the
    test parameters don't shadow the imported fixture functions (ruff F811)."""

    def _make(client: FakeWebClient, audit: list):
        runtime, converter, content_splitter, split_verifier, blocks = (
            request.getfixturevalue(n) for n in ("settings", "markdown", "splitter", "verifier", "block_builder")
        )
        return make_publisher(client, runtime, converter, content_splitter, split_verifier, blocks, audit=audit)

    return _make


class TestRemoveAllMarkers:
    @pytest.mark.parametrize(
        "tag",
        [
            "[[ASK]]",
            "[[NOWATCH]]",
            "[[침묵]]",
            "[[WATCH_DONE]]",
            "[[WATCH_STILL]]",
            "[[WATCH_SUPERSEDED]]",
            "[[WATCH: 배포 끝나면 확인]]",
            "[[WATCH@2026-11-10: 정산 결과 확인]]",
            "[[RECIPIENT:OWNER]]",
            "[[RECIPIENT:ASKER]]",
            "[[RECIPIENT:BOT:U0ABC123]]",
        ],
    )
    def test_known_marker_standalone_lines_are_all_stripped_and_recorded(self, tag: str) -> None:
        text, dropped = strip_control_tags(f"앞 문장입니다.\n{tag}\n뒤 문장입니다.")
        assert text == "앞 문장입니다.\n뒤 문장입니다."
        assert dropped == [tag]

    def test_an_undeclared_marker_is_recorded_with_the_unknown_prefix(self) -> None:
        text, dropped = strip_control_tags("본문\n[[깜짝표식]]")
        assert text == "본문"
        assert dropped == ["unknown:[[깜짝표식]]"]

    def test_strips_trailing_watch_spanning_multiple_lines(self) -> None:
        text, dropped = strip_control_tags("본문입니다.\n\n[[WATCH: 첫 줄\n둘째 줄]]")
        assert text == "본문입니다."
        assert dropped == ["[[WATCH: 첫 줄\n둘째 줄]]"]

    def test_a_marker_and_code_block_inside_a_sentence_are_not_touched(self) -> None:
        body = "규약은 [[NOWATCH]] 를 붙이는 것이다.\n```\n[[ASK]]\n[[깜짝]]\n```"
        text, dropped = strip_control_tags(body)
        assert text == body
        assert dropped == []

    def test_unchanged_when_there_is_no_marker(self) -> None:
        assert strip_control_tags("평범한 답") == ("평범한 답", [])
        assert strip_control_tags("") == ("", [])


class TestMainAnswerLeakAudit:
    def test_known_marker_left_mid_body_is_stripped_and_recorded_as_control_tag_leak(
        self, tmp_path: Path
    ) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="첫 문단입니다.\n[[WATCH_SUPERSEDED]]\n둘째 문단입니다.")],
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())
        posted = deps["publisher"].posted[0]["text"]
        assert "[[" not in posted
        leaks = [i for i in deps["audit"].incidents if i["kind"] == "control_tag_leak"]
        assert leaks and leaks[0]["tags"] == ["[[WATCH_SUPERSEDED]]"]


class TestPostFinalGate:
    def test_a_body_from_another_path_also_has_its_marker_stripped_and_is_left_in_the_audit(
        self, make_pub
    ) -> None:
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        audit: list = []
        pub = make_pub(client, audit)
        pub.post("C1", "100.0", "감시 대상이 끝났습니다.\n[[NOWATCH]]", rich=False)
        _, kwargs = client.calls[0]
        assert kwargs["text"] == "감시 대상이 끝났습니다."
        leaks = [a for a in audit if a["kind"] == "control_tag_leak"]
        assert leaks and leaks[0]["tags"] == ["[[NOWATCH]]"]

    def test_body_with_only_a_marker_is_recorded_not_posted(
        self, make_pub
    ) -> None:
        client = FakeWebClient()
        audit: list = []
        pub = make_pub(client, audit)
        assert pub.post("C1", "100.0", "[[WATCH_DONE]]\n[[NOWATCH]]", rich=True) is None
        assert client.calls == []
        assert any(a["kind"] == "empty_after_tags" for a in audit)


class TestTrailingWatchAccidentalDeletionPrevention:
    def test_a_watch_mention_inside_a_sentence_does_not_erase_the_body_after_it(self) -> None:
        body = "감시 결과다.\n태그 예시는 [[WATCH: 배치 끝]] 처럼 쓴다.\n중요한 결론 줄.\n[[NOWATCH]]"
        text, dropped = strip_control_tags(body)
        assert text == "감시 결과다.\n태그 예시는 [[WATCH: 배치 끝]] 처럼 쓴다.\n중요한 결론 줄."
        assert dropped == ["[[NOWATCH]]"]

    def test_watch_inside_an_unclosed_code_block_is_body(self) -> None:
        body = "본문\n```\n[[WATCH: 예시]]"
        assert strip_control_tags(body) == (body, [])

    def test_only_nowatch_after_watch_example_in_code_block_is_stripped(self) -> None:
        body = "설명\n```\n[[WATCH: 예시\n둘째 줄]]\n```\n[[NOWATCH]]"
        text, dropped = strip_control_tags(body)
        assert text == "설명\n```\n[[WATCH: 예시\n둘째 줄]]\n```"
        assert dropped == ["[[NOWATCH]]"]

    def test_nowatch_after_multiline_watch_strips_both(self) -> None:
        text, dropped = strip_control_tags("본문입니다.\n[[WATCH: 첫 줄\n둘째 줄]]\n[[NOWATCH]]")
        assert text == "본문입니다."
        assert sorted(dropped) == sorted(["[[NOWATCH]]", "[[WATCH: 첫 줄\n둘째 줄]]"])

    def test_trailing_watch_on_same_line_as_conclusion_is_stripped_too(self) -> None:
        text, dropped = strip_control_tags("결론이다. [[WATCH: 배치 끝]]")
        assert text == "결론이다."
        assert dropped == ["[[WATCH: 배치 끝]]"]

    def test_same_line_mention_inside_sentence_before_trailing_watch_is_kept(self) -> None:
        body = "예시는 [[WATCH: 가]] 처럼 쓴다.\n결론이다. [[WATCH@2026-11-10: 나\n둘째 줄]]"
        text, dropped = strip_control_tags(body)
        assert text == "예시는 [[WATCH: 가]] 처럼 쓴다.\n결론이다."
        assert dropped == ["[[WATCH@2026-11-10: 나\n둘째 줄]]"]

    def test_same_line_trailing_watch_and_nowatch_lines_together_are_stripped(self) -> None:
        text, dropped = strip_control_tags("결론이다. [[WATCH: 배치 끝]]\n[[NOWATCH]]")
        assert text == "결론이다."
        assert sorted(dropped) == sorted(["[[NOWATCH]]", "[[WATCH: 배치 끝]]"])


class TestPostGateAuditKinds:
    def test_an_undeclared_marker_is_recorded_as_unknown_tag(
        self, make_pub
    ) -> None:
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        audit: list = []
        pub = make_pub(client, audit)
        pub.post("C1", "100.0", "보고입니다.\n[[깜짝표식]]\n[[NOWATCH]]", rich=False)
        kinds = {a["kind"]: a["tags"] for a in audit}
        assert kinds["control_tag_leak"] == ["[[NOWATCH]]"]
        assert kinds["unknown_tag"] == ["unknown:[[깜짝표식]]"]

    def test_a_marker_quoted_by_the_report_in_quotation_marks_or_a_code_block_is_kept(
        self, make_pub
    ) -> None:
        client = FakeWebClient()
        client.queue_post({"ts": "111.000000"})
        audit: list = []
        pub = make_pub(client, audit)
        body = "누출 증거:\n> [[NOWATCH]]\n```\n[[ASK]]\n```\n`[[침묵]]` 도 보였다."
        pub.post("C1", "100.0", body, rich=False)
        _, kwargs = client.calls[0]
        assert "> [[NOWATCH]]" in kwargs["text"] or "&gt; [[NOWATCH]]" in kwargs["text"]
        assert "[[ASK]]" in kwargs["text"]
        assert audit == []
