"""Stand-in for tests that do not exercise the startup gate.

Only the check list is swapped; judgement and output stay real, since a double
that skips the real work lets regressions through.
"""

from __future__ import annotations

from typing import ClassVar

from slack_cli_agent.preflight.check import CheckResult, PreflightCheck, PreflightContext
from slack_cli_agent.preflight.suite import PreflightSuite


class pinned_check(PreflightCheck):
    name: ClassVar[str] = "고정"

    def __init__(self, *, ok: bool, fatal: bool = True) -> None:
        self._ok = ok
        self._fatal = fatal

    def run(self, ctx: PreflightContext) -> CheckResult:
        return CheckResult(ok=self._ok, detail="시험용 고정 결과", fatal=self._fatal)


def pinned_suite(*, bootable: bool) -> PreflightSuite:
    return PreflightSuite(checks=(pinned_check(ok=bootable),))


def passing_suite() -> PreflightSuite:
    return pinned_suite(bootable=True)


def blocking_suite() -> PreflightSuite:
    return pinned_suite(bootable=False)
