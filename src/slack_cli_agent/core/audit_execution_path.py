"""The request audit row's record of which execution path an engine turn took.

Only turns the interactive transport answered (its result carries the
`interactive` block, including a fallback to -p) get these keys, so the rows
of every bot that has not opted in stay byte-identical.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from .audit_engine_timing import engine_timing_audit_fields
from .audit_warm import warm_audit_fields
from .jsonl import jsonl_lines

#: The block the interactive transport adds to its -p-shaped result JSON.
INTERACTIVE_RAW_KEY = "interactive"
PRINT_PATH = "print"
#: Interactive-block key holding the seconds spent after the last Stop, and its items.
TAIL_KEY = "tail_sec"
TAIL_COMPLETION_WAIT = "completion_wait_sec"
TAIL_EXIT_WAIT = "exit_wait_sec"
TAIL_TERMINATE = "terminate_sec"
#: Top-level key of the engine response's raw: seconds the spawn waited for the session's previous process to exit.
SESSION_GATE_KEY = "session_gate_sec"
TAIL_ITEMS = (TAIL_COMPLETION_WAIT, TAIL_EXIT_WAIT, TAIL_TERMINATE)
#: Key names the interactive block may use for the denied-prompt count.
_DENIAL_KEYS = ("permission_prompts_denied", "permission_denials", "permission_denied_count")


def _block_in_stdout(raw: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The block of a run that failed: raw then holds the stdout, not the parsed result."""
    stdout = raw.get("stdout")
    if not isinstance(stdout, str) or INTERACTIVE_RAW_KEY not in stdout:
        return None
    for line in reversed(jsonl_lines(stdout)):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        block = event.get(INTERACTIVE_RAW_KEY) if isinstance(event, Mapping) else None
        if isinstance(block, Mapping):
            return block
    return None


def interactive_block_of_output(stdout: str) -> Mapping[str, Any] | None:
    """The interactive block of a killed run's stdout, for the timeout response."""
    return _block_in_stdout({"stdout": stdout})


def _interactive_block(raw: Mapping[str, Any]) -> Mapping[str, Any] | None:
    block = raw.get(INTERACTIVE_RAW_KEY)
    return block if isinstance(block, Mapping) else _block_in_stdout(raw)


def engine_tail_sec(raw: Mapping[str, Any]) -> dict[str, float]:
    """The interactive transport's after-last-Stop seconds by item; empty when it reported none."""
    block = _interactive_block(raw)
    tail = block.get(TAIL_KEY) if block is not None else None
    items: dict[str, float] = {}
    for source, keys in ((tail, TAIL_ITEMS), (raw, (SESSION_GATE_KEY,))):
        if isinstance(source, Mapping):
            items.update({
                key: float(value) for key in keys
                if isinstance(value := source.get(key), (int, float)) and not isinstance(value, bool) and value > 0
            })
    return items


def execution_path_fields(interactive_session: bool, raw: Mapping[str, Any]) -> dict[str, Any]:
    """`execution_path` (+ teammates, permission denials, completion reason and incomplete flag when reported).

    Empty unless the engine answered with the interactive block. The
    request flag alone is set on every owner DM turn, opted in or not, so it
    must not add keys.
    """
    del interactive_session
    block = _interactive_block(raw)
    if block is None:
        return {}
    path = block.get("execution_path")
    fields: dict[str, Any] = {"execution_path": path if isinstance(path, str) and path else PRINT_PATH}
    teammates = block.get("teammate_count")
    if isinstance(teammates, int) and not isinstance(teammates, bool):
        fields["interactive_teammates"] = teammates
    for key in _DENIAL_KEYS:
        denied = block.get(key)
        if isinstance(denied, int) and not isinstance(denied, bool):
            fields["interactive_permission_denials"] = denied
            break
    reason = block.get("completion_reason")
    if isinstance(reason, str) and reason:
        fields["interactive_completion_reason"] = reason
    if block.get("incomplete") is True:
        fields["interactive_incomplete"] = True
    fields.update(_cost_row_fields(block))
    return fields


def _cost_row_fields(block: Mapping[str, Any]) -> dict[str, Any]:
    """Whether the cost row was in the transcript at render, the wait for it, and the key a backfill row names."""
    fields: dict[str, Any] = {}
    for source, name in (("cost_row", "interactive_cost_row"), ("prompt_id", "interactive_prompt_id")):
        value = block.get(source)
        if isinstance(value, str) and value:
            fields[name] = value
    waited = block.get("cost_wait_sec")
    if isinstance(waited, (int, float)) and not isinstance(waited, bool):
        fields["interactive_cost_wait_sec"] = float(waited)
    return fields


def execution_audit_fields(interactive_session: bool, raw: Mapping[str, Any]) -> dict[str, Any]:
    """The request row's engine-start keys: the execution path and the early-process outcome."""
    return {
        **execution_path_fields(interactive_session, raw), **warm_audit_fields(raw), **engine_timing_audit_fields(raw),
    }
