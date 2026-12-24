"""Work on an answer that is already up: the in-place correction and the checks of what the turn did."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from ..guard.base import GuardContext
from ..observability.audit import IncidentKind
from .handoff_claim import find_handoff_claim, handoff_claim_unbacked

if TYPE_CHECKING:
    from ..engine.base import EngineResponse
    from ..guard.figurative import FigurativeGuard
    from ..session.manager import SessionDecision
    from .context import RequestContext
    from .pipeline_deps import PipelineCore, ProfileFacts, Seams, TurnInspection
    from .turn_state import _Turn

# Same name as the pipeline module so log lines keep their %(name)s.
log = logging.getLogger("slack_cli_agent.core.pipeline")


def _spawn_daemon(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, name="post-correct", daemon=True).start()


class AfterPost:
    def __init__(
        self, core: PipelineCore, facts: ProfileFacts, inspect: TurnInspection,
        post_corrector: FigurativeGuard | None, seams: Seams,
    ) -> None:
        self._engine = core.engine
        self._publisher = core.publisher
        self._audit = core.audit
        self._owner_user_id = facts.owner_user_id
        self._owner_ids = facts.owner_ids
        self._other_bot_names = tuple(facts.other_bot_names)
        self._turn_tools = inspect.turn_tools
        self._blocked_selfheal = inspect.blocked_selfheal
        self._command_fail_notify = inspect.command_fail_notify
        self._post_corrector = post_corrector
        self._spawn = seams.spawn or _spawn_daemon
        self._monotonic = seams.monotonic

    def report_blocked_tools(self, turn: _Turn) -> None:
        # Off the answer's path: a blocked-tool alert and heal turn must never
        # delay or fail the reply that is already up.
        callbacks = [
            (cb, label) for cb, label in (
                (self._blocked_selfheal, "차단 도구 셀프 해소"),
                (self._command_fail_notify, "명령 반복 실패 알림"),
            ) if cb is not None
        ]
        if not callbacks:
            return
        response, workdir, start = turn.response, turn.workdir, turn.start
        session = response.session_id or turn.decision.session_id or ""
        if not session:
            return
        engine = response.engine or self._engine.name
        channel, ts = turn.ctx.channel, turn.ctx.ts

        for callback, label in callbacks:
            def run(callback: Callable[[str, str, Path | None, float, str, str], None] = callback,
                    label: str = label) -> None:
                try:
                    callback(engine, session, workdir, start, channel, ts)
                except Exception:
                    log.warning("%s 실패 channel=%s", label, channel, exc_info=True)

            self._spawn(run)

    def correct(
        self, turn: _Turn, body: str, with_footer: Callable[[str], str], answer_parts: tuple[str, ...],
    ) -> None:
        """settings.figurative_after_post: run the figurative check on the
        posted body and rewrite the message when it changed something. Only a
        one-message reply: chat.update touches one ts. A failure keeps the
        posted text and is logged; it never touches the turn's outcome."""
        ctx, rich = turn.ctx, turn.rich
        corrector = self._post_corrector
        if corrector is None or len(answer_parts) != 1 or not body.strip():
            return
        ts = answer_parts[0]
        guard_ctx = GuardContext(
            channel=ctx.channel, thread_ts=ctx.thread_ts, asker_id=ctx.user,
            is_owner=ctx.user in self._owner_ids, owner_user_id=self._owner_user_id,
            request_text=ctx.text,
        )

        def run() -> None:
            started = self._monotonic()
            try:
                result = corrector.apply(body, guard_ctx)
                if not result.changed:
                    return
                self._publisher.update(ctx.channel, ts, with_footer(result.body), rich)
                self._audit.record(
                    IncidentKind.FIGURATIVE_FIX.value, channel=ctx.channel, thread_ts=ctx.thread_ts,
                    mode=result.detail.get("mode"), fixes=result.detail.get("fixes"),
                    after_post=True, ts=ts, elapsed_sec=round(self._monotonic() - started, 1),
                )
            except Exception:  # the answer is already up
                log.warning("게시 뒤 교정 실패 channel=%s ts=%s", ctx.channel, ts, exc_info=True)

        self._spawn(run)

    def audit_handoff_claim(
        self, ctx: RequestContext, body: str, response: EngineResponse, decision: SessionDecision,
    ) -> None:
        # Audit only; a failure here never touches the answer that is already up.
        if self._turn_tools is None:
            return
        try:
            if find_handoff_claim(body, self._other_bot_names) is None:
                return
            session = response.session_id or decision.session_id or ""
            tools = self._turn_tools(response.engine or self._engine.name, session) if session else None
            claim = handoff_claim_unbacked(body, tools, self._other_bot_names)
            if claim is not None:
                self._audit.record(
                    IncidentKind.HANDOFF_CLAIM_UNBACKED.value, channel=ctx.channel,
                    thread_ts=ctx.thread_ts, session_id=session, claim=claim[:200],
                )
        except Exception:
            log.warning("위임 주장 점검 실패", exc_info=True)
