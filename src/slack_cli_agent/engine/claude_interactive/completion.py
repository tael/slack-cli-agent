"""Decides when an interactive turn is finished from the hook events recorded by stop_shim.

A Stop is not the end of a turn by itself. A Stop hook can block it and make
the model continue (the continuation's Stop has stop_hook_active true), and a
lead that spawned teammates stops several times while they work. The measured
background_tasks list still says "running" on the final Stop, so it is only
used to count teammates, never to decide completion.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from slack_cli_agent.core.jsonl import jsonl_lines
from slack_cli_agent.storage.stop_outcome import OUTCOME_ALLOW, OUTCOME_BLOCK, STOP_OUTCOME_EVENT

NS_PER_S = 1_000_000_000

DEFAULT_BLOCK_GRACE_S = 2.0
DEFAULT_TEAM_SETTLE_S = 3.0
DEFAULT_QUIET_S = 20.0
DEFAULT_CAP_S = 900.0

REASON_STOP = "stop"
REASON_TEAMMATES_IDLE = "teammates_idle"
REASON_QUIET = "quiet"
REASON_CAP = "cap"
REASON_SESSION_END = "session_end"
REASON_STOP_FAILURE = "stop_failure"
# Set by the transport when no completion was decided.
REASON_TIMEOUT = "timeout"
REASON_PROCESS_EXIT = "process_exit"
# Endings that cut the turn off; teammates are in-process and vanish with the lead.
INCOMPLETE_REASONS = frozenset({
    REASON_STOP_FAILURE, REASON_CAP, REASON_QUIET, REASON_TIMEOUT, REASON_PROCESS_EXIT,
})

TEAMMATE_TASK_TYPE = "teammate"
AGENT_TOOL = "Agent"


@dataclass(frozen=True)
class StopWaits:
    """How long the latest Stop waits before the turn counts as done on its own.

    `verdict_wait_s` is set when the finish hook is registered for the turn: the
    hook may run longer than `block_grace_s` and then block, so a Stop without a
    verdict waits that long instead of the grace.
    """

    block_grace_s: float = DEFAULT_BLOCK_GRACE_S
    team_settle_s: float = DEFAULT_TEAM_SETTLE_S
    quiet_s: float = DEFAULT_QUIET_S
    verdict_wait_s: float | None = None


DEFAULT_WAITS = StopWaits()


@dataclass(frozen=True)
class HookEvent:
    name: str
    stamp_ns: int
    payload: Mapping[str, Any]


@dataclass(frozen=True)
class Completion:
    reason: str
    prompt_id: str | None
    last_assistant_message: str | None
    session_id: str | None
    transcript_path: str | None
    stop_hook_active: bool
    teammate_count: int
    stop_count: int
    is_error: bool = False
    error_text: str = ""
    # The Stop hook was registered but gave no verdict within its wait cap.
    verdict_timed_out: bool = False


def load_events(turn_dir: Path) -> list[HookEvent]:
    """Recorded events oldest first; files that do not parse are skipped."""
    events: list[HookEvent] = []
    for path in turn_dir.glob("*.json"):
        name, _, stamp = path.stem.rpartition("-")
        if not name or not stamp.isdigit():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(payload, Mapping):
            events.append(HookEvent(name, int(stamp), payload))
    return sorted(events, key=lambda event: event.stamp_ns)


def _turn_events(events: Iterable[HookEvent]) -> tuple[list[HookEvent], str | None]:
    """Events from the first UserPromptSubmit on, and that prompt's id."""
    ordered = list(events)
    start = next((i for i, e in enumerate(ordered) if e.name == "UserPromptSubmit"), None)
    if start is None:
        return [], None
    prompt_id = ordered[start].payload.get("prompt_id")
    prompt_id = prompt_id if isinstance(prompt_id, str) else None
    turn = [
        e for e in ordered[start:]
        if prompt_id is None or e.payload.get("prompt_id") in (None, prompt_id)
        or e.name == "SessionEnd"
    ]
    return turn, prompt_id


def stop_verdict(turn: list[HookEvent], stops: list[HookEvent]) -> str | None:
    """The hook's recorded outcome for the turn's latest Stop, or None when there is none yet.

    Verdicts pair with Stops by order, so they must be as many as the Stops: a
    missing verdict (hook off, crashed or timed out, Stop not recorded) leaves
    the caller without one. A verdict whose answer text differs from the Stop's
    belongs to another Stop and does not count.
    """
    verdicts = [e for e in turn if e.name == STOP_OUTCOME_EVENT]
    if not stops or len(verdicts) != len(stops):
        return None
    last, verdict = stops[-1].payload, verdicts[-1].payload
    if bool(last.get("stop_hook_active")) != bool(verdict.get("stop_hook_active")):
        return None
    said, seen = last.get("last_assistant_message"), verdict.get("last_assistant_message")
    if said is not None and seen is not None and said != seen:
        return None
    outcome = verdict.get("outcome")
    return outcome if isinstance(outcome, str) else None


