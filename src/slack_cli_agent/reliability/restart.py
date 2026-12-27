"""Apply-delegated restart: request handoff, PID-replacement judgment, rollback.

A bot turn runs inside that turn's sandbox, and `launchctl kickstart` is
rejected from inside it ("Operation not permitted"). Calling the restart
directly from a turn also deadlocks: the restart waits for the turn's
in-flight request to finish, and that request is the one that triggered the
restart. So a turn never restarts itself; it only writes a request marker
for a supervisor process — started by launchd, outside any turn's sandbox —
to pick up and act on later.

PID replacement, not liveness, is the restart's success signal. A quiet
no-op kickstart leaves the old process (and its PID file) untouched, which
looks identical to "still healthy" if only liveness is checked.

Rollback is gated on whether *anything* is still serving, not on whether
the new PID came up. Restoring the previous copy while a process is still
running throws away a build that was never proven bad — plenty of restart
failures have had nothing to do with the new code (sandboxed kickstart,
missing PATH for a dependency lookup).
"""

from __future__ import annotations

import math
import os
import shutil
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from ..storage.atomic_file import write_text_atomic

#: Env var carrying "channel:ts" of the running turn to the engine child, for
#: the marker's second line.
TURN_ID_ENV = "TURN_ID"

#: Equals TURN_ID in the engine child env of an owner turn that is not
#: delegated, and is absent on every other turn.
OWNER_TURN_ENV = "SCA_OWNER_TURN"

#: Equals TURN_ID on a delegated turn whose sender the channel's
#: profile_edit_bots names, and is absent on every other turn.
PROFILE_EDIT_TURN_ENV = "SCA_PROFILE_EDIT_TURN"

#: Epoch seconds at which the bot started handling the request, the instant the
#: audit row measures elapsed from. Observability hooks use it as the turn span
#: start.
REQUEST_RECEIVED_AT_ENV = "SCA_REQUEST_RECEIVED_AT"

#: How long a worker holds new claims for a marker nobody picks up. The
#: supervisor restarts the worker and ingress itself; the worker never exits
#: on the marker, or one request restarts it twice. Past this, no supervisor
#: is assumed and claims resume.
APPLY_HOLD_MAX_SEC = 180.0

#: How long a drain or shutdown still waits on the turn that wrote the
#: marker. That turn is meant to end right after writing it; waiting longer
#: turns into the deadlock the marker exists to avoid. Stays under
#: shutdown_grace_sec, so the restart is still bounded.
APPLY_REQUESTER_GRACE_SEC = 240.0


@dataclass(frozen=True)
class ApplyRequest:
    requested_at: float
    turn_id: str | None = None
    #: What changed, from the third line on, carried into the completion DM.
    note: str = ""

    def render(self) -> str:
        # First line is the timestamp pending_apply ages against; the turn id,
        # if present, lets the bot process skip waiting on this one request
        # when it later sees a shutdown signal (avoids the same deadlock the
        # marker exists to dodge).
        lines = [str(int(self.requested_at))]
        if self.turn_id or self.note:
            lines.append(self.turn_id or "unknown")
        if self.note:
            lines.append(self.note)
        return "\n".join(lines) + "\n"

    @classmethod
    def parse(cls, text: str) -> ApplyRequest | None:
        lines = text.splitlines()
        try:
            requested_at = float(lines[0].strip())
        except (IndexError, ValueError):
            return None
        turn = lines[1].strip() if len(lines) > 1 else ""
        note = "\n".join(lines[2:]).strip()
        # The apply script writes "unknown" when it ran outside a turn.
        return cls(
            requested_at=requested_at,
            turn_id=turn if turn not in ("", "unknown") else None,
            note=note,
        )

    def requester(self) -> tuple[str, str] | None:
        """(channel, ts) of the turn that asked, from a "channel:ts" turn id."""
        if not self.turn_id or ":" not in self.turn_id:
            return None
        channel, _, ts = self.turn_id.partition(":")
        return (channel, ts) if channel and ts else None


class ApplyRequestWatch:
    """Whether an apply request arrived since this process started.

    Reads both names: the supervisor picks a request up by renaming it to
    apply-running. A marker older than the process is not this process's to
    act on: the restart it asked for has
    already happened, and honoring it again would drain every new worker in
    turn (restart loop).
    """

    def __init__(self, *, paths: Sequence[Path], started_at: float) -> None:
        self._paths = tuple(paths)
        # The marker's timestamp is whole seconds; compare at that resolution
        # so a request written in the start second still counts.
        self._since = math.floor(started_at)

    def pending(self) -> ApplyRequest | None:
        for path in self._paths:
            try:
                request = ApplyRequest.parse(path.read_text(encoding="utf-8"))
            except OSError:
                continue
            if request is not None and request.requested_at >= self._since:
                return request
        return None


class ApplyRequestWriter:
    """Writes the apply-request marker an external supervisor polls for."""

    def __init__(self, *, path: Path, now: Callable[[], float] = time.time) -> None:
        self._path = path
        self._now = now

    def write(self, turn_id: str | None = None) -> ApplyRequest:
        request = ApplyRequest(requested_at=self._now(), turn_id=turn_id)
        write_text_atomic(self._path, request.render())
        return request


class RestartLock:
    """Atomic mkdir lock so two applies can't restart the bot at once.

    mkdir either creates the directory or fails — unlike a plain existence
    check, two concurrent callers can't both read "free" and both proceed.
    A lock left behind by a run that was killed mid-restart would otherwise
    jam every later apply forever, so one older than stale_after_sec is
    treated as abandoned and cleared before the retry.
    """

    def __init__(
        self,
        *,
        path: Path,
        stale_after_sec: float = 1200.0,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._path = path
        self._stale_after_sec = stale_after_sec
        self._now = now

    def acquire(self) -> bool:
        if self._try_mkdir():
            return True
        try:
            age = self._now() - self._path.stat().st_mtime
        except OSError:
            # Vanished between the failed mkdir and this stat; try once more.
            return self._try_mkdir()
        if age < self._stale_after_sec:
            return False
        shutil.rmtree(self._path, ignore_errors=True)
        return self._try_mkdir()

    def release(self) -> None:
        shutil.rmtree(self._path, ignore_errors=True)

    def _try_mkdir(self) -> bool:
        try:
            self._path.mkdir(parents=True)
        except FileExistsError:
            return False
        # Stamp with the injected clock rather than trusting the filesystem's
        # own wall-clock mtime, so staleness checks are reproducible under a
        # fake clock in tests and still correct in production (now defaults
        # to time.time).
        stamp = self._now()
        os.utime(self._path, (stamp, stamp))
        return True


def restart_confirmed(
    *,
    pid_before: str | None,
    pid_after: str | None,
    alive: Callable[[str], bool],
) -> bool:
    """True only if a *new* process replaced the old one and is alive.

    `pid_after` equal to `pid_before` (or empty) means the restart never
    took effect, regardless of whether the old process happens to still be
    running.
    """
    if not pid_after:
        return False
    if pid_before and pid_after == pid_before:
        return False
    return alive(pid_after)


def should_rollback(*, restarted: bool, process_running: bool) -> bool:
    """Decide whether to restore the pre-apply copy.

    Only when the restart did not land *and* nothing is left serving at
    all — a process still running on the old PID means the bot hasn't
    actually been lost, so there's nothing to roll back from yet.
    """
    if restarted:
        return False
    return not process_running
