"""Typed access to the parts of an Application that tests reach into."""

from __future__ import annotations

from slack_cli_agent.core.application import Application
from slack_cli_agent.engine.base import CallOrigin, EngineRequest, EngineResponse
from slack_cli_agent.engine.invokers import EngineInvoker
from slack_cli_agent.prompt.composer import SystemPromptComposer
from slack_cli_agent.review.base import ReviewTask
from slack_cli_agent.review.engine_adapter import ReviewEngineCaller
from slack_cli_agent.slack.transcript import TranscriptBuilder


class RecordingInvoker(EngineInvoker):
    """Keeps every request it is given and answers with an empty success."""

    def __init__(self) -> None:
        self.received: list[EngineRequest] = []

    def invoke(self, request: EngineRequest, origin: CallOrigin = CallOrigin.INTERACTIVE) -> EngineResponse:
        self.received.append(request)
        return EngineResponse(
            ok=True, body="", session_id="s", model_actual=None, elapsed=0.0, turns=None, usage=None,
        )


def review_engine(task: ReviewTask) -> ReviewEngineCaller:
    assert isinstance(task._engine, ReviewEngineCaller)
    return task._engine


def system_composer(app: Application) -> SystemPromptComposer:
    composer = app._composer()
    assert isinstance(composer, SystemPromptComposer)
    return composer


def transcript_builder(app: Application) -> TranscriptBuilder:
    builder = app.pipeline()._prompt._transcript
    assert isinstance(builder, TranscriptBuilder)
    return builder