def stop_allowed(turn: list[HookEvent], stops: list[HookEvent]) -> bool:
    """Whether the hook recorded "allow" for the turn's latest Stop."""
    return stop_verdict(turn, stops) == OUTCOME_ALLOW


def _is_spawn(event: HookEvent) -> bool:
    if event.name != "PreToolUse" or event.payload.get("tool_name") != AGENT_TOOL:
        return False
    tool_input = event.payload.get("tool_input")
    return isinstance(tool_input, Mapping) and bool(tool_input.get("name") or tool_input.get("team_name"))


def _spawned_names(turn: list[HookEvent]) -> set[str]:
    names: set[str] = set()
    for event in turn:
        if _is_spawn(event):
            names.add(str(event.payload["tool_input"].get("name") or ""))
        elif event.name == "TeammateIdle" and event.payload.get("teammate_name"):
            names.add(str(event.payload["teammate_name"]))
    names.discard("")
    return names


def _teammate_task_ids(turn: list[HookEvent]) -> set[str]:
    ids: set[str] = set()
    for event in turn:
        tasks = event.payload.get("background_tasks")
        if not isinstance(tasks, list):
            continue
        ids.update(
            str(task.get("id")) for task in tasks
            if isinstance(task, Mapping) and task.get("type") == TEAMMATE_TASK_TYPE and task.get("id")
        )
    return ids


def _done_names(turn: list[HookEvent], spawned: set[str]) -> set[str]:
    done: set[str] = set()
    for event in turn:
        if event.name == "TeammateIdle":
            done.add(str(event.payload.get("teammate_name") or ""))
        elif event.name == "SubagentStop" and event.payload.get("agent_type") in spawned:
            done.add(str(event.payload["agent_type"]))
    return done & spawned


def turn_teammate_count(events: Iterable[HookEvent]) -> int:
    return teammate_count(_turn_events(events)[0])


def teammate_count(turn: list[HookEvent]) -> int:
    return max(len(_spawned_names(turn)), len(_teammate_task_ids(turn)))


def _all_teammates_done(turn: list[HookEvent]) -> bool:
    spawned = _spawned_names(turn)
    total = teammate_count(turn)
    return total > 0 and len(_done_names(turn, spawned)) >= total


TEAMMATE_MESSAGE_RE = re.compile(r'<teammate-message teammate_id="([^"]+)"')
LEAD_ID = "team-lead"


def _row_text(row: Mapping[str, Any]) -> str:
    content = row.get("message", {}).get("content") if isinstance(row.get("message"), Mapping) else None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(block.get("text") or "") for block in content
            if isinstance(block, Mapping) and block.get("type") == "text"
        )
    return ""


def lead_answered_teammates(transcript_path: str | None, names: set[str]) -> bool | None:
    """Whether the lead wrote text after the last message of every named teammate.

    Teammates go idle before the lead has read their messages: the lead's Stop
    that precedes the delivery (idle notification rows) is an intermediate
    answer. None when the transcript cannot be read, so hooks alone decide.
    """
    if not transcript_path or not names:
        return None
    try:
        lines = jsonl_lines(Path(transcript_path).read_text(encoding="utf-8"))
    except OSError:
        return None
    last_message: dict[str, int] = {}
    last_text = -1
    for index, line in enumerate(lines):
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, Mapping):
            continue
        text = _row_text(row)
        if row.get("type") == "user":
            for sender in TEAMMATE_MESSAGE_RE.findall(text):
                if sender != LEAD_ID:
                    last_message[sender] = index
        elif row.get("type") == "assistant" and text.strip():
            last_text = index
    if not names <= last_message.keys():
        return False
    return last_text > max(last_message[name] for name in names)


def _build(
    reason: str, turn: list[HookEvent], prompt_id: str | None, stops: list[HookEvent],
    failure: HookEvent | None = None,
) -> Completion:
    last = stops[-1].payload if stops else {}
    anchor = last or (failure.payload if failure else {})
    message = last.get("last_assistant_message")
    return Completion(
        reason=reason, prompt_id=prompt_id,
        last_assistant_message=message if isinstance(message, str) else None,
        session_id=anchor.get("session_id"), transcript_path=anchor.get("transcript_path"),
        stop_hook_active=any(bool(s.payload.get("stop_hook_active")) for s in stops),
        teammate_count=teammate_count(turn), stop_count=len(stops),
        is_error=failure is not None,
        error_text=_failure_text(failure) if failure else "",
    )


