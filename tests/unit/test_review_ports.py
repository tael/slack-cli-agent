"""Contracts that the post-answer review depends on from outside.

Protocols must be runtime_checkable so tests can verify an implementation satisfies the contract.
Otherwise isinstance raises TypeError, and an object that breaks the contract is not noticed
until run time.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from slack_cli_agent.engine.base import EngineResponse
from slack_cli_agent.review.base import (
    AnswerRecordFinderPort,
    EngineCaller,
    MessageLookupPort,
    PermalinkPort,
    PublisherPort,
    ReactionPort,
    TranscriptPort,
)


class engine_call:
    model = "모델"
    effort = "medium"

    def run(self, prompt: str, session_id: str, resume: bool, progress_log=None,
            request_id: str = "", requester: Any = None) -> EngineResponse:
        raise NotImplementedError


class not_engine_call:
    def call(self, prompt: str) -> None:
        return None


class message_lookup:
    def find(self, channel: str, ts: str) -> Mapping[str, Any] | None:
        return None


class marker:
    def mark_processing(self, channel: str, ts: str) -> None:
        return None

    def clear_processing(self, channel: str, ts: str) -> None:
        return None


class marker_half:
    """Lacks `clear_processing`: can set the in-progress marker but never clear it."""

    def mark_processing(self, channel: str, ts: str) -> None:
        return None


class TestContractCanBeVerifiedByTests:
    def test_satisfies_engine_call_contract(self) -> None:
        assert isinstance(engine_call(), EngineCaller)

    def test_missing_run_does_not_satisfy(self) -> None:
        assert not isinstance(not_engine_call(), EngineCaller)

    def test_it_satisfies_the_message_lookup_contract(self) -> None:
        assert isinstance(message_lookup(), MessageLookupPort)

    def test_satisfies_the_marker_contract(self) -> None:
        assert isinstance(marker(), ReactionPort)

    def test_missing_one_method_does_not_satisfy_it(self) -> None:
        assert not isinstance(marker_half(), ReactionPort)

    def test_the_remaining_contracts_can_also_be_checked(self) -> None:
        for protocol in (TranscriptPort, AnswerRecordFinderPort, PermalinkPort, PublisherPort):
            assert not isinstance(object(), protocol)
