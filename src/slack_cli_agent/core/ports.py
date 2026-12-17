"""Contract between the worker (consumes the queue) and the pipeline (handles one
request end to end). Kept as a Protocol, not ABC, since there's no shared base
implementation to inherit.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from .context import RequestContext


@dataclass(frozen=True)
class HandleOutcome:
    ok: bool
    failure: str = ""
    posted_ts: str = ""
    # Not a failure — ok stays True. Kept separate from failure because the reaction
    # marker differs: silence gets a "muted" mark and counts as done, failure gets an
    # x mark and is retried.
    silent: bool = False
    # Reason word after the silent mark; picks the reaction emoji (slack.reactions).
    silent_reason: str = ""
    # Also not a failure. Handed off to the watch queue, so the message keeps an
    # unfinished mark: a done mark would drop it from catch-up recovery while the
    # follow-up is still pending. The queue row itself completes.
    watching: bool = False
    # ok stays True: the engine's turn finished and must not be run again for
    # a Slack failure. failure holds the post error and the asker gets the
    # failed mark, since the answer never reached them.
    post_failed: bool = False
    # A turn whose auto-resume is queued, failed or not. The job completes and the origin
    # message keeps its in-progress mark; the last turn of the resume chain settles it.
    resumed: bool = False
    # A failed turn whose own answer reached the thread (the time-limit answer). The job
    # completes with the failure mark: a failed row is reopened by catch-up, which reads a
    # request answered at top level (a DM) as unanswered and runs it again.
    answered: bool = False


@runtime_checkable
class RequestHandler(Protocol):
    def handle(self, ctx: RequestContext) -> HandleOutcome:
        # Must not raise. Any failure is reported as ok=False with a reason so the
        # worker can record it on the queue; letting the worker catch it would lose that reason.
        ...
