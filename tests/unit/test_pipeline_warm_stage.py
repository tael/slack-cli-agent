"""The pipeline side of the early engine start: when it starts, and that its failures never reach the turn."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from slack_cli_agent.core.pipeline_warm import WarmStage
from slack_cli_agent.engine.warm import WARM_TURNS
from slack_cli_agent.observability.stage_marks import StageMarks


@dataclass
class _Req:
    request_id: str = "r1"
    prompt: str = ""
    engine_env: dict[str, str] = field(default_factory=dict)


class _Invoker:
    def __init__(self, fail: bool = False) -> None:
        self.warmed: list[Any] = []
        self.cancelled: list[str] = []
        self._fail = fail

    def warm_up(self, request: Any) -> None:
        if self._fail:
            raise RuntimeError("spawn failed")
        self.warmed.append(request)

    def cancel_warm(self, request_id: str) -> None:
        self.cancelled.append(request_id)


class _Engine:
    def __init__(self, warm: bool) -> None:
        self._warm = warm

    def can_warm(self, request: Any) -> bool:
        return self._warm

    def warm_form(self, cmd: list[str], request: Any) -> list[str] | None:
        return None

    def start_warm(self, request: Any, argv: list[str], timeout: float, env: Any) -> Any:
        raise AssertionError("the stage never starts the process itself")


class _Stage(WarmStage):
    def __init__(self, engine: Any, invoker: Any) -> None:
        self._engine = engine
        self._invoker = invoker

    def _compose_request(self, turn: Any, prompt: str | None = None) -> Any:
        return _Req(prompt="" if prompt is None else prompt)


@pytest.fixture(autouse=True)
def _clean_notes() -> None:
    WARM_TURNS.cancel("r1")


def _turn() -> Any:
    return SimpleNamespace(request=_Req(prompt="x"), stages=StageMarks(lambda: 1.0))


def test_a_warmable_engine_is_started_with_the_prompt_left_empty() -> None:
    invoker = _Invoker()
    stage = _Stage(_Engine(True), invoker)
    turn = _turn()

    stage.start(turn)

    assert [r.prompt for r in invoker.warmed] == [""]
    assert "warm_compose" in turn.stages.as_audit_dict()


def test_an_engine_that_cannot_warm_is_left_alone() -> None:
    invoker = _Invoker()
    turn = _turn()

    _Stage(_Engine(False), invoker).start(turn)

    assert invoker.warmed == []
    assert turn.request.prompt == "x"


def test_a_failed_start_does_not_raise() -> None:
    _Stage(_Engine(True), _Invoker(fail=True)).start(_turn())


def test_cancel_reaches_the_invoker_and_tolerates_an_invoker_without_it() -> None:
    invoker = _Invoker()
    _Stage(_Engine(True), invoker).cancel("r1")
    assert invoker.cancelled == ["r1"]

    _Stage(_Engine(True), object()).cancel("r1")


def test_an_engine_that_cannot_warm_leaves_its_reason_for_the_runner() -> None:
    class _Interactive(_Engine):
        def warm_block_reason(self, request: Any) -> str:
            return "interactive"

    _Stage(_Interactive(False), _Invoker()).start(_turn())

    assert WARM_TURNS.miss_reason("r1") == "interactive"


def test_an_engine_that_cannot_name_the_reason_is_unsupported() -> None:
    _Stage(_Engine(False), _Invoker()).start(_turn())

    assert WARM_TURNS.miss_reason("r1") == "unsupported_engine"


def test_a_failed_start_leaves_start_failed_for_the_runner() -> None:
    _Stage(_Engine(True), _Invoker(fail=True)).start(_turn())

    assert WARM_TURNS.miss_reason("r1") == "start_failed"
