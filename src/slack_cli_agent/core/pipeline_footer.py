"""What the engine transcript says about a finished turn: the model that ran, tools and subagents."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from ..engine.base import Engine, EngineResponse
from ..session.manager import SessionDecision
from .pipeline_ports import FallbackPair

if TYPE_CHECKING:
    from .pipeline_deps import TurnInspection
    from .turn_state import _Turn

# Same name as the pipeline module so log lines keep their %(name)s.
log = logging.getLogger("slack_cli_agent.core.pipeline")


class TurnInspector:
    def __init__(self, engine: Engine, inspect: TurnInspection) -> None:
        self._engine = engine
        self._turn_model = inspect.turn_model
        self._turn_subagents = inspect.turn_subagents
        self._turn_tool_usage = inspect.turn_tool_usage
        self._turn_failed_tools = inspect.turn_failed_tools

    def with_actual_model(self, turn: _Turn) -> EngineResponse:
        """The response with model_actual read from the transcript when the
        engine's own output did not name the model that ran."""
        response = turn.response
        if response.model_actual or self._turn_model is None:
            return response
        session = response.session_id or turn.decision.session_id or ""
        if not session:
            return response
        try:
            actual = self._turn_model(response.engine or self._engine.name, session, turn.workdir, turn.start)
        except Exception as exc:  # noqa: BLE001 - a missing model name must never drop the answer
            log.warning("실행 모델 조회 실패 : %s", exc)
            return response
        return replace(response, model_actual=actual) if actual else response

    def footer_subagents(
        self, response: EngineResponse, decision: SessionDecision, workdir: Path | None, start: float,
    ) -> Sequence[str] | None:
        """Subagent names the turn delegated to, for the stats footer. None when
        the engine's transcript can't tell; a failed read must not drop the answer."""
        if self._turn_subagents is None:
            return None
        session = response.session_id or decision.session_id or ""
        if not session:
            return None
        try:
            return self._turn_subagents(response.engine or self._engine.name, session, workdir, start)
        except Exception as exc:  # noqa: BLE001 - a footer must never drop the answer
            log.warning("서브에이전트 푸터 조회 실패 : %s", exc)
            return None

    def footer_tool_usage(
        self, response: EngineResponse, decision: SessionDecision, workdir: Path | None, start: float,
    ) -> tuple[Sequence[str], Sequence[str]] | None:
        """(called, blocked) tool names for the stats footer; None when unknown."""
        if self._turn_tool_usage is None:
            return None
        session = response.session_id or decision.session_id or ""
        if not session:
            return None
        try:
            return self._turn_tool_usage(response.engine or self._engine.name, session, workdir, start)
        except Exception as exc:  # noqa: BLE001 - a footer must never drop the answer
            log.warning("도구 사용 푸터 조회 실패 : %s", exc)
            return None

    def footer_failed_tools(
        self, response: EngineResponse, decision: SessionDecision, workdir: Path | None, start: float,
    ) -> Sequence[str] | None:
        """Names of tool calls whose result was an error; None when unknown."""
        if self._turn_failed_tools is None:
            return None
        session = response.session_id or decision.session_id or ""
        if not session:
            return None
        try:
            return self._turn_failed_tools(response.engine or self._engine.name, session, workdir, start)
        except Exception as exc:  # noqa: BLE001 - a footer must never drop the answer
            log.warning("실패 도구 푸터 조회 실패 : %s", exc)
            return None

    def footer_model(self, model: str, response: EngineResponse) -> str:
        """The model that actually ran, not the channel setting."""
        if response.model_actual:
            return response.model_actual
        engine = self._engine
        if isinstance(engine, FallbackPair) and response.engine == engine.secondary.name:
            asked = response.model_asked or "기본 모델"
            return f"{asked} ({response.engine} 대체 실행기)"
        return model

    def tool_post_may_exist(self, turn: _Turn, image_ts: str | None) -> bool:
        """False only when the Claude transcript shows the turn called no tool, so no tool posted a file.

        An engine that reports no tool names, an unreadable transcript, or a
        picture this turn posted itself keeps the lookup.
        """
        response = turn.response
        if image_ts or (response.engine or self._engine.name) != "claude":
            return True
        usage = self.footer_tool_usage(response, turn.decision, turn.workdir, turn.start)
        return usage is None or bool(usage[0] or usage[1])
