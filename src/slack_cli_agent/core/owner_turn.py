"""Whether the engine turn running a command belongs to the owner.

The worker puts OWNER_TURN_ENV in the engine child's env, equal to TURN_ID,
only for an owner turn that is not delegated. A Bash command cannot forge it
past the PreToolUse guard: the hook reads the engine process env, not
assignments written inside the command. Outside a turn (no turn markers in
the env, a person at a terminal) the command is allowed.
"""

from __future__ import annotations

from collections.abc import Mapping

from ..reliability.restart import OWNER_TURN_ENV, TURN_ID_ENV

#: Stamped into every engine child env, so it marks "inside a turn" even when
#: TURN_ID was unset by the command.
_ENGINE_CHILD_ENV = "BOT_PROFILE"

NOT_OWNER_TURN = "오너 턴에서만 쓸 수 있는 명령이다"


def inside_turn(env: Mapping[str, str]) -> bool:
    return bool(env.get(TURN_ID_ENV, "").strip() or env.get(_ENGINE_CHILD_ENV, "").strip())


def is_owner_turn(env: Mapping[str, str]) -> bool:
    turn = env.get(TURN_ID_ENV, "").strip()
    return bool(turn) and env.get(OWNER_TURN_ENV, "") == turn


def owner_turn_refusal(env: Mapping[str, str]) -> str | None:
    if not inside_turn(env) or is_owner_turn(env):
        return None
    return NOT_OWNER_TURN
