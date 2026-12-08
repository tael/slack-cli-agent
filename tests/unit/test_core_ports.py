"""Shared contract for request handling, core/ports.py.

The worker (queue-consuming loop) and the pipeline (handles one request to the
end) meet only through this contract. If the worker knew the pipeline
implementation, testing queue consumption would need engine and Slack doubles too.
"""

from __future__ import annotations

import dataclasses

import pytest

from slack_cli_agent.core.context import RequestContext
from slack_cli_agent.core.ports import HandleOutcome, RequestHandler


class 처리기:
    def handle(self, ctx: RequestContext) -> HandleOutcome:
        return HandleOutcome(ok=True)


class 처리기아님:
    def run(self, ctx: RequestContext) -> None:
        return None


class Test요청처리계약:
    def test_handle_을_가지면_계약을_만족한다(self) -> None:
        assert isinstance(처리기(), RequestHandler)

    def test_handle_이_없으면_계약을_만족하지_않는다(self) -> None:
        assert not isinstance(처리기아님(), RequestHandler)


class Test처리결과:
    def test_성공은_사유가_비어_있다(self) -> None:
        assert HandleOutcome(ok=True).failure == ""

    def test_실패는_사유를_담는다(self) -> None:
        outcome = HandleOutcome(ok=False, failure="엔진 시간 초과")
        assert not outcome.ok
        assert outcome.failure == "엔진 시간 초과"

    def test_올린_글의_시각을_담는다(self) -> None:
        """Used by the worker to register a watch job. Empty string if it could not be posted."""
        assert HandleOutcome(ok=True).posted_ts == ""
        assert HandleOutcome(ok=True, posted_ts="17.5").posted_ts == "17.5"

    def test_결과는_바뀌지_않는다(self) -> None:
        outcome = HandleOutcome(ok=True)
        with pytest.raises(dataclasses.FrozenInstanceError):
            outcome.ok = False  # type: ignore[misc]

    def test_침묵은_성공이되_올린_글이_없다(self) -> None:
        """Deciding not to answer is not a processing failure; the job leaves the queue as done."""
        outcome = HandleOutcome(ok=True, silent=True)
        assert outcome.ok and outcome.silent and outcome.posted_ts == ""
