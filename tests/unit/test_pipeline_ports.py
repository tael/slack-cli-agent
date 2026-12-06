"""The real collaborators carry the optional capabilities the pipeline asks for.

The pipeline skips a step when a collaborator lacks the method, so a rename
on the real class would turn the step off without any error.
"""

from __future__ import annotations

from pathlib import Path

from test_application import FakeSlackClient, write_profile

from slack_cli_agent.core.application import Application
from slack_cli_agent.core.pipeline_ports import (
    AdvisorEngine,
    AgentTableEngine,
    ChannelListing,
    ElapsedFooterPublisher,
    FallbackPair,
    FingerprintComposer,
    MessageDeleter,
    OpeningInstructionsEngine,
    RequestHeaderComposer,
    StatsFooterPublisher,
)


def _app(tmp_path: Path, **overrides: object) -> Application:
    return Application(write_profile(tmp_path, **overrides), FakeSlackClient())


def test_게시기는_꼬리말과_삭제를_갖는다(tmp_path: Path) -> None:
    publisher = _app(tmp_path).publisher()
    assert isinstance(publisher, ElapsedFooterPublisher)
    assert isinstance(publisher, StatsFooterPublisher)
    assert isinstance(publisher, MessageDeleter)


def test_조립기는_요청_머리와_지문을_만든다(tmp_path: Path) -> None:
    composer = _app(tmp_path)._composer()
    assert isinstance(composer, RequestHeaderComposer)
    assert isinstance(composer, FingerprintComposer)


def test_채널_목록을_통째로_읽는다(tmp_path: Path) -> None:
    assert isinstance(_app(tmp_path).channels, ChannelListing)


def test_엔진은_선택_기능을_갖는다(tmp_path: Path) -> None:
    engine = _app(tmp_path).engine
    assert isinstance(engine, OpeningInstructionsEngine)
    assert isinstance(engine, AdvisorEngine)
    assert isinstance(engine, AgentTableEngine)
    assert not isinstance(engine, FallbackPair)


def test_대체_엔진이_있으면_짝으로_읽힌다(tmp_path: Path) -> None:
    binary = tmp_path / "bin" / "fake-codex"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    engine = _app(
        tmp_path, fallback_engine={"type": "codex", "binary": str(binary), "model": "model-b"},
    ).engine
    assert isinstance(engine, FallbackPair)
    assert isinstance(engine, OpeningInstructionsEngine)
