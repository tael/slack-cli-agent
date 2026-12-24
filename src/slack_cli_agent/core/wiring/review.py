"""Assembly of the reaction reviews: postmortem, debug trace and format review."""

from __future__ import annotations

import logging
import shlex
import sys
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from ...auth.policy import turn_tier
from ...auth.principal import Principal, TrustLevel
from ...config.channel import channel_is_rich
from ...config.channel import channel_slug as slug_for
from ...engine.base import EngineRequest
from ...engine.tool_selection import ToolSelection
from ...prompt.sections import CompositionContext
from ...review.base import ReviewTarget, ReviewTask
from ...review.engine_adapter import ReviewEngineCaller
from ...review.format import FormatReviewTask
from ...review.ledger import ReviewLedger
from ...review.postmortem import PostmortemTask
from ...review.records import AnswerRecordFinder
from ...review.stale_reporter import StaleReviewReporter
from ...review.trace import DebugTraceTask
from ...slack.reactions import DEBUG_TRACE_EMOJI, FORMAT_REVIEW_EMOJI, POSTMORTEM_EMOJI
from ...slack.review_ports import (
    ReviewProgressDisplay,
    ReviewPublisher,
    SlackMessageLookup,
    SlackPermalinks,
    ThreadTranscriptPort,
)
from ..channel_kind import is_direct_message_channel
from ..periodic import PeriodicRunner
from ..pipeline import turn_reach
from ..source_state import code_root
from ..turn_composition import domain_applies

if TYPE_CHECKING:
    from ..application import Application

log = logging.getLogger(__name__)

#: Source repo root of this package, handed to postmortem and trace turns as the code
#: location they may read.
CODE_ROOT = code_root()


