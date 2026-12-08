from __future__ import annotations

import pytest

from slack_cli_agent.core.context import RequestContext
from slack_cli_agent.core.result import Outcome


def ctx(**over) -> RequestContext:
    base = {"channel": "C1", "user": "U1", "ts": "1.000001",
            "thread_ts": "1.000001", "text": "본문"}
    return RequestContext(**{**base, **over})


class TestOutcome:
    def test_absence_is_replaced_with_default(self) -> None:
        assert Outcome[list[str]].absent().value_or([]) == []

    def test_undeterminable_is_not_replaced_by_default_value(self) -> None:
        with pytest.raises(ValueError, match="판정 불가"):
            Outcome[list[str]].unknown("조회 3회 실패").value_or([])

    def test_undeterminable_preserves_reason(self) -> None:
        outcome: Outcome[list[str]] = Outcome.unknown("조회 3회 실패")
        assert outcome.is_unknown
        assert outcome.reason == "조회 3회 실패"

    def test_returns_the_value_as_is_when_found(self) -> None:
        assert Outcome.found(["a"]).value() == ["a"]

    def test_taking_value_from_absence_raises_exception(self) -> None:
        with pytest.raises(ValueError):
            Outcome.absent().value()


class TestRequestContext:
    def test_json_round_trip_is_lossless(self) -> None:
        original = ctx(files=({"id": "F1"},), unaddressed=True, queued_at=12.5)
        assert RequestContext.from_json(original.to_json()) == original

    def test_unfurl_attachment_survives_json_round_trip_as_tuple(self) -> None:
        original = ctx(unfurl_attachments=({"from_url": "https://x", "text": "본문"},))
        restored = RequestContext.from_json(original.to_json())
        assert restored == original
        assert isinstance(restored.unfurl_attachments, tuple)

    def test_the_duplicate_verdict_key_is_channel_and_message_ts(self) -> None:
        assert ctx(channel="C1", ts="1.1").key == ("C1", "1.1")

    def test_catchup_display_mark_does_not_change_source(self) -> None:
        original = ctx()
        marked = original.marked_late()
        assert marked.late is True
        assert original.late is False

    def test_waiting_line_re_entry_leaves_the_registration_clock_time(self) -> None:
        marked = ctx().marked_requeued(queued_at=100.0)
        assert marked.requeued is True
        assert marked.queued_at == 100.0
