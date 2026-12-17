"""The question-survival check, started early so its Slack call overlaps the work before the post."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import TYPE_CHECKING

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


class OriginProbeMixin:
    """Mixin for RequestPipeline: `_origin_gone`, answered by an early probe when there is a fresh one."""

    if TYPE_CHECKING:
        _origin_alive: OriginAliveChecker | None
        _monotonic: Callable[[], float]

        def _origin_gone(self, ctx: RequestContext) -> bool: ...

    def _start_origin_probe(self, ctx: RequestContext) -> None:
        checker = self._origin_alive
        if checker is None or is_synthetic_request(ctx):
            return
        probes: dict[tuple[str, str], _Probe] = self.__dict__.setdefault("_origin_probes", {})
        while len(probes) >= _PROBE_KEPT:
            probes.pop(next(iter(probes)), None)
        probes[(ctx.channel, ctx.ts)] = _Probe(lambda: checker.alive(ctx.channel, ctx.ts), self._monotonic())

    def _origin_gone_before_post(self, ctx: RequestContext) -> bool:
        probes: dict[tuple[str, str], _Probe] = self.__dict__.setdefault("_origin_probes", {})
        probe = probes.pop((ctx.channel, ctx.ts), None)
        if probe is not None and self._monotonic() - probe.started <= PROBE_REUSE_SEC and probe.answered():
            return probe.verdict is False
        return self._origin_gone(ctx)
