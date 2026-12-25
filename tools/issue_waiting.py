"""Who each left-alone issue waits on, and whether that wait can end by itself."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class Wait:
    """Why one issue was left alone. `ends` counts only when no open issue blocks it."""

    reason: str
    ends: bool = False
    blockers: tuple[int, ...] = ()
    # A full cap frees a slot as soon as one blocker ends.
    any_one: bool = False


@dataclass(frozen=True)
class Verdict:
    ends: bool
    roots: tuple[int, ...]
    cycle: tuple[int, ...]


def settle(waits: Mapping[int, Wait]) -> dict[int, Verdict]:
    return {number: _trace(number, waits, ()) for number in waits}


def _trace(number: int, waits: Mapping[int, Wait], path: tuple[int, ...]) -> Verdict:
    if number in path:
        return Verdict(False, (), path[path.index(number):])
    wait = waits[number]
    blockers = [b for b in wait.blockers if b in waits]
    if not blockers:
        return Verdict(wait.ends, (number,), ())
    found = [_trace(b, waits, (*path, number)) for b in blockers]
    ends = (any if wait.any_one else all)(v.ends for v in found)
    if wait.any_one and ends:
        found = [v for v in found if v.ends]
    roots = tuple(sorted({root for v in found for root in v.roots}))
    return Verdict(ends, roots, next((v.cycle for v in found if v.cycle), ()))


def describe(number: int, wait: Wait, verdict: Verdict) -> str:
    parts = [wait.reason, "정상 대기" if verdict.ends else "스스로 끝나지 않음"]
    if verdict.cycle:
        parts.append("순환 " + " → ".join(f"#{n}" for n in (*verdict.cycle, verdict.cycle[0])))
    elif verdict.roots != (number,):
        parts.append("맨 앞 " + " ".join(f"#{n}" for n in verdict.roots))
    return " | ".join(parts)
