"""How a turn ends without an answer to post: silence, or a stop by the user."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from ..engine.turn_cancel import turn_stopped
from ..observability.audit import IncidentKind
from ..slack.reactions import USER_STOPPED_REASON
from .ports import HandleOutcome

if TYPE_CHECKING:
    from .auto_resume import AutoResume
    from .pipeline_ports import AuditPort
    from .turn_state import _Turn


def shows_failure(turn: _Turn) -> bool:
    """Whether the progress display closes as failed; a stopped turn is not a failure."""
    return bool(turn.response.failure_reason) and not turn_stopped()


class FinishOutcomes:
    def __init__(self, audit: AuditPort, auto_resume: AutoResume, record: Callable[..., None]) -> None:
        self._audit = audit
        self._auto_resume = auto_resume
        self._record = record

    def silent(self, turn: _Turn, reason: str = "") -> HandleOutcome:
        self._record(turn)
        self._audit.record(IncidentKind.SILENT.value, channel=turn.ctx.channel, thread_ts=turn.ctx.thread_ts)
        return HandleOutcome(ok=True, silent=True, silent_reason=reason)

    def stopped(self, turn: _Turn) -> HandleOutcome:
        """A turn the user stopped: recorded, nothing posted, completed rather than failed.

        A failed outcome would be reopened by catch-up and the stopped turn would run again.
        """
        self._record(turn, failure=USER_STOPPED_REASON)
        self._auto_resume.take_reservation(turn.ctx, turn.start)
        return HandleOutcome(ok=True, silent=True, silent_reason=USER_STOPPED_REASON)
