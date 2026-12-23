"""Prepare stage of RequestPipeline that starts the engine before the user prompt is written."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ..engine.base import Engine, EngineRequest
from ..engine.invokers import EngineInvoker
from ..engine.warm import MISS_START_FAILED, WARM_TURNS, engine_can_warm, warm_block_reason
from ..guard.plan_agent import PRESTART_ENV
from ..guard.pretool.plan_gate import GUIDANCE_ENV
from ..prompt.retrieval import IndexCache, RetrievalConfig, start_warm
from ..prompt.sections import is_silent
from .context import is_continuation
from .meta_turn import META_TURN_NOTE, meta_turn_for
from .pipeline_notes import SYSTEM_PROMPT_RESET_NOTE, THRESHOLD_RESET_NOTE, tier_note_retarget, with_request_header
from .pipeline_ports import GuidanceComposer
from .plan_prestart import new_result_path

if TYPE_CHECKING:
    from .pipeline import _Turn

log = logging.getLogger(__name__)


class WarmStageMixin:
    _engine: Engine
    _invoker: EngineInvoker
    _retrieval_config: Callable[[], RetrievalConfig] | None
    _retrieval_index: IndexCache
    _composer: Any
    _main_direct_reads: bool

    if TYPE_CHECKING:
        def _compose_system_prompt(self, turn: _Turn, *, resumed: bool) -> tuple[str, dict[str, Any], str, str]: ...

        def _composition_context(self, *args: Any, **kwargs: Any) -> Any: ...
        def _plan_gate_env(self, *args: Any, **kwargs: Any) -> dict[str, str]: ...

        def _plan_prestart_applies(self, engine_env: Mapping[str, str]) -> bool: ...

        def _excerpts_for(self, *args: Any) -> tuple[str, tuple[str, ...], dict[str, Any]]: ...

        def _build_prompt(self, ctx: Any, scope: str, decision: Any) -> str: ...

        def _rerun_owner_top_level_silence(self, *args: Any) -> Any: ...

        def _rerun_mentioned_silence(self, *args: Any) -> Any: ...

    def _rerun_silences(self, turn: _Turn) -> None:
        """Reruns a silence the turn owes an answer. Those are engine calls of seconds, so they
        get their own stage and settle_session stays the bookkeeping before them."""
        turn.stages.mark("settle_session")
        owed = is_silent(turn.response.body or "")
        response = self._rerun_owner_top_level_silence(
            turn.ctx, turn.principal, turn.request, turn.decision, turn.response)
        turn.response = self._rerun_mentioned_silence(turn.ctx, turn.request, turn.decision, response)
        turn.calls = [turn.response]
        if owed:
            turn.stages.mark("silence_rerun")

    def warm_retrieval(self) -> threading.Thread | None:
        return start_warm(self._retrieval_index, self._retrieval_config)

    def _cancel_warm(self, request_id: str) -> None:
        cancel = getattr(self._invoker, "cancel_warm", None)
        if cancel is not None:
            cancel(request_id)

    def _warm_start(self, turn: _Turn) -> None:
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
            env = turn.request.engine_env
            if self._plan_prestart_applies(env):
                # The planner starts after the prompt exists; its result file path is fixed now so the early
                # process carries the same env as the one the prestart stage would have started.
                turn.request = replace(turn.request, engine_env={**env, PRESTART_ENV: str(new_result_path())})
            self._invoker.warm_up(turn.request)
        except Exception:
            WARM_TURNS.note_miss(turn.request.request_id, MISS_START_FAILED)
            log.warning("엔진 미리 띄우기를 시작하지 못해 순서대로 진행한다", exc_info=True)

    def _engine_env_with_guidance(self, turn: _Turn) -> dict[str, str]:
        """The turn's engine env plus the `when:` guidance this request picked, for the plan hooks."""
        env = {k: v for k, v in turn.request.engine_env.items() if k != GUIDANCE_ENV}
        if not turn.decision.resume and is_continuation(turn.ctx):
            # The retry opened a new session, which holds none of the earlier plan.
            env.update(self._plan_gate_env(turn.tier, turn.config, turn.tools, (turn.ctx, False)))
        if not isinstance(self._composer, GuidanceComposer):
            return env
        ctx = self._composition_context(
            turn.ctx, turn.principal, turn.channel_mode, turn.channel_slug, turn.rich, turn.chat_level,
            turn.run_id, tier=turn.tier, reach=turn.reach, delegation=turn.delegation,
        )
        picked = self._composer.turn_guidance(ctx)
        return {**env, GUIDANCE_ENV: picked} if picked else env

    def _compose_request(self, turn: _Turn, prompt: str | None = None) -> EngineRequest:
        request, tier, delegation = turn.request, turn.tier, turn.delegation
        system_prompt, budget_report, header, knowledge = self._compose_system_prompt(
            turn, resumed=turn.decision.resume,
        )
        return replace(
            request, prompt="" if prompt is None else with_request_header(header, prompt),
            system_prompt=system_prompt, budget_report=budget_report,
            review_knowledge=knowledge, engine_env=self._engine_env_with_guidance(turn),
            retarget=tier_note_retarget(turn.principal, tier, delegation, self._main_direct_reads),
        )

    def _finish_prepare(self, turn: _Turn) -> _Turn:
        from ..session.manager import SYSTEM_PROMPT_RESET_REASON, THRESHOLD_RESET_REASON

        ctx, decision = turn.ctx, turn.decision
        meta_mode = meta_turn_for(ctx, decision)
        if meta_mode != "block":
            turn.excerpts, turn.excerpt_paths, turn.retrieval_audit = self._excerpts_for(
                ctx, turn.principal, turn.tier, turn.key, decision, turn.channel_mode, turn.channel_slug, turn.rich,
                turn.chat_level, turn.delegation,
            )
        turn.stages.mark("retrieval")
        prompt = self._build_prompt(ctx, turn.scope, decision)
        turn.stages.mark("build_prompt")
        if decision.reset_reason == THRESHOLD_RESET_REASON:
            # The new session re-read the thread from the start (_build_prompt rebuilt
            # the whole transcript).
            prompt = f"{THRESHOLD_RESET_NOTE}\n\n{prompt}"
        elif decision.reset_reason == SYSTEM_PROMPT_RESET_REASON:
            prompt = f"{SYSTEM_PROMPT_RESET_NOTE}\n\n{prompt}"
        if meta_mode in ("warn", "block"):
            prompt = f"{META_TURN_NOTE}\n\n{prompt}"
        turn.request = self._compose_request(turn, prompt)
        turn.stages.mark("compose")
        return turn
