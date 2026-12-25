"""Immutable context for a single request."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from .jsonsafe import dump_json

#: `extra` key of a request the runner made after a failed watch. Its ts is
#: not a Slack message, and the watch it registers carries the key too, which
#: caps the follow-up at one per chain.
WATCH_FOLLOWUP_KEY = "watch_followup"

#: `extra` key of a request the auto-resume made. Holds the step number, the
#: original request ts and the original turn's start time.
AUTO_RESUME_KEY = "auto_resume"
ABSORBED_FIELD = "absorbed"

#: `extra` key the queue writes on a representative when it claims it: the reaction
#: targets of the queued messages collapsed behind it. Kept on the row so a restart or
#: a requeue does not lose them.
QUEUE_ABSORBED_KEY = "queue_absorbed"
#: An app posted under the owner's ID; intake treats it as the owner's message and drops the bot markers.
VIA_APP_KEY = "via_app"


@dataclass(frozen=True)
class RequestContext:
    channel: str
    user: str
    ts: str
    thread_ts: str
    text: str
    files: tuple[Mapping[str, Any], ...] = ()
    #: Slack's own link-preview attachments on the event, used to recover the body of a
    #: channel the bot cannot read. Unlike files, these are never downloaded.
    unfurl_attachments: tuple[Mapping[str, Any], ...] = ()
    missed_files: int = 0
    unaddressed: bool = False
    late: bool = False
    requeued: bool = False
    queued_at: float | None = None
    first_reaction_at: float | None = None
    #: Wall-clock stamps of the intake path, for the audit row's e2e_sec: the socket
    #: handler took the event, the queue stored the job, the worker started on it.
    received_at: float | None = None
    enqueued_at: float | None = None
    claimed_at: float | None = None
    is_direct_message: bool = False
    #: Taken from the event's bot_id, not a users_info lookup: a failed lookup would
    #: read as "a person".
    from_bot: bool = False
    #: The event's own bot_id, kept so a trusted_delegate_bots entry by bot ID can match.
    bot_id: str = ""
    extra: Mapping[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> tuple[str, str]:
        return (self.channel, self.ts)

    @property
    def has_no_request(self) -> bool:
        """Nothing left to act on once the bot's own mention is stripped.

        A message with attachments is a request even with no words: a voice
        memo usually arrives with empty text or a mention only.
        """
        return not self.text.strip() and not self.files

    def marked_late(self) -> RequestContext:
        return replace(self, late=True)

    def marked_requeued(self, queued_at: float) -> RequestContext:
        return replace(self, requeued=True, queued_at=queued_at)

    def with_first_reaction(self, at: float) -> RequestContext:
        return replace(self, first_reaction_at=at)

    def with_received(self, at: float) -> RequestContext:
        return replace(self, received_at=at)

    def with_claim(self, enqueued_at: float, claimed_at: float) -> RequestContext:
        return replace(self, enqueued_at=enqueued_at, claimed_at=claimed_at)

    def to_json(self) -> str:
        return dump_json(asdict(self))

    @classmethod
    def from_json(cls, payload: str) -> RequestContext:
        data = json.loads(payload)
        data["files"] = tuple(data.get("files") or ())
        data["unfurl_attachments"] = tuple(data.get("unfurl_attachments") or ())
        return cls(**data)


def watch_extra(ctx: RequestContext) -> dict[str, Any] | None:
    """What a watch keeps of the turn that registered it: who a follow-up runs as, and the chain step."""
    step = int((getattr(ctx, "extra", None) or {}).get(WATCH_FOLLOWUP_KEY) or 0)
    kept = {"user": ctx.user, "bot_id": getattr(ctx, "bot_id", ""), WATCH_FOLLOWUP_KEY: step}
    return {key: value for key, value in kept.items() if value} or None


def is_continuation(ctx: RequestContext) -> bool:
    """An auto-resume turn: it carries on work an earlier turn of the thread planned and started."""
    return bool((ctx.extra or {}).get(AUTO_RESUME_KEY))


def reaction_target(ctx: RequestContext) -> str:
    """The message a request's reaction belongs on: a resume step marks its origin."""
    step = (ctx.extra or {}).get(AUTO_RESUME_KEY)
    return str(step.get("origin_ts") or ctx.ts) if step else ctx.ts


def queue_absorbed_targets(ctx: RequestContext) -> list[str]:
    return [str(ts) for ts in (ctx.extra or {}).get(QUEUE_ABSORBED_KEY) or []]


def with_queue_absorbed(ctx: RequestContext, targets: list[str]) -> RequestContext:
    merged = list(dict.fromkeys([*queue_absorbed_targets(ctx), *targets]))
    return replace(ctx, extra={**(ctx.extra or {}), QUEUE_ABSORBED_KEY: merged})
