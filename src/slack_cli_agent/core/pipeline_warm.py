"""Prepare stage of RequestPipeline that starts the engine before the user prompt is written."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from ..engine.base import EngineRequest
from ..engine.warm import MISS_START_FAILED, WARM_TURNS, engine_can_warm, warm_block_reason
from ..session.manager import SYSTEM_PROMPT_RESET_REASON, THRESHOLD_RESET_REASON
from .context import is_continuation
from .meta_turn import META_TURN_NOTE, meta_turn_for
from .pipeline_flow import TurnFlow
from .pipeline_notes import SYSTEM_PROMPT_RESET_NOTE, THRESHOLD_RESET_NOTE, tier_note_retarget, with_request_header
from .turn_composition import TurnComposition, TurnView

if TYPE_CHECKING:
    from .pipeline_deps import PipelineCore, PlanOptions
    from .pipeline_prompt import UserPrompt
    from .pipeline_retrieval import ExcerptStage
    from .turn_state import _Turn

log = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class PrepareShared:
    flow: TurnFlow
    composition: TurnComposition
    excerpts: ExcerptStage
    prompt: UserPrompt


class WarmStage:
    def __init__(self, core: PipelineCore, plan: PlanOptions, shared: PrepareShared) -> None:
        self._engine = core.engine
        self._invoker = core.invoker
        self._main_direct_reads = plan.main_direct_reads
        self._flow = shared.flow
        self._composition = shared.composition
        self._excerpts = shared.excerpts
        self._prompt = shared.prompt

    def cancel(self, request_id: str) -> None:
        cancel = getattr(self._invoker, "cancel_warm", None)
        if cancel is not None:
            cancel(request_id)

    def start(self, turn: _Turn) -> None:
        """Starts the engine process while the slow lookups of the user prompt are still to run.

        The system prompt, session, tools and servers are settled by now; only
        the user prompt (thread transcript, retrieval excerpts) is not. A failure
        here leaves the turn on the usual serial path.
        """
        try:
            if not engine_can_warm(self._engine, turn.request):
                WARM_TURNS.note_miss(turn.request.request_id, warm_block_reason(self._engine, turn.request))
                return
            turn.request = self._compose_request(turn)
            turn.stages.mark("warm_compose")
            self._invoker.warm_up(turn.request)
        except Exception:
            WARM_TURNS.note_miss(turn.request.request_id, MISS_START_FAILED)
            log.warning("엔진 미리 띄우기를 시작하지 못해 순서대로 진행한다", exc_info=True)

    def engine_env(self, turn: _Turn) -> dict[str, str]:
        env = dict(turn.request.engine_env)
        if not turn.decision.resume and is_continuation(turn.ctx):
            # The retry opened a new session, which holds none of the earlier turns.
            env.update(self._flow.env(turn.tier, turn.config, turn.tools, (turn.ctx, False)))
        return env

    def _compose_request(self, turn: _Turn, prompt: str | None = None) -> EngineRequest:
        request, tier, delegation = turn.request, turn.tier, turn.delegation
        system_prompt, budget_report, header, knowledge = self._composition.system_prompt(
            turn, resumed=turn.decision.resume,
        )
        composed = "" if prompt is None else with_request_header(header, prompt)
        return replace(
            request, prompt=composed, carry=replace(request.carry, rebuild=self._rebuilder(turn, composed)),
            system_prompt=system_prompt, budget_report=budget_report,
            review_knowledge=knowledge, engine_env=self.engine_env(turn),
            retarget=tier_note_retarget(turn.principal, tier, delegation, self._main_direct_reads),
        )

    def _rebuilder(self, turn: _Turn, composed: str) -> Callable[[EngineRequest], EngineRequest]:
        """The `carry.rebuild` of the composed request. A rerun replaces the prompt and
        keeps the other fields, and rebuilding would drop what it asks."""
        def rebuild(request: EngineRequest) -> EngineRequest:
            if request.prompt != composed:
                return request
            fresh = replace(turn, decision=replace(
                turn.decision, resume=False, rebuild_full=True, after_ts=None,
            ))
            system_prompt, budget_report, header, knowledge = self._composition.system_prompt(
                fresh, resumed=False,
            )
            prompt = self._user_prompt(fresh)
            turn.history_read_ok = fresh.history_read_ok
            return replace(
                request, session_id=None, resume=False,
                prompt=with_request_header(header, prompt),
                system_prompt=system_prompt, budget_report=budget_report,
                review_knowledge=knowledge, engine_env=self.engine_env(fresh),
            )

        return rebuild

    def _user_prompt(self, turn: _Turn) -> str:
        ctx, decision = turn.ctx, turn.decision
        prompt, turn.history_read_ok = self._prompt.build_read(ctx, turn.scope, decision)
        if decision.reset_reason == THRESHOLD_RESET_REASON:
            # The new session re-read the thread from the start (UserPrompt.build rebuilt
            # the whole transcript).
            prompt = f"{THRESHOLD_RESET_NOTE}\n\n{prompt}"
        elif decision.reset_reason == SYSTEM_PROMPT_RESET_REASON:
            prompt = f"{SYSTEM_PROMPT_RESET_NOTE}\n\n{prompt}"
        if meta_turn_for(ctx, decision) in ("warn", "block"):
            prompt = f"{META_TURN_NOTE}\n\n{prompt}"
        return prompt

    def finish(self, turn: _Turn) -> _Turn:
        ctx, decision = turn.ctx, turn.decision
        # The rest of `start` (the spawn), so a slow one is not read as slow retrieval.
        turn.stages.mark("warm_start")
        if meta_turn_for(ctx, decision) != "block":
            turn.excerpts, turn.excerpt_paths, turn.retrieval_audit = self._excerpts.find(
                TurnView.of(turn), turn.key, decision,
            )
        turn.stages.mark("retrieval")
        prompt = self._user_prompt(turn)
        turn.stages.mark("build_prompt")
        turn.request = self._compose_request(turn, prompt)
        turn.stages.mark("compose")
        return turn
