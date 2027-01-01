"""PreToolUse guard: one Bash call must not eat the whole turn.

The engine propagates the wall-clock time a turn is cut off at as
TURN_DEADLINE (and, when available, the sleep-proof monotonic equivalent as
TURN_DEADLINE_MONO), and this hook denies a Bash call whose own `timeout`
would run past what is left once a wrap-up margin is set aside. When enough
time is left (MIN_CLAMP_SEC) the timeout is clamped to it; otherwise the call
is denied. Either way a Bash call cannot eat a turn that never gets to answer.

A call that overshoots the usable time by no more than OVERSHOOT_GRACE_SEC is
left alone: it only eats into the wrap-up margin, not the answer.

A call with no `timeout` is read as the engine's BASH_DEFAULT_TIMEOUT_MS, or
Claude Code's own default of 120s when that is unset.
`run_in_background` calls do not hold the turn open, so they are exempt.

Runs inside guard/pretool/dispatch; ``<python> <this file>`` runs it alone.
The engine's environment is a deliberately minimal allowlist.

Never fails the tool call -- every path here ends in exit 0. A denial is
communicated through the PreToolUse JSON on stdout, not a nonzero exit.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Mapping
from pathlib import Path

try:
    from slack_cli_agent.guard import hookkit
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "turn_budget"

#: Claude Code's own default Bash timeout when a call doesn't pass one.
DEFAULT_BASH_MS = 120_000

#: Seconds reserved at the end of the turn for the model to read the Bash
#: result and write/send an answer.
DEFAULT_WRAPUP_SEC = 60

#: Below this many seconds left, a clamped timeout is useless; deny instead.
MIN_CLAMP_SEC = 30

#: A Bash call may run this many seconds into the wrap-up margin without a
#: rewrite: the answer still gets WRAPUP - GRACE seconds, which is at least
#: MIN_CLAMP_SEC with the default margin.
OVERSHOOT_GRACE_SEC = 30

#: An Agent call needs at least this many seconds left to be worth starting.
MIN_AGENT_SEC = 120

#: A worker must be done this many seconds before the turn deadline so the
#: parent still has time to read its result and answer.
WORKER_WRAPUP_SEC = 120

#: With this set the claude CLI does not offer run_in_background, so adding
#: it to a call would not make it run in the background.
BG_DISABLED_ENV = "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"


def _remaining_seconds(env: Mapping[str, str], wrapup: int) -> float | None:
    """Seconds left in the turn once wrap-up is set aside, or None when
    neither deadline env var is set (not a bot turn -- a human session)."""
    mono_deadline = env.get("TURN_DEADLINE_MONO")
    if mono_deadline:
        return float(mono_deadline) - time.monotonic() - wrapup
    wall_deadline = env.get("TURN_DEADLINE")
    if wall_deadline:
        return float(wall_deadline) - time.time() - wrapup
    return None


def slept_seconds(env: Mapping[str, str]) -> float:
    """Seconds the machine slept since the engine stamped both deadlines.

    Both are stamped at the same moment and only the wall clock runs during
    sleep, so the gap between the clocks grows by exactly the time slept.
    0 when either is missing or the wall clock was set back.
    """
    try:
        gap = float(env["TURN_DEADLINE"]) - float(env["TURN_DEADLINE_MONO"])
    except (KeyError, ValueError):
        return 0.0
    return max(0.0, time.time() - time.monotonic() - gap)


def default_bash_ms(env: Mapping[str, str]) -> float:
    try:
        return float(env["BASH_DEFAULT_TIMEOUT_MS"])
    except (KeyError, ValueError):
        return DEFAULT_BASH_MS


def background_enabled(env: Mapping[str, str]) -> bool:
    return env.get(BG_DISABLED_ENV, "").strip().lower() not in {"1", "true", "yes", "on"}


def _wrapup(call: hookkit.Call) -> int:
    wrapup = int(call.env.get("TURN_WRAPUP_SEC", str(DEFAULT_WRAPUP_SEC)))
    # Only subagent calls carry agent_id / agent_type in the hook input.
    if call.data.get("agent_id") or call.data.get("agent_type"):
        return max(wrapup, WORKER_WRAPUP_SEC)
    return wrapup


def seconds_left(call: hookkit.Call) -> float | None:
    """Seconds this caller may still use in the turn, or None outside a bot turn."""
    return _remaining_seconds(call.env, _wrapup(call))


def _check_agent(call: hookkit.Call) -> hookkit.GuardResult | None:
    env = call.env
    if call.tool_input.get("run_in_background") and background_enabled(env):
        return None
    remaining = _remaining_seconds(env, _wrapup(call))
    if remaining is None or remaining >= MIN_AGENT_SEC:
        return None
    left = max(int(remaining), 0)
    return hookkit.GuardResult(
        deny=(
            f"이 턴은 답을 마무리할 시간을 빼면 {left}초 남아서 작업자를 새로 시작하지 않는다. "
            f"작업자는 {MIN_AGENT_SEC}초 미만에는 끝내지 못한다. 직접 짧은 조회로 마무리하고, "
            "끝내지 못한 일은 답 끝에 [[CONTINUE]] 또는 [[WATCH]] 한 줄을 붙여 다음 턴으로 넘긴다."
        ),
        rule_id="agent_over_budget",
        match=f"left={left}s",
    )


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name == "Agent":
        return _check_agent(call)
    if call.tool_name != "Bash":
        return None
    env = call.env
    tool_input = call.tool_input
    if tool_input.get("run_in_background"):
        return None
    wrapup = _wrapup(call)
    remaining = _remaining_seconds(env, wrapup)
    if remaining is None:
        return None
    wanted = tool_input.get("timeout")
    wanted_ms = wanted if isinstance(wanted, (int, float)) else default_bash_ms(env)
    if wanted_ms / 1000 <= remaining + OVERSHOOT_GRACE_SEC:
        return None
    left = max(int(remaining), 0)
    if left >= MIN_CLAMP_SEC:
        return hookkit.GuardResult(
            context=(
                f"Bash timeout 을 {int(wanted_ms / 1000)}초에서 {left}초로 줄였다. 이 턴이 마무리 시간을 빼고 "
                f"{left}초만 남아서다. 더 오래 걸릴 일은 run_in_background 로 돌리고 WATCH 로 넘긴다. "
                "시간이 모자라 끝내지 못한 일은 답 끝에 [[CONTINUE]] 한 줄을 붙인다."
            ),
            updated_input={**tool_input, "timeout": left * 1000},
            rule_id="timeout_clamp",
            match=f"left={left}s need={int(wanted_ms / 1000)}s",
        )
    if background_enabled(env):
        return hookkit.GuardResult(
            context=(
                f"Bash 가 이 턴의 남은 {left}초보다 오래 걸릴 수 있어 run_in_background 로 바꿔 돌렸다. "
                "결과는 WATCH 로 넘기고, 끝내지 못한 일은 답 끝에 [[CONTINUE]] 한 줄을 붙인다."
            ),
            updated_input={**tool_input, "run_in_background": True},
            rule_id="timeout_to_background",
            match=f"left={left}s need={int(wanted_ms / 1000)}s",
        )
    return hookkit.GuardResult(
        deny=(
            f"이 턴은 답을 마무리할 시간을 빼면 {left}초 남았다. 이 Bash 는 timeout 이 "
            f"{int(wanted_ms / 1000)}초라 넘는다. {MIN_CLAMP_SEC}초 미만에는 줄여 돌리지 않는다. 지금까지 얻은 "
            "결과로 답을 쓰고, 남은 조회는 run_in_background 로 돌린 뒤 WATCH 로 넘긴다. "
            "시간이 모자라 끝내지 못한 일은 답 끝에 [[CONTINUE]] 한 줄을 붙인다. "
            "입력을 기다릴 수 있는 명령은 < /dev/null 을 붙인다."
        ),
        rule_id="timeout_over_budget",
        match=f"left={left}s need={int(wanted_ms / 1000)}s",
    )


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
