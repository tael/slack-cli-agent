"""Finish review stage of RequestPipeline: the codex stand-in for Claude's Stop hook."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..engine.base import EngineResponse, Usage
from ..engine.turn_cancel import turn_stopped
from ..guard import lite
from ..guard.codex_finish_review import FinishReviewOutcome, review_codex_turn
from ..guard.plan_start import plan_path
from ..prompt.sections import is_silent

if TYPE_CHECKING:
    from ..engine.runner import EngineInvoker
    from .pipeline import _Turn
    from .pipeline_ports import AuditPort

log = logging.getLogger(__name__)

CODEX_ENGINE = "codex"
FINISH_REVIEW_INCIDENT = "finish_review_codex"


@dataclass(frozen=True)
class CodexReviewSource:
    """Where the review reads a turn's rollout, and the turn's time limit."""

    items: Callable[[str, str, Path | None, float], Sequence[Mapping[str, Any]] | None]
    timeout_sec: float


def _summed_usage(first: Usage | None, second: Usage | None) -> Usage | None:
    if first is None or second is None:
        return second or first
    return Usage(
        input_tokens=first.input_tokens + second.input_tokens,
        output_tokens=first.output_tokens + second.output_tokens,
        cache_creation_tokens=first.cache_creation_tokens + second.cache_creation_tokens,
        cache_read_tokens=first.cache_read_tokens + second.cache_read_tokens,
        unavailable=first.unavailable | second.unavailable,
    )


class FinishReviewStageMixin:
    _audit: AuditPort
    _codex_review: CodexReviewSource | None
    _transcript_file: Callable[[str, str, Path | None], Path | None] | None
    _invoker: EngineInvoker
    _monotonic: Callable[[], float]
    _lite_open: bool

    def _finish_reviewed(self, turn: _Turn, response: EngineResponse) -> EngineResponse:
        """The response after one finish review. Never raises: the answer as it was ships on any failure."""
        source = self._codex_review
        session = response.session_id or ""
        if (
            source is None or not session or not response.ok or response.engine != CODEX_ENGINE
            or is_silent(response.body) or turn_stopped()
        ):
            return response
        if self._lite_unpromoted(turn, response):
            return response
        reruns: list[EngineResponse] = []

        def rework(prompt: str) -> str | None:
            rerun = self._invoker.invoke(replace(
                turn.request, prompt=prompt, resume=True, session_id=session, interactive_session=False,
            ))
            reruns.append(rerun)
            body = (rerun.body or "").strip()
            return rerun.body if rerun.ok and body and not is_silent(body) else None

        try:
            outcome = review_codex_turn(
                load_items=lambda: source.items(CODEX_ENGINE, session, turn.workdir, turn.start),
                answer=response.body,
                user_prompt=turn.ctx.text,
                env={**os.environ, **turn.request.engine_env},
                rework=rework,
                knowledge=turn.request.review_knowledge,
                seconds_left=source.timeout_sec - (self._monotonic() - turn.mono_start),
            )
        except Exception:
            log.warning("마무리 점검 실패", exc_info=True)
            return response
        self._book_finish_review(turn, outcome)
        if not outcome.reworked or not reruns:
            return response
        rerun = reruns[-1]
        return replace(
            rerun,
            usage=_summed_usage(response.usage, rerun.usage),
            model_actual=response.model_actual or rerun.model_actual,
            model_asked=response.model_asked or rerun.model_asked,
            engine=response.engine or rerun.engine,
            elapsed=response.elapsed + rerun.elapsed,
        )

    def _lite_unpromoted(self, turn: _Turn, response: EngineResponse) -> bool:
        """True when the lite gate is open and the session's plan is still lite."""
        if not (self._lite_open or lite.lite_open(turn.request.engine_env)):
            return False
        try:
            find = getattr(self, "_transcript_file", None)
            path = find(response.engine or CODEX_ENGINE, response.session_id or "", turn.workdir) if find else None
            plan = json.loads(plan_path(str(path)).read_text(encoding="utf-8")) if path is not None else None
        except (OSError, ValueError):
            return False
        return lite.is_lite(plan)

    def _book_finish_review(self, turn: _Turn, outcome: FinishReviewOutcome) -> None:
        total = outcome.total_sec
        turn.elapsed += total
        turn.mono_elapsed += total
        if turn.timing is not None:
            turn.timing = replace(
                turn.timing,
                elapsed_sec=turn.timing.elapsed_sec + total,
                hook_sec=turn.timing.hook_sec + outcome.judge_sec,
                finish_review_sec=turn.timing.finish_review_sec + outcome.rework_sec,
                finish_review_blocks=turn.timing.finish_review_blocks + outcome.blocks,
            )
        try:
            self._audit.record(
                FINISH_REVIEW_INCIDENT, channel=turn.ctx.channel, thread_ts=turn.ctx.thread_ts,
                **outcome.audit_fields()["finish_review"],
            )
        except Exception:
            log.warning("마무리 점검 기록 실패", exc_info=True)
