"""Finish review stage of RequestPipeline: the codex stand-in for Claude's Stop hook."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..engine.base import EngineResponse, Usage
from ..engine.turn_cancel import turn_stopped
from ..guard.codex_finish_review import FinishReviewOutcome, review_codex_turn
from ..guard.finish_checks import STATE_DIR_ENV
from ..prompt.sections import is_silent

if TYPE_CHECKING:
    from .pipeline_deps import PipelineCore
    from .turn_state import _Turn

log = logging.getLogger(__name__)

CODEX_ENGINE = "codex"
FINISH_REVIEW_INCIDENT = "finish_review_codex"


@dataclass(frozen=True)
class CodexReviewSource:
    """Where the review reads a turn's rollout, and the turn's time limit."""

    items: Callable[[str, str, Path | None, float], Sequence[Mapping[str, Any]] | None]
    timeout_sec: float
    #: The bot process does not carry SCA_STATE_DIR, so the review is told.
    state_dir: Path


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


class FinishReview:
    def __init__(self, core: PipelineCore, source: CodexReviewSource | None, monotonic: Callable[[], float]) -> None:
        self._audit = core.audit
        self._invoker = core.invoker
        self._codex_review = source
        self._monotonic = monotonic

    def review(self, turn: _Turn, response: EngineResponse) -> EngineResponse:
        """The response after one finish review. Never raises: the answer as it was ships on any failure."""
        source = self._codex_review
        session = response.session_id or ""
        if (
            source is None or not session or not response.ok or response.engine != CODEX_ENGINE
            or is_silent(response.body) or turn_stopped()
        ):
            return response
        reruns: list[EngineResponse] = []

        def rework(prompt: str) -> str | None:
            rerun = self._invoker.invoke(replace(
                turn.request, prompt=prompt, resume=True, session_id=session, interactive_session=False,
                carry=replace(turn.request.carry, engine=response.engine),
            ))
            reruns.append(rerun)
            body = (rerun.body or "").strip()
            return rerun.body if rerun.ok and body and not is_silent(body) else None

        try:
            outcome = review_codex_turn(
                load_items=lambda: source.items(CODEX_ENGINE, session, turn.workdir, turn.start),
                answer=response.body,
                user_prompt=turn.ctx.text,
                env={**os.environ, STATE_DIR_ENV: str(source.state_dir), **turn.request.engine_env},
                rework=rework,
                knowledge=turn.request.review_knowledge,
                seconds_left=source.timeout_sec - (self._monotonic() - turn.mono_start),
            )
        except Exception:
            log.warning("마무리 점검 실패", exc_info=True)
            return response
        self._book(turn, outcome)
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

    def _book(self, turn: _Turn, outcome: FinishReviewOutcome) -> None:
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
