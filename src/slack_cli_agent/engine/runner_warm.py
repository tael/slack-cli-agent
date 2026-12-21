"""The EngineRunner side of the early engine start: starting the process and dropping what it left."""

from __future__ import annotations

import contextlib
import dataclasses
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from .stream_json import StreamJsonRun
from .turn_id import with_default_turn_id
from .warm import MISS_NO_WARM_FORM, MISS_START_FAILED, WARM_TURNS, WarmCapable, WarmTurn, warm_block_reason

if TYPE_CHECKING:
    from ..config.settings import RuntimeSettings
    from .base import Engine, EngineRequest
    from .capability import EngineCapabilities
    from .environment import EngineEnvironmentPolicy

log = logging.getLogger(__name__)


class WarmUpMixin:
    """Needs the runner's `_settings`, `_resolve` and `_turn_source`."""

    _settings: RuntimeSettings

    if TYPE_CHECKING:
        def _resolve(
            self, engine: Engine, request: EngineRequest,
        ) -> tuple[EngineRequest, EngineEnvironmentPolicy, EngineCapabilities]: ...

        def _turn_source(self, request: EngineRequest, timeout: float) -> tuple[dict[str, str], Path | None]: ...

        def _engine_env(
            self, policy: EngineEnvironmentPolicy, source: Mapping[str, str], engine: Engine, request: EngineRequest,
        ) -> dict[str, str]: ...

    def warm_up(self, engine: Engine, request: EngineRequest, timeout_sec: float | None = None) -> None:
        """Starts the engine ahead of its prompt when the call allows it; records and raises nothing.

        `run` decides whether the early process is the one it would have started."""
        if not request.request_id:
            return
        if not isinstance(engine, WarmCapable) or not engine.can_warm(request):
            WARM_TURNS.note_miss(request.request_id, warm_block_reason(engine, request))
            return
        knowledge_file: Path | None = None
        try:
            request, policy, _ = self._resolve(engine, request)
            timeout = timeout_sec or request.timeout_sec or self._settings.request_timeout_sec
            request = with_default_turn_id(dataclasses.replace(request, timeout_sec=timeout))
            source, knowledge_file = self._turn_source(request, timeout)
            engine.prepare(request)
            argv = engine.warm_form(engine.build_command(request), request)
            if argv is None:
                self._drop_knowledge_file(knowledge_file)
                WARM_TURNS.note_miss(request.request_id, MISS_NO_WARM_FORM)
                return
            env = self._engine_env(policy, source, engine, request)
            process = StreamJsonRun(
                argv, str(request.workdir), timeout, env, engine.result_is_final, stdin_input=True,
            )
        except Exception:
            self._drop_knowledge_file(knowledge_file)
            WARM_TURNS.note_miss(request.request_id, MISS_START_FAILED)
            log.warning("엔진 미리 띄우기에 실패해 기존 방식으로 실행한다", exc_info=True)
            return
        WARM_TURNS.put(
            request.request_id,
            WarmTurn(
                process, argv, env, request.review_knowledge, knowledge_file, str(request.workdir), timeout,
                silence_kill_sec=self._settings.silent_engine_kill_sec,
            ),
        )

    def cancel_warm(self, request_id: str) -> None:
        if request_id:
            WARM_TURNS.cancel(request_id)

    @staticmethod
    def _drop_knowledge_file(path: Path | None) -> None:
        if path is not None:
            with contextlib.suppress(OSError):
                path.unlink()
