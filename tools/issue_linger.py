"""Runs that are over but not ended, and issues that wait on another issue."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from pathlib import Path

from slack_cli_agent.engine.claude_result import result_event

# Past the longest pause between a final answer and the exit of a healthy run, which only flushes and cleans up.
AFTER_ANSWER_SEC = 120
WAIT_MARK = re.compile(r"<!-- sca-wait-issue: #(\d+) -->")
NEXT_ISSUE = "기다리는 이슈가 닫히면 다시 맡는다"


def answered(stdout: Path) -> bool:
    """The run printed its result object. Output is written once, at the end, so a run in a long call has none."""
    try:
        return result_event(stdout.read_text(errors="replace")) is not None
    except OSError:
        return False


def waited_issue(bodies: Iterable[str]) -> int:
    """The issue named by the latest wait mark; 0 when there is none."""
    found = [int(m[1]) for body in bodies if (m := WAIT_MARK.match(body))]
    return found[-1] if found else 0


def awaits_each_other(number: int, target: int, target_of: Callable[[int], int]) -> bool:
    """Whether following the waits from `target` leads back to `number`."""
    seen = {number}
    while target and target not in seen:
        seen.add(target)
        target = target_of(target)
    return target == number


def awaited(number: int, open_numbers: set[int], bodies_of: Callable[[int], list[str]]) -> int:
    """The open issue the latest wait mark names; 0 when none, or when that issue would wait on this one in turn."""

    def target_of(n: int) -> int:
        found = waited_issue(bodies_of(n))
        return found if found in open_numbers else 0

    target = target_of(number)
    if target == number or (target and awaits_each_other(number, target, target_of)):
        return 0
    return target
