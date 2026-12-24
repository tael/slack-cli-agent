"""Values json.dumps cannot take must not kill a request.

One shared guard, so two copies cannot drift apart.
"""

from __future__ import annotations

import json
import traceback
from pathlib import Path

import pytest
from pipeline_builders import build_pipeline, make_ctx

from slack_cli_agent.core.context import RequestContext
from slack_cli_agent.core.jsonsafe import dump_json, json_safe


def _context(**extra: object) -> RequestContext:
    return RequestContext(channel="C1", user="U1", ts="1.1", thread_ts="1.1", text="본문", extra=extra)


class TestRequestContextSerialization:
    def test_serializes_even_when_frozenset_enters(self) -> None:
        reread_item = json.loads(_context(tag=frozenset({"가", "나"})).to_json())
        assert sorted(reread_item["extra"]["tag"]) == ["가", "나"]

    def test_reading_back_gives_the_same_context_including_extra(self) -> None:
        """Sets have no JSON form and come back as lists; the queue sees this shape on re-dequeue."""
        reread_item = RequestContext.from_json(_context(tag=frozenset({"가"})).to_json())
        assert reread_item == _context(tag=["가"])

    def test_normal_value_passes_as_is(self) -> None:
        reread_item = json.loads(_context(number_of=3, remark="값").to_json())
        assert reread_item["extra"] == {"number_of": 3, "remark": "값"}

    def test_the_default_look_of_the_context_does_not_change(self) -> None:
        reread_item = json.loads(
            RequestContext(channel="C1", user="U1", ts="1.1", thread_ts="1.1", text="본문").to_json()
        )
        assert reread_item["files"] == []
        assert reread_item["extra"] == {}


class TestSharedGuard:
    def test_a_set_is_converted_to_a_sorted_list(self) -> None:
        assert json_safe({"a", "b"}) == ["a", "b"]

    def test_an_unknown_object_is_turned_into_a_string(self) -> None:
        class something: ...
        assert isinstance(json_safe(something()), str)

    def test_replaces_circular_reference_with_marker(self) -> None:
        inner: dict[str, object] = {}
        inner["자기"] = inner
        assert json_safe(inner) == {"자기": "<순환 참조>"}

    def test_a_non_string_key_is_also_accepted(self) -> None:
        assert json_safe({1: "값"}) == {"1": "값"}

    def test_dump_json_uses_no_guard_on_ordinary_values(self) -> None:
        assert dump_json({"가": 1}) == '{"가": 1}'

    def test_dump_json_emits_values_it_cannot_accept_too(self) -> None:
        assert json.loads(dump_json({"가": frozenset({"나"})})) == {"가": ["나"]}


class TestTopLevelExceptionRecord:
    """Logging only the reason string hides where a failure came from; keep the traceback."""

    def test_request_handling_dying_leaves_traceback(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        pipeline, _ = build_pipeline(responses=[], tmp_path=tmp_path)
        pipeline._basis.resolve = _make_raise()  # type: ignore[method-assign]
        with caplog.at_level("ERROR"):
            result = pipeline.handle(make_ctx())
        assert not result.ok
        record = [r for r in caplog.records if r.exc_info]
        assert record, "트레이스백이 붙은 기록이 없다"
        # Assert on where the exception was raised, not on the reason string.
        stamped_item = record[0]
        assert stamped_item.exc_info is not None
        engraved_item = stamped_item.exc_info[1]
        assert isinstance(engraved_item, RuntimeError)
        assert "throws" in "".join(traceback.format_exception(*stamped_item.exc_info))


def _make_raise():
    def throws(_ctx: object) -> None:
        raise RuntimeError("터졌다")

    return throws