def _failure_text(event: HookEvent) -> str:
    for key in ("error_details", "last_assistant_message", "error"):
        value = event.payload.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def decide_completion(
    events: Iterable[HookEvent], *, now_ns: int,
    waits: StopWaits = DEFAULT_WAITS,
    cap_s: float = DEFAULT_CAP_S,
) -> Completion | None:
    """The turn's completion, or None while it is still running.

    `now_ns` is time.monotonic_ns() on the same clock as the recorded stamps.
    Without teammates the last Stop completes the turn at once when it is the
    continuation of a blocked Stop (stop_hook_active) or the Stop hook recorded
    "allow" for it (`stop_allowed`), else once `waits.block_grace_s` passes with no
    further Stop, since a hook may still block it. With
    teammates every one must have a TeammateIdle (or SubagentStop) record, and
    then `waits.team_settle_s` of silence after the last Stop is needed, because the
    lead stops again once per teammate message it consumes; without that
    `waits.quiet_s` applies. `cap_s` from the prompt ends any turn.

    `waits.verdict_wait_s` is set when the finish hook is registered for the turn.
    The last Stop is then not decided by the grace: an "allow" verdict completes it, a "block" verdict
    keeps the turn open for the continuation, and only `waits.verdict_wait_s` of
    silence with no verdict falls back to completing (Completion.verdict_timed_out).
    """
    turn, prompt_id = _turn_events(events)
    if not turn:
        return None
    stops = [e for e in turn if e.name == "Stop"]
    failure = next((e for e in turn if e.name == "StopFailure"), None)
    if failure is not None:
        return _build(REASON_STOP_FAILURE, turn, prompt_id, stops, failure)
    if any(e.name == "SessionEnd" for e in turn) and stops:
        return _build(REASON_SESSION_END, turn, prompt_id, stops)
    if stops:
        reason = _stop_reason(turn, stops[-1], now_ns, waits)
        if reason is not None:
            done = _build(reason, turn, prompt_id, stops)
            if _verdict_missing(turn, stops, waits.verdict_wait_s):
                done = replace(done, verdict_timed_out=True)
            return done
    if now_ns - turn[0].stamp_ns >= cap_s * NS_PER_S:
        return _build(REASON_CAP, turn, prompt_id, stops)
    return None


def _verdict_missing(
    turn: list[HookEvent], stops: list[HookEvent], verdict_wait_s: float | None,
) -> bool:
    """A no-teammate Stop ended by the wait cap although the registered hook never answered."""
    return (
        verdict_wait_s is not None and teammate_count(turn) == 0
        and not stops[-1].payload.get("stop_hook_active")
        and stop_verdict(turn, stops) is None
    )


def last_stop_ns(events: Iterable[HookEvent]) -> int | None:
    """Stamp of the turn's last Stop, or None before any Stop."""
    turn, _ = _turn_events(events)
    stops = [e.stamp_ns for e in turn if e.name == "Stop"]
    return stops[-1] if stops else None


def grace_remaining_s(
    events: Iterable[HookEvent], *, now_ns: int, block_grace_s: float = DEFAULT_BLOCK_GRACE_S,
    verdict_wait_s: float | None = None,
) -> float | None:
    """Seconds until decide_completion can end a no-teammate turn on its own grace.

    None when no timer is running: no Stop yet, the Stop is a continuation
    (it completes at once), or teammates are involved (their own settle rules
    apply). The driver uses it to wake at the expiry instead of at the next
    fixed poll tick.
    """
    turn, _ = _turn_events(events)
    stops = [e for e in turn if e.name == "Stop"]
    if not stops or teammate_count(turn) != 0 or stops[-1].payload.get("stop_hook_active"):
        return None
    verdict = stop_verdict(turn, stops)
    if verdict == OUTCOME_ALLOW:
        return 0.0
    if verdict == OUTCOME_BLOCK:
        return None
    wait_s = block_grace_s if verdict_wait_s is None or verdict is not None else verdict_wait_s
    return max(0.0, wait_s - (now_ns - stops[-1].stamp_ns) / NS_PER_S)


def _stop_reason(
    turn: list[HookEvent], last: HookEvent, now_ns: int, waits: StopWaits,
) -> str | None:
    silent_s = (now_ns - last.stamp_ns) / NS_PER_S
    if teammate_count(turn) == 0:
        verdict = stop_verdict(turn, [e for e in turn if e.name == "Stop"])
        if last.payload.get("stop_hook_active") or verdict == OUTCOME_ALLOW:
            return REASON_STOP
        if verdict == OUTCOME_BLOCK:
            return None
        wait_s = waits.block_grace_s if waits.verdict_wait_s is None or verdict is not None else waits.verdict_wait_s
        return REASON_STOP if silent_s >= wait_s else None
    if _all_teammates_done(turn):
        if silent_s < waits.team_settle_s:
            return None
        answered = lead_answered_teammates(
            last.payload.get("transcript_path"), _spawned_names(turn),
        )
        if answered is False:
            return REASON_QUIET if silent_s >= waits.quiet_s else None
        return REASON_TEAMMATES_IDLE
    return REASON_QUIET if silent_s >= waits.quiet_s else None
