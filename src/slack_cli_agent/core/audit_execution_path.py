"""The request audit row's record of which execution path an engine turn took.

Only turns the interactive transport answered (its result carries the
`interactive` block, including a fallback to -p) get these keys, so the rows
of every bot that has not opted in stay byte-identical.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

#: The block the interactive transport adds to its -p-shaped result JSON.
INTERACTIVE_RAW_KEY = "interactive"
PRINT_PATH = "print"
#: Key names the interactive block may use for the denied-prompt count.
_DENIAL_KEYS = ("permission_prompts_denied", "permission_denials", "permission_denied_count")


def execution_path_fields(interactive_session: bool, raw: Mapping[str, Any]) -> dict[str, Any]:
    """`execution_path` (+ teammates and permission denials when reported).

    Empty unless the engine answered with the interactive block. The
    request flag alone is set on every owner DM turn, opted in or not, so it
    must not add keys.
    """
    del interactive_session
    block = raw.get(INTERACTIVE_RAW_KEY)
    block = block if isinstance(block, Mapping) else None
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
    return fields
