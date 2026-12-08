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


class 엔진호출:
    model = "모델"
    effort = "medium"

    def run(self, prompt: str, session_id: str, resume: bool, progress_log=None,
            request_id: str = "", requester: Any = None) -> EngineResponse:
        raise NotImplementedError


class 엔진호출아님:
    def call(self, prompt: str) -> None:
        return None


class 메시지조회:
    def find(self, channel: str, ts: str) -> Mapping[str, Any] | None:
        return None


class 표식:
    def mark_processing(self, channel: str, ts: str) -> None:
        return None

    def clear_processing(self, channel: str, ts: str) -> None:
        return None


class 표식절반:
    """Lacks `clear_processing`: can set the in-progress marker but never clear it."""

    def mark_processing(self, channel: str, ts: str) -> None:
        return None


class Test계약을_시험으로_확인할_수_있다:
    def test_엔진호출_계약을_만족한다(self) -> None:
        assert isinstance(엔진호출(), EngineCaller)

    def test_run_이_없으면_만족하지_않는다(self) -> None:
        assert not isinstance(엔진호출아님(), EngineCaller)

    def test_메시지조회_계약을_만족한다(self) -> None:
        assert isinstance(메시지조회(), MessageLookupPort)

    def test_표식_계약을_만족한다(self) -> None:
        assert isinstance(표식(), ReactionPort)

    def test_메서드가_하나_빠지면_만족하지_않는다(self) -> None:
        assert not isinstance(표식절반(), ReactionPort)

    def test_나머지_계약도_확인할_수_있다(self) -> None:
        for protocol in (TranscriptPort, AnswerRecordFinderPort, PermalinkPort, PublisherPort):
            assert not isinstance(object(), protocol)
