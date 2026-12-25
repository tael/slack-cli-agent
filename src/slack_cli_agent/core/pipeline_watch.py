"""Watch follow-up of RequestPipeline: the next-check line, watch registration and closing a thread."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from ..auth.principal import Principal
from ..guard.watch import format_watch_time, held_until, watch_due_at, watch_next_check_at
from ..observability.audit import IncidentKind
from .auto_resume import reaction_ts
from .context import WATCH_FOLLOWUP_KEY, RequestContext, watch_extra

if TYPE_CHECKING:
    from .pipeline_deps import PipelineCore, ReplyDelivery, Seams, WatchPorts
    from .turn_state import _Draft, _Turn

# Same name as the pipeline module so log lines keep their %(name)s.
log = logging.getLogger("slack_cli_agent.core.pipeline")


LAUNCHED_WATCH_DESC = "코드가 발급한 이름으로 띄운 백그라운드 작업"
"""Watch description for work launched without a tag.

Fixed on purpose. The description is interpolated into the check turn's
prompt as an instruction, so putting the request text there would let a
sentence in it become that turn's instruction.
"""


class WatchFollowUp:
    def __init__(self, *, core: PipelineCore, delivery: ReplyDelivery, watch: WatchPorts, seams: Seams) -> None:
        self._audit = core.audit
        self._reactions = core.reactions
        self._awaiting = delivery.awaiting
        self._watch_queue = watch.watch_queue
        self._watch_results = watch.watch_results
        self._watch_eta_sec = watch.watch_eta_sec
        self._now = seams.now

    def next_check_at(
        self, due_raw: str | None, watch_desc: str = "", run_id: str = "", earlier_run_id: str = "",
    ) -> float | None:
        """The latest time the first check runs, or None when this bot reports no such time.

        A time stated in the description counts unless background work was launched: that
        watch reports as soon as the work exits."""
        if self._watch_eta_sec is None:
            return None
        now = self._now()
        due_at = watch_due_at(due_raw)
        if due_at is None and watch_desc and not self._watch_results.launched(
            self._watch_run_id(run_id, earlier_run_id)
        ):
            due_at = held_until(watch_desc, None, now)
        return watch_next_check_at(due_at, now, self._watch_eta_sec)

    def with_watch_eta(
        self, body: str, closing: bool, watch_desc: str, run_id: str, earlier_run_id: str,
        due_raw: str | None, at: float | None = None,
    ) -> str:
        """Adds the latest time the first watch check runs, so a reply that
        leaves something to wait on always says until when. The check loop
        picks a job only after min_gap has passed and wakes every interval,
        so created + min_gap + interval is the upper bound. `at` is that time
        when the caller already computed it for registration."""
        if self._watch_eta_sec is None or self._watch_queue is None or closing:
            return body
        if not watch_desc and not self._watch_results.launched(self._watch_run_id(run_id, earlier_run_id)):
            return body
        now = self._now()
        if at is None:
            at = watch_next_check_at(watch_due_at(due_raw), now, self._watch_eta_sec)
        return body.rstrip() + f"\n\n> 다음 확인 : {format_watch_time(at, now)} 까지"

    def _close_thread(self, ctx: RequestContext) -> None:
        """Releases the thread's pending watches and awaiting state once a
        closing reply is posted. Cleanup failures never undo the post."""
        closed: list[str] = []
        try:
            if self._watch_queue is not None:
                closed = self._watch_queue.close_thread(ctx.channel, ctx.thread_ts)
            if self._awaiting is not None:
                self._awaiting.set_awaiting(ctx.channel, ctx.thread_ts, False)
        except Exception as exc:  # noqa: BLE001 — the answer is already sent
            log.warning("종결 스레드 정리 실패 : %s", exc)
            return
        if self._reactions is not None:
            for msg_ts in closed:
                try:
                    self._reactions.mark_done(ctx.channel, msg_ts)
                except Exception as exc:  # noqa: BLE001 — cosmetic
                    log.error("감시 표식 정리 실패 : 채널 %s, %s", ctx.channel, exc)
            # The root may carry a mark from an earlier watch that was already
            # closed (replaced or merged), so no open row points at it.
            if ctx.thread_ts and ctx.thread_ts not in closed:
                try:
                    self._reactions.clear_watch(ctx.channel, ctx.thread_ts)
                except Exception as exc:  # noqa: BLE001 — cosmetic
                    log.error("루트 감시 표식 정리 실패 : 채널 %s, %s", ctx.channel, exc)
        self._audit.record(
            IncidentKind.THREAD_CLOSED.value, channel=ctx.channel,
            thread_ts=ctx.thread_ts, watches=len(closed),
        )

    def earlier_launch_note(self, earlier_run_id: str) -> str:
        """Tells a post-reset retry that the attempt before it already started
        background work, or "" when it started none."""
        if not earlier_run_id or not self._watch_results.launched(earlier_run_id):
            return ""
        path = self._watch_results.path_for(earlier_run_id)
        return (
            "앞선 시도가 이 요청의 백그라운드 작업을 이미 시작했다. "
            f"결과 파일 : {path}\n"
            "같은 작업을 다시 시작하지 말고 이 파일로 진행 상황을 확인해 답해라."
        )

    def _watch_run_id(self, run_id: str, earlier_run_id: str) -> str:
        """Which result file the watch should read after a possible reset.

        The retry's own file wins when it launched work. Otherwise the earlier
        attempt's file is the only work running for this request, and the
        retry's name points at a file that will never appear.
        """
        if not earlier_run_id or self._watch_results.launched(run_id):
            if earlier_run_id and self._watch_results.launched(earlier_run_id):
                log.warning(
                    "세션 리셋 전후 두 시도가 모두 백그라운드 작업을 띄웠다 : %s, %s",
                    earlier_run_id, run_id,
                )
            return run_id
        if self._watch_results.launched(earlier_run_id):
            return earlier_run_id
        return run_id

    def _watch_desc_for_launched(self, workdir: Path, run_id: str) -> str:
        """What to watch when the engine launched background work but emitted
        no tag."""
        if not self._watch_results.launched(run_id):
            return ""
        return LAUNCHED_WATCH_DESC

    def _register_watch(
        self, ctx: RequestContext, principal: Principal, description: str,
        workdir: Path, run_id: str, due_at: float | None = None,
        report_due_at: float | None = None,
    ) -> bool:
        if self._watch_queue is None:
            return False
        extra = watch_extra(ctx)
        followup = WATCH_FOLLOWUP_KEY in (extra or {})
        before = self._open_watch_msg_ts(ctx)
        try:
            self._watch_queue.enqueue(
                ctx.channel, ctx.thread_ts, description,
                # A watch follow-up's ts is no message: no marks, no deletion check.
                # A resume step marks the origin message, which the worker also marks.
                msg_ts="" if followup else reaction_ts(ctx), trust=principal.trust,
                # Kept so the check turn runs as the person who registered it.
                # The follow-up flag carries the one-per-chain cap forward.
                extra=extra,
                # Pinned here rather than recomputed at check time: the channel
                # config can change in between, and the result of the work sits
                # under the directory the request actually ran in.
                workdir=str(workdir),
                run_id=run_id,
                due_at=due_at,
                **({"report_due_at": report_due_at} if report_due_at is not None else {}),
            )
        except Exception as exc:  # noqa: BLE001 — the answer is already sent; a retry on this failure would double-post it
            log.warning("감시 등록 실패 : %s", exc)
            return False
        log.info("감시 등록 : %s", description[:80])
        self._settle_replaced_watches(ctx, before)
        return True

    def _open_watch_msg_ts(self, ctx: RequestContext) -> list[str]:
        lister = getattr(self._watch_queue, "open_msg_ts", None)
        if lister is None:
            return []
        try:
            return list(lister(ctx.channel, ctx.thread_ts))
        except Exception as exc:  # noqa: BLE001 — cosmetic lookup
            log.warning("기존 감시 표식 조회 실패 : 채널 %s, %s", ctx.channel, exc)
            return []

    def _settle_replaced_watches(self, ctx: RequestContext, before: list[str]) -> None:
        """Enqueue closes earlier watches of the thread (replace or merge) without
        touching Slack, so their watch marks are replaced by the final mark here."""
        if self._reactions is None or self._watch_queue is None:
            return
        for msg_ts in before:
            try:
                if msg_ts == reaction_ts(ctx) or self._watch_queue.active_watch(ctx.channel, msg_ts):
                    continue
                self._reactions.mark_done(ctx.channel, msg_ts)
            except Exception as exc:  # noqa: BLE001 — cosmetic
                log.error("대체된 감시 표식 정리 실패 : 채널 %s, %s", ctx.channel, exc)

    def follow_up(
        self, turn: _Turn, draft: _Draft, next_check_at: float | None, *, posted: bool = True,
    ) -> bool:
        """Closes the thread or registers its watch; whether a watch is now running.

        A reply that never reached the thread closes nothing and registers no
        tag watch: the asker has not seen it. Work already launched is still
        watched, since it runs whether or not the reply went up.
        """
        ctx = turn.ctx
        watch_desc = draft.watch_desc
        watch_run_id = self._watch_run_id(turn.run_id, turn.earlier_run_id)
        if not posted:
            watch_desc = self._watch_desc_for_launched(turn.workdir, watch_run_id)
        elif draft.closing:
            self._close_thread(ctx)
        else:
            watch_desc = watch_desc or self._watch_desc_for_launched(turn.workdir, watch_run_id)
        watching = bool(watch_desc) and self._register_watch(
            ctx, turn.principal, watch_desc, turn.workdir, watch_run_id, watch_due_at(draft.watch_due_raw),
            None if draft.closing and posted else next_check_at,
        )
        # Records how this reply landed on the watch question, so the NOWATCH verdict
        # rate can be aggregated.
        self._audit.record(
            IncidentKind.WATCH_VERDICT.value, channel=ctx.channel, thread_ts=ctx.thread_ts,
            verdict="watch" if watching else ("nowatch" if draft.had_nowatch else "missing"),
        )
        return watching
