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


class handler:
    def handle(self, ctx: RequestContext) -> HandleOutcome:
        return HandleOutcome(ok=True)


class not_handler:
    def run(self, ctx: RequestContext) -> None:
        return None


class TestRequestHandlingContract:
    def test_having_handle_satisfies_the_contract(self) -> None:
        assert isinstance(handler(), RequestHandler)

    def test_lacking_handle_does_not_satisfy_the_contract(self) -> None:
        assert not isinstance(not_handler(), RequestHandler)


class TestHandlingResult:
    def test_success_has_empty_reason(self) -> None:
        assert HandleOutcome(ok=True).failure == ""

    def test_failure_carries_reason(self) -> None:
        outcome = HandleOutcome(ok=False, failure="엔진 시간 초과")
        assert not outcome.ok
        assert outcome.failure == "엔진 시간 초과"

    def test_carries_clock_time_of_posted_message(self) -> None:
        """Used by the worker to register a watch job. Empty string if it could not be posted."""
        assert HandleOutcome(ok=True).posted_ts == ""
        assert HandleOutcome(ok=True, posted_ts="17.5").posted_ts == "17.5"

    def test_result_does_not_change(self) -> None:
        outcome = HandleOutcome(ok=True)
        with pytest.raises(dataclasses.FrozenInstanceError):
            outcome.ok = False  # type: ignore[misc]

    def test_silence_is_success_but_has_no_posted_text(self) -> None:
        """Deciding not to answer is not a processing failure; the job leaves the queue as done."""
        outcome = HandleOutcome(ok=True, silent=True)
        assert outcome.ok and outcome.silent and outcome.posted_ts == ""
