"""PreToolUse Bash guard: refuse in-turn polling loops that sleep while waiting.

The instructions already say "do not poll a long external job with a sleep
loop inside the turn; check once and hand it to WATCH". A reminder does not
stop that, so this guard denies the call itself.

Behaviour
- Deny a foreground Bash command that sleeps inside a loop: a shell
  ``while``/``until``/``for`` loop whose body runs ``sleep``, or Python
  ``time.sleep``/``sleep`` inside a ``for``/``while`` loop.
- Exempt ``run_in_background`` calls and commands detached with ``nohup`` --
  they do not hold the turn open.
- Deny a foreground ``gh pr checks --watch`` or ``gh run watch``: they block
  until CI finishes, so the reason points to ``gh pr merge --auto`` instead.
- A single ``sleep N`` with no loop is left alone, and so is a short counted
  loop (fewer than POLL_MIN_ITER iterations), which is a retry with backoff.
- A loop inside a heredoc that ``cat``/``tee`` only writes to a file is not
  run by the command, so it is ignored.

Never fails the tool call on its own error.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path

try:
    from slack_cli_agent.guard import hookkit
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "sleep_poll_guard"

SHELL_WAIT_LOOP = re.compile(r"\b(while|until)\b[^\n]*?(;|\n)\s*do\b.*?\bsleep\s+\d", re.DOTALL)
SHELL_SEQ_LOOP = re.compile(r"\bfor\b[^\n]*\$\(seq\s+(?:\d+\s+)?(\d+)\)[^\n]*?(;|\n)\s*do\b.*?\bsleep\s+\d", re.DOTALL)
PY_SLEEP = re.compile(r"\b(time\.)?sleep\s*\(")
PY_WHILE = re.compile(r"(^|[\s;:])while\b", re.MULTILINE)
PY_RANGE = re.compile(r"\bfor\s+\w+\s+in\s+range\(\s*(?:\d+\s*,\s*)?(\d+)")
#: A short counted loop with a sleep is a retry with backoff, not a wait.
POLL_MIN_ITER = 20
#: Commands that only write a heredoc body to a file: the loop inside is
#: not run by this command.
FILE_WRITERS = frozenset({"cat", "tee"})
DETACHED = re.compile(r"\bnohup\b")
#: Quoted text that is only printed or stored, never run.
INERT_QUOTED = re.compile(r"""(?:-m|--message|echo|printf)\s+(?:'[^']*'|"[^"]*")""")
_GH = r"\bgh(?:\s+(?:-R|--repo)\s+\S+)?\s+"
CI_WATCH = re.compile(
    _GH + r"pr\s+checks\b[^;&|\n]*\s--watch(?!=false)\b(?![^;&|\n]*\s--help\b)"
    r"|" + _GH + r"run\s+watch\b(?![^;&|\n]*\s--help\b)"
)
SHELL_BACKGROUND = re.compile(r"&\s*$")

REASON = (
    "[대기 루프 차단] 턴 안에서 sleep 루프로 다른 작업이 끝나기를 기다리는 명령은 막는다. "
    "기다리는 동안 요청 처리 시간이 그대로 늘어난다. 지금 상태를 한 번만 조회해 답에 쓰고, "
    "끝난 뒤 확인할 일은 답 끝에 WATCH 로 넘긴다. 정말 오래 돌릴 작업이면 run_in_background 로 띄운다."
)

CI_WATCH_REASON = (
    "[CI 대기 차단] 턴 안에서 gh pr checks --watch, gh run watch 로 CI 가 끝나기를 기다리지 않는다. "
    "기다리는 동안 요청 처리 시간이 그대로 늘어난다. 머지할 PR 이면 "
    "gh pr merge <번호> --auto 에 지시된 머지 방식 옵션을 붙여 자동 머지를 걸고 바로 돌아온다. "
    "체크 상태는 gh pr checks <번호> 로 한 번만 조회하고, 머지 확인은 답 끝의 WATCH 로 넘긴다."
)


def is_ci_watch(command: str) -> bool:
    command = INERT_QUOTED.sub("", hookkit.strip_heredocs(command, _runs_heredoc))
    for match in CI_WATCH.finditer(command):
        rest = command[match.end():].split("\n", 1)[0]
        if not SHELL_BACKGROUND.search(rest.split(";", 1)[0].split("&&", 1)[0]):
            return True
    return False


def _runs_heredoc(head: Sequence[str]) -> bool:
    return not any(os.path.basename(word) in FILE_WRITERS for word in head)


def is_sleep_poll(command: str) -> bool:
    if DETACHED.search(command):
        return False
    command = hookkit.strip_heredocs(command, _runs_heredoc)
    if SHELL_WAIT_LOOP.search(command):
        return True
    for match in SHELL_SEQ_LOOP.finditer(command):
        if int(match.group(1)) >= POLL_MIN_ITER:
            return True
    if not PY_SLEEP.search(command):
        return False
    if PY_WHILE.search(command):
        return True
    return any(int(n) >= POLL_MIN_ITER for n in PY_RANGE.findall(command))


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name != "Bash":
        return None
    tool_input = call.tool_input
    if tool_input.get("run_in_background"):
        return None
    command = str(tool_input.get("command", ""))
    if is_ci_watch(command):
        return hookkit.GuardResult(deny=CI_WATCH_REASON)
    if not is_sleep_poll(command):
        return None
    return hookkit.GuardResult(deny=REASON)


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
