"""Runs every preflight check without stopping at the first failure, so a
person can fix several problems in one pass."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass

from .check import CheckResult, PreflightCheck, PreflightContext

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreflightReport:
    results: tuple[CheckResult, ...]
    #: Check names in results order. Empty for a report built by hand.
    names: tuple[str, ...] = ()

    @property
    def bootable(self) -> bool:
        return not any((not r.ok) and r.fatal for r in self.results)

    def failures(self) -> tuple[CheckResult, ...]:
        return tuple(r for r in self.results if not r.ok)

    def fatal_failures(self) -> tuple[CheckResult, ...]:
        return tuple(r for r in self.results if not r.ok and r.fatal)


class PreflightRunner:
    def __init__(self, checks: Sequence[PreflightCheck]) -> None:
        self._checks = tuple(checks)

    def run_all(self, ctx: PreflightContext) -> PreflightReport:
        return PreflightReport(
            results=tuple(self._run_one(c, ctx) for c in self._checks),
            names=tuple(c.name for c in self._checks),
        )

    @staticmethod
    def _run_one(check: PreflightCheck, ctx: PreflightContext) -> CheckResult:
        """An unexpected failure is itself a reason not to boot, so it becomes a
        fatal result rather than taking the whole run with it."""
        try:
            return check.run(ctx)
        except Exception as exc:
            # Exception arguments and chained causes can hold what the check was
            # reading, so a stand-in carries only the type and the stack.
            kind = type(exc).__name__
            redacted = RuntimeError(f"{kind} (인자 생략)").with_traceback(exc.__traceback__)
            log.error("점검 %s 가 예상 밖 예외로 끝났다", check.name, exc_info=redacted)
            return CheckResult(ok=False, detail=f"점검이 예상 밖 예외로 끝났다 : {kind}")
