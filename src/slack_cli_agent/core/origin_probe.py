"""The question-survival check, started early so its Slack call overlaps the work before the post."""

from __future__ import annotations

import threading
from collections.abc import Callable

from ..slack.origin_alive import OriginAliveChecker
from .auto_resume import is_synthetic_request
from .context import RequestContext

#: A probe older than this is not trusted: a rerun in between can leave the question deleted by post time.
PROBE_REUSE_SEC = 3.0
_PROBE_KEPT = 64


class _Probe:
    def __init__(self, check: Callable[[], bool | None], started: float) -> None:
        self.started = started
        self.verdict: bool | None = None
        self.failed = False
        self._thread = threading.Thread(target=self._run, args=(check,), name="origin-probe", daemon=True)
        self._thread.start()

    def _run(self, check: Callable[[], bool | None]) -> None:
        try:
            self.verdict = check()
        except Exception:  # noqa: BLE001 - the caller redoes the check on its own thread
            self.failed = True

    def answered(self) -> bool:
        self._thread.join(PROBE_REUSE_SEC)
        return not self._thread.is_alive() and not self.failed


class OriginCheck:
    """Whether a question is deleted, answered by an early probe when there is a fresh one."""

    def __init__(self, checker: OriginAliveChecker | None, monotonic: Callable[[], float]) -> None:
        self._origin_alive = checker
        self._monotonic = monotonic
        self._probes: dict[tuple[str, str], _Probe] = {}

    def start(self, ctx: RequestContext) -> None:
        checker = self._origin_alive
        if checker is None or is_synthetic_request(ctx):
            return
        while len(self._probes) >= _PROBE_KEPT:
            self._probes.pop(next(iter(self._probes)), None)
        self._probes[(ctx.channel, ctx.ts)] = _Probe(lambda: checker.alive(ctx.channel, ctx.ts), self._monotonic())

    def gone(self, ctx: RequestContext) -> bool:
        """Whether the question is definitely deleted. A watch follow-up has no
        Slack message behind its ts, so the lookup would always read as gone."""
        if is_synthetic_request(ctx):
            return False
        return self._origin_alive is not None and self._origin_alive.alive(ctx.channel, ctx.ts) is False

    def gone_before_post(self, ctx: RequestContext) -> bool:
        probe = self._probes.pop((ctx.channel, ctx.ts), None)
        if probe is not None and self._monotonic() - probe.started <= PROBE_REUSE_SEC and probe.answered():
            return probe.verdict is False
        return self.gone(ctx)