class ReviewWiring:
    def __init__(self, app: Application) -> None:
        self._app = app

    def ledger(self) -> ReviewLedger:
        app = self._app
        return app._once("_review_ledger_instance", lambda: ReviewLedger(
            app._database,
            # A review calls the engine up to twice (the retry for a missing
            # separator); anything shorter re-runs a review already in progress.
            stale_after_sec=app._settings.request_timeout_sec * 2,
        ))

    def stale_reporter(self) -> StaleReviewReporter:
        app = self._app
        return StaleReviewReporter(
            app.review_ledger(),
            ReviewPublisher(app.publisher()),
            app._profile.troubleshoot_channel,
        )

    def stale_runner(self) -> PeriodicRunner:
        # Once at startup is not enough: a restart is not the only thing that can
        # interrupt a review.
        app = self._app
        return PeriodicRunner(
            app.stale_review_reporter().sweep,
            app._settings.stale_review_sweep_interval_sec,
            name="stale_review",
        )

    def tasks(self) -> dict[str, ReviewTask]:
        return self._app._once("_review_tasks", self._build_tasks)

    def _build_tasks(self) -> dict[str, ReviewTask]:
        app = self._app
        settings = app._settings
        shared = {
            "ledger": app.review_ledger(),
            "message_lookup": SlackMessageLookup(app._client),
            "transcript": ThreadTranscriptPort(app._transcript_builder()),
            "answer_finder": AnswerRecordFinder(app._database),
            "reactions": app.reactions(),
            "permalinks": SlackPermalinks(app._client),
            "publisher": ReviewPublisher(app.publisher()),
            "troubleshoot_channel": app._profile.troubleshoot_channel,
            "owner_only_channels": settings.owner_only_channels,
            # Same cap as worker requests. Only a review past the permission and
            # ledger checks waits for a slot; a refused reaction takes none.
            "slots": app.concurrency_slots(),
            "slot_wait_sec": settings.request_timeout_sec,
            # Without a display, a running review and a dead one look the same.
            "progress": ReviewProgressDisplay(app.progress(), app._channels),
            "audit": app.audit(),
            # Same reporter as the request path, with only the threshold swapped
            # for the review one.
            "slow_reporter": app._slow_reporter(
                settings.override({"slow_report_sec": settings.review_slow_report_sec})
            ),
        }
        paths = app._profile.paths
        owner_name = app._names.resolve(app._profile.owner_user_id)
        return {
            POSTMORTEM_EMOJI: PostmortemTask(
                bot_display_name=app._profile.display_name,
                code_dir=str(CODE_ROOT),
                persona_dir=str(paths.persona),
                engine=app._review_engine(postmortem=True),
                **shared,
            ),
            DEBUG_TRACE_EMOJI: DebugTraceTask(
                bot_display_name=app._profile.display_name,
                code_dir=str(CODE_ROOT),
                persona_dir=str(paths.persona),
                owner_display_name=owner_name,
                engine=app._review_engine(debug_trace=True),
                **shared,
            ),
            FORMAT_REVIEW_EMOJI: FormatReviewTask(
                bot_display_name=app._profile.display_name,
                persona_dir=str(paths.persona),
                prompts_dir=str(paths.prompts),
                rewrite_command=app.rewrite_command(),
                rewriter=app.publisher(),
                engine=app._review_engine(format_review=True),
                **shared,
            ),
        }

    def rewrite_command(self) -> str:
        """The command the format review runs to correct the message it flagged.

        Assembled here because the interpreter and the profile are deployment
        facts the review package has no way to know. `sys.executable` rather
        than "python3" — the engine subprocess inherits a PATH that need not
        have this venv on it, and a different interpreter wouldn't have the
        package installed. `--profile-dir` is pinned to the directory this
        profile was actually loaded from; the default search order depends on
        an env var the subprocess may not carry.
        """
        profile = self._app._profile
        parts = [
            shlex.quote(sys.executable), "-m", "slack_cli_agent.cli", "rewrite",
            "--profile", shlex.quote(profile.name),
        ]
        source = profile.source_file
        if source is not None:
            parts += ["--profile-dir", shlex.quote(str(source.parent))]
        return " ".join(parts)

    def engine(
        self, *, postmortem: bool = False, debug_trace: bool = False, format_review: bool = False
    ) -> ReviewEngineCaller:
        """One caller per review kind: each carries its own *_NOTE.

        The review prompts say "follow the format in the system prompt", so an
        empty system prompt left the engine with no format, no "do not modify"
        rule and no persona.
        """
        app = self._app
        channel = app._profile.troubleshoot_channel
        principal = Principal(
            user_id=app._profile.owner_user_id,
            channel=channel,
            trust=TrustLevel.OWNER,
            is_direct_message=is_direct_message_channel(channel),
        )
        # ReviewEngineCaller passes no tools, so a review runs unrestricted as
        # the owner; the tier says that rather than readonly.
        # Worked out per call like model below: review_tasks() is cached, and
        # a value fixed here would miss a channels.json edit until a restart.
        review_tools = ToolSelection.unrestricted()

        # A non-owner's review runs with that person's read-only tools,
        # so its tier and reach are worked out from the requester and the
        # tools the turn actually got, not from the owner's.
        def tier(
            reviewer: Principal | None = None, tools: ToolSelection = review_tools,
        ) -> str:
            who = reviewer or principal
            return turn_tier(
                who, app._channels.get(channel),
                full_authority=app.access_policy.is_full_authority(who),
                readonly=not tools.can_act,
            ).value

        def system_prompt(
            prompt: str, reviewer: Principal = principal, tools: ToolSelection | None = None,
        ) -> str:
            # The owner turn's reach note names the tools the adapter will hand
            # it: a format review gets owner_format_tools, not unrestricted.
            if tools is None:
                tools = owner_format_tools(prompt) if format_review else review_tools
            config = app._channels.get(channel)
            reads_only, acting = turn_reach(app.engine, EngineRequest(
                prompt=prompt, system_prompt="", session_id=None, resume=False,
                model=None, effort="", workdir=app._profile.work_root,
                tools=tools, trust_level=reviewer.trust,
            ))
            return app._composer().compose(CompositionContext(
                principal=reviewer,
                # The review prompt carries the transcript; its words pick the
                # topic knowledge.
                prompt=prompt,
                channel_mode=config.mode if config else "default",
                channel_slug=slug_for(channel, config),
                # channel is left empty on purpose: a review turn has no thread
                # of its own, so ThreadCoordsSection would print an empty
                # thread_ts and an upload would land at the channel top level.
                is_rich=channel_is_rich(config),
                chat_level=config.chat if config else "normal",
                authority_granted=app.access_policy.is_full_authority(reviewer),
                # Same rule as an owner turn on the normal path (pipeline.py
                # _compose_system_prompt), so a review sees the domain facts
                # the reviewed conversation saw.
                include_domain=domain_applies(
                    config.workdir if config else None, Path.home()
                ),
                postmortem=postmortem,
                debug_trace=debug_trace,
                format_review=format_review,
                turn_tier=tier(reviewer, tools),
                turn_reads_only=reads_only,
                turn_acting_tools=acting,
            ))

        def scoped(requester: Principal, prompt: str) -> tuple[ToolSelection, str]:
            """A non-owner's review turn: this person's read-only tools, on Claude and Codex alike.

            A format review's correction comes back in the reply and
            FormatReviewTask writes it to the flagged message, so this turn
            needs no rewrite grant of its own. The system prompt is composed
            for this person, so the owner's guidance does not reach their turn.
            """
            policy = app.tool_policy()
            names = list(policy.tool_list_for(requester, prompt=prompt, readonly=True))
            tools = ToolSelection.from_names(
                names, lookups=policy.lookups_for(requester, readonly=True),
            )
            reviewer = replace(
                requester, channel=channel, is_direct_message=is_direct_message_channel(channel),
            )
            return tools, system_prompt(prompt, reviewer, tools)

        def owner_format_tools(prompt: str) -> ToolSelection:
            """The owner's format review turn.

            An unrestricted selection names no tools to claude, which then
            refuses Write, the rewrite Bash and every Slack lookup, so the
            correction the prompt asks for never runs. Hence the owner's
            read-only tools plus what the fix itself needs: Write for the
            correction file and the rewrite command, not a bare Bash. Each
            is added only when the owner's own turn already has the bare tool,
            so a profile that keeps Write or Bash from its owner does not get
            them back through a reaction."""
            policy = app.tool_policy()
            owner_turn = policy.tool_list_for(principal, prompt=prompt)
            names = list(policy.tool_list_for(principal, prompt=prompt, readonly=True))
            for needs, grant in (
                ("Write", "Write"), ("Bash", f"Bash({app.rewrite_command()}:*)"),
            ):
                if needs in owner_turn and grant not in names:
                    names.append(grant)
            return ToolSelection.from_names(
                names, lookups=policy.lookups_for(principal, readonly=True),
            )

        return ReviewEngineCaller(
            # passing the runner directly here would also skip fallback-switch handling
            invoker=app.engine_invoker,
            profile=app._profile,
            workdir=app._profile.work_root,
            system_prompt=system_prompt,
            scoped=scoped,
            owner_tools=owner_format_tools if format_review else None,
            # The same read paths a normal turn gets, plus the code root: a review is
            # told the code lives there, and persona/knowledge are symlinks whose
            # targets would otherwise be outside every allowed path.
            readable_dirs=(*app.readable_dirs, CODE_ROOT),
            tools=review_tools,
            turn_tier=tier,
            # Only a postmortem has its own model; trace and format reviews follow the
            # report channel's usual rules. Chosen per call, since review_tasks() is
            # cached and a value fixed here would miss a config edit until a restart.
            model=(
                app._profile.primary_engine.model_for_postmortem if postmortem
                else lambda: app.access_policy.model_for(principal)
            ),
        )

    def on_reaction(self, emoji: str, channel: str, ts: str, by_user: str) -> None:
        """Catches and logs review-task failures instead of propagating —
        otherwise one bad review event would block all future ones, and a
        swallowed failure would look identical to one that was never triggered.
        """
        app = self._app
        task = app.review_tasks().get(emoji)
        if task is None:
            return
        # A review is a full engine turn, so anyone adding the emoji repeatedly spends
        # that: owner and the channel's trusted_users only. `accepts_request` on top of
        # trust, since trust alone let a DM entry in the channel file hand a non-owner a
        # conversation a normal request would have been refused in.
        principal = app.access_policy.principal_for(channel, by_user)
        if principal.trust is TrustLevel.GENERAL or not app.access_policy.accepts_request(
            principal
        ):
            log.info("점검 권한이 없다 : %s %s:%s %s", emoji, channel, ts, by_user)
            return
        config = app._channels.get(channel)
        try:
            task.run(
                ReviewTarget(
                    channel=channel,
                    ts=ts,
                    by_user=by_user,
                    channel_name=getattr(config, "name", "") or channel,
                    rich=channel_is_rich(config),
                    # The review runs at this person's level, not the owner's.
                    requester=principal,
                )
            )
        except Exception:
            log.exception("점검 실패: %s %s:%s", emoji, channel, ts)
