"""Who each left-alone issue waits on, and whether that wait can end by itself."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

import issue_triage

from slack_cli_agent.storage.atomic_file import write_text_atomic

STALL_SEC = 30 * 60


@dataclass(frozen=True)
class Wait:
    """Why one issue was left alone. `ends` counts only when no open issue blocks it."""

    reason: str
    ends: bool = False
    blockers: tuple[int, ...] = ()
    # A full cap frees a slot as soon as one blocker ends.
    any_one: bool = False
    # Only the owner can end it, so it is no stall.
    owner: bool = False
    # Moves while the wait makes progress, without showing in the reason.
    state: str = ""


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


def track(path: Path, waits: Mapping[int, Wait], progress: Mapping[int, Any], now: float) -> dict[int, float]:
    """Since when each wait has looked the same. Kept in a file, since every deploy restarts the daemon."""
    try:
        known = json.loads(path.read_text(encoding="utf-8"))
        before = {int(n): (str(seen["state"]), float(seen["since"])) for n, seen in known.items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        before = {}
    kept: dict[int, dict[str, Any]] = {}
    for number, wait in waits.items():
        state = sha256(json.dumps([wait.reason, wait.state, progress[number]]).encode()).hexdigest()
        old, since = before.get(number, ("", now))
        kept[number] = {"state": state, "since": min(since, now) if old == state else now}
    write_text_atomic(path, json.dumps(kept))
    return {number: seen["since"] for number, seen in kept.items()}


def stalls(
    waits: Mapping[int, Wait], verdicts: Mapping[int, Verdict], since: Mapping[int, float], now: float,
) -> dict[int, str]:
    """The issues at the front that will not move, and why. Those behind them move once these do."""
    found = {}
    for number, verdict in verdicts.items():
        if number in verdict.cycle:
            found[number] = "서로 기다린다"
        elif verdict.roots != (number,) or waits[number].owner:
            continue
        elif not verdict.ends:
            found[number] = f"스스로 끝나지 않는다: {waits[number].reason}"
        elif now - since[number] > STALL_SEC:
            found[number] = f"{int(now - since[number]) // 60}분째 변화가 없다: {waits[number].reason}"
    return found


def epic_wait(number: int, issues: list[dict[str, Any]]) -> Wait:
    parts = tuple(i["number"] for i in issues if (p := issue_triage.part_of(i)) and p[0] == number)
    if not parts:
        return Wait("남은 하위 이슈가 없는 epic")
    return Wait(f"하위 이슈 {' '.join(f'#{n}' for n in parts)} 대기", blockers=parts)
