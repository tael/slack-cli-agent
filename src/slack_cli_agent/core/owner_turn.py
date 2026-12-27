"""Whether the engine turn running a command belongs to the owner.

The worker puts OWNER_TURN_ENV in the engine child's env, equal to TURN_ID,
only for an owner turn that is not delegated. A Bash command cannot forge it
past the PreToolUse guard: the hook reads the engine process env, not
assignments written inside the command. Outside a turn (no turn markers in
the env, a person at a terminal) the command is allowed, unless a process
ancestor is the engine CLI: `env -i` clears the env but not the ancestry.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Mapping
from pathlib import PurePath

from ..reliability.restart import OWNER_TURN_ENV, PROFILE_EDIT_TURN_ENV, TURN_ID_ENV

#: Stamped into every engine child env, so it marks "inside a turn" even when
#: TURN_ID was unset by the command.
_ENGINE_CHILD_ENV = "BOT_PROFILE"

NOT_OWNER_TURN = "오너 턴에서만 쓸 수 있는 명령이다"


_MAX_DEPTH = 32


def _ps_parent(pid: int) -> tuple[int, str] | None:
    try:
        out = subprocess.run(
            ["ps", "-o", "ppid=,command=", "-p", str(pid)],
            capture_output=True, text=True, timeout=3, check=False,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    head, _, command = out.partition(" ")
    command = command.strip()
    return (int(head), command) if head.isdigit() and command else None


def _is_engine_cli(command: str) -> bool:
    """True for `claude ...` or `node .../claude ...` (first two words)."""
    words = command.split()[:2]
    return any(PurePath(word).name == "claude" for word in words)


def engine_ancestor(parent_of: Callable[[int], tuple[int, str] | None] = _ps_parent) -> bool:
    """Whether the engine CLI is an ancestor of this process.

    A command cannot drop this the way it drops env markers. Escaping needs a
    double fork that reparents to init.
    """
    pid = os.getppid()
    for _ in range(_MAX_DEPTH):
        if pid <= 1:
            return False
        found = parent_of(pid)
        if found is None:
            return False
        pid, command = found[0], found[1]
        if _is_engine_cli(command):
            return True
    return False


def inside_turn(env: Mapping[str, str], ancestor: Callable[[], bool] | None = None) -> bool:
    if env.get(TURN_ID_ENV, "").strip() or env.get(_ENGINE_CHILD_ENV, "").strip():
        return True
    return (ancestor or engine_ancestor)()


def is_owner_turn(env: Mapping[str, str]) -> bool:
    turn = env.get(TURN_ID_ENV, "").strip()
    return bool(turn) and env.get(OWNER_TURN_ENV, "") == turn


def may_edit_profile(env: Mapping[str, str]) -> bool:
    """An owner turn, or a delegated turn the worker marked for a listed bot."""
    turn = env.get(TURN_ID_ENV, "").strip()
    return is_owner_turn(env) or (bool(turn) and env.get(PROFILE_EDIT_TURN_ENV, "") == turn)


def profile_edit_refusal(env: Mapping[str, str], ancestor: Callable[[], bool] | None = None) -> str | None:
    return None if may_edit_profile(env) else owner_turn_refusal(env, ancestor)


def owner_turn_refusal(env: Mapping[str, str], ancestor: Callable[[], bool] | None = None) -> str | None:
    if is_owner_turn(env) or not inside_turn(env, ancestor):
        return None
    return NOT_OWNER_TURN
