"""PreToolUse Bash guard: refuse a foreground command that gives itself more
time than the whole request has.

A main call that starts within the time cap runs to its end, however late
that is, and every later call of the response waits for it. ``timeout N``
inside the command is the author's own estimate of the longest run, so a
command whose ``timeout`` passes the cap belongs in the background block.

Behaviour
- Judge only the main of a turn the time cap applies to.
- Read ``timeout N`` where a command starts, also inside a quoted remote or
  nested shell command. An option such as ``--timeout 260`` is not one.
- Multiply N by the iterations of the shell loop it runs in, when the list is
  written out and the runs are not started together with ``&``.
- Ignore N below LONG_RUN_SECONDS: a loop of short checks carries a loose
  ``timeout`` and finishes long before the product.
- The ``timeout`` argument of the Bash tool is not read: it is set generously
  on commands that end in seconds.

Never fails the tool call on its own error.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

try:
    from slack_cli_agent.guard import hookkit
    from slack_cli_agent.guard.delegation import delegation_from_env
    from slack_cli_agent.guard.pretool import agent_cap, sleep_poll_guard
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit
    from slack_cli_agent.guard.delegation import delegation_from_env
    from slack_cli_agent.guard.pretool import agent_cap, sleep_poll_guard

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "long_run_guard"

LONG_RUN_SECONDS = 180

DECLARED = re.compile(
    r"""(?:^|[;&|(){}\n'"]|\b(?:do|then|else)\b)\s*"""
    r"""(?:\w+=(?:"[^"]*"|'[^']*'|[^\s;&|]*)\s+|(?:env|nice|time|command|exec)\s+)*"""
    r"""g?timeout\s+(?:-[ks]\s*\S+\s+|-\S+\s+)*(\d+)([smhd]?)(?=\s)"""
)
LOOP = re.compile(
    r"\bfor\s+\w+\s+in\s+([^;\n]*?)\s*(?:;|\n)\s*do\b(.*?)(?:;|\n|&)\s*done(?![.\w/-])", re.DOTALL,
)
COUNTED_LIST = re.compile(r"\$\(seq(?:\s+\d+){1,3}\)|\{\d+\.\.\d+\}")
#: The shell decides how many words these become.
UNKNOWN_LIST = re.compile(r"[$`*?\[{]")

REASON = (
    "[긴 전경 실행 차단] 명령에 적힌 timeout 이 반복까지 합쳐 최대 {declared}초라 요청 처리 상한 {cap}초를 넘는다. "
    "명령 전체를 실행하지 않았다. 전경에서 기다리면 같은 응답의 다른 호출도 함께 멈추고, 상한이 지난 뒤에는 "
    "결과를 받아도 도구를 더 쓸 수 없다. 요청에 붙은 백그라운드 명령 블록(watch-out 의 nohup)으로 돌리고 "
    "답 마지막 줄의 [[WATCH: 무엇이 어떻게 되면 확인할지]] 로 결과 확인을 넘긴다. "
    "실제로는 짧게 끝나는 명령이면 timeout 을 예상 소요에 맞게 줄이고, 서로 독립인 실행은 동시에 돌려 다시 부른다."
)


def _iterations(items: str) -> int:
    if COUNTED_LIST.fullmatch(items):
        return sleep_poll_guard.iterations(items)
    return 1 if UNKNOWN_LIST.search(items) else len(items.split())


def declared_seconds(command: str) -> int:
    """The longest run ``command`` allows one of its foreground steps, loops included."""
    command = sleep_poll_guard.foreground_text(command)
    loops = [
        (match.start(2), match.end(2), _iterations(match.group(1)))
        for match in LOOP.finditer(command)
        if command[match.end(2)] != "&"
    ]
    longest = 0
    for match in DECLARED.finditer(command):
        seconds = int(match.group(1)) * sleep_poll_guard.SLEEP_UNITS[match.group(2)]
        if seconds < LONG_RUN_SECONDS:
            continue
        for start, end, count in loops:
            if start <= match.start(1) < end:
                seconds *= count
        longest = max(longest, seconds)
    return longest


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name != "Bash" or call.tool_input.get("run_in_background") or call.data.get("agent_id"):
        return None
    if not delegation_from_env(dict(call.env)) or any(call.env.get(name) for name in agent_cap.NESTED_ENVS):
        return None
    declared = declared_seconds(str(call.tool_input.get("command", "")))
    cap = agent_cap.DEEP_CAPS.elapsed_sec
    if declared <= cap:
        return None
    return hookkit.GuardResult(
        deny=REASON.format(declared=declared, cap=cap), rule_id="declared_over_cap", match=f"declared={declared}s",
    )


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
