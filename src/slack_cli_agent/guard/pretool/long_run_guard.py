"""PreToolUse Bash guard: refuse a foreground command that gives itself more
time than the whole request has, that runs an Xcode UI or unit test, or that
checks every part of a repository at once.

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
- Refuse a foreground ``xcodebuild test``: building, booting the device and
  running the tests takes minutes and nothing in the command says so. A shell
  script the command runs is read for one too.
- Refuse a foreground ``<script> check`` with no part named when the script
  drives several toolchains: it builds and tests each of them in turn. Naming
  one part (``<script> check server``) passes.
- The ``timeout`` argument of the Bash tool is not read: it is set generously
  on commands that end in seconds.

Never fails the tool call on its own error.
"""

from __future__ import annotations

import itertools
import os
import re
import sys
from collections.abc import Sequence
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

DEVICE_TEST_ACTIONS = frozenset({"test", "test-without-building"})
#: Options whose value is a name the project chose, which may be "test".
XCODEBUILD_NAME_OPTIONS = frozenset({
    "-configuration", "-derivedDataPath", "-project", "-resultBundlePath", "-scheme", "-target", "-testPlan",
    "-toolchain", "-workspace",
})
#: ``xcodebuild`` handed to the shell's background.
DETACHED_XCODEBUILD = re.compile(r"\bxcodebuild\b[^\n;|&]*&(?!&)")
#: Words that may stand before the command a segment runs.
COMMAND_PREFIX = re.compile(r"\w+=.*|do|then|else|if|!|env|nice|time|command|exec|g?timeout|-.*|\d+[smhd]?", re.DOTALL)
SHELLS = frozenset({"sh", "bash", "zsh", "source", "."})
SCRIPT_READ_BYTES = 65_536

DEVICE_TEST_REASON = (
    "[긴 전경 실행 차단] xcodebuild test 는 빌드, 기기 준비, 시험을 합쳐 수 분이 걸려 명령 전체를 실행하지 않았다. "
    "스크립트 안에 넣어 실행해도 같다. 전경에서 기다리면 같은 응답의 다른 호출도 함께 멈추고, "
    "요청 처리 상한이 지난 뒤에는 결과를 받아도 도구를 더 쓸 수 없다. "
    "요청에 붙은 백그라운드 명령 블록(watch-out 의 nohup)으로 돌리고 그동안 다른 일을 한다. "
    "남은 확인은 답 마지막 줄의 [[WATCH: 무엇이 어떻게 되면 확인할지]] 로 넘긴다. "
    "시험과 무관한 명령은 따로 떼어 다시 부른다."
)

FULL_CHECK_ACTIONS = frozenset({"check", "ci", "test", "verify"})
FULL_CHECK_TOOLCHAINS = 3
#: Tools that build or test, one group per toolchain, where a command starts.
TOOLCHAIN = re.compile(
    r"(?:^|[;&|(])[ \t]*(?:\w+=\S*[ \t]+)*(?:"
    r"(?P<rust>cargo)|(?P<node>npm|npx|pnpm|yarn)|(?P<python>uvx?|pytest|python3?[ \t]+-m)|"
    r"(?P<apple>xcodebuild|swift)|(?P<jvm>(?:\./)?gradlew|gradle|mvn)|(?P<go>go)|(?P<flutter>flutter)"
    r")[ \t]",
    re.MULTILINE,
)
REDIRECT = re.compile(r"\d*[<>]")

FULL_CHECK_REASON = (
    "[긴 전경 실행 차단] 이 스크립트는 묶음을 지정하지 않으면 저장소의 모든 검사를 차례로 돌려 수 분이 걸리므로 "
    "명령 전체를 실행하지 않았다. 전경에서 기다리다 제한 시간에 걸리면 검사 결과도 남지 않는다. "
    "바꾼 부분의 검사 묶음만 이름을 적어 돌린다. 전부 필요하면 요청에 붙은 "
    "백그라운드 명령 블록(watch-out 의 nohup)으로 돌리고 그동안 다른 일을 한다. "
    "남은 확인은 답 마지막 줄의 [[WATCH: 무엇이 어떻게 되면 확인할지]] 로 넘긴다. "
    "검사와 무관한 명령은 따로 떼어 다시 부른다."
)


def _command_words(words: Sequence[str]) -> list[str]:
    start = 0
    while start < len(words) and COMMAND_PREFIX.fullmatch(words[start]):
        start += 1
    return list(words[start:])


def _runs_device_test(words: Sequence[str]) -> bool:
    if not words or os.path.basename(words[0]) != "xcodebuild":
        return False
    return any(
        word in DEVICE_TEST_ACTIONS and previous not in XCODEBUILD_NAME_OPTIONS
        for previous, word in itertools.pairwise(words)
    )


def _script_text(words: Sequence[str], cwd: str | None) -> str:
    """The shell script ``words`` run, or "" when they run none that can be read."""
    if not words:
        return ""
    if os.path.basename(words[0]) in SHELLS:
        options = [word for word in words[1:] if word.startswith("-")]
        operands = [word for word in words[1:] if not word.startswith("-")]
        if not operands or any(re.fullmatch(r"-[a-z]*[nc][a-z]*", option) for option in options):
            return ""
        script = operands[0]
    elif words[0].endswith(".sh"):
        script = words[0]
    else:
        return ""
    return _read_script(script, cwd)


def _read_script(script: str, cwd: str | None) -> str:
    path = hookkit.resolve(script, cwd)
    if path is None or not os.path.isfile(path):
        return ""
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read(SCRIPT_READ_BYTES)


def is_device_test(command: str, cwd: str | None, read_scripts: bool = True) -> bool:
    """Whether ``command``, or a shell script it runs, runs ``xcodebuild test`` in the foreground."""
    text = DETACHED_XCODEBUILD.sub("", sleep_poll_guard.foreground_text(command.replace("\\\n", " ")))
    for segment in hookkit.command_segments(text, cwd):
        words = _command_words(segment.words)
        if _runs_device_test(words):
            return True
        if read_scripts and is_device_test(_script_text(words, segment.cwd), None, read_scripts=False):
            return True
    return False


def is_full_check(command: str, cwd: str | None) -> bool:
    """Whether ``command`` runs a script's check of every part of a repository in the foreground."""
    for segment in hookkit.command_segments(sleep_poll_guard.foreground_text(command), cwd):
        words = list(itertools.takewhile(lambda word: not REDIRECT.match(word), _command_words(segment.words)))
        if words and os.path.basename(words[0]) in SHELLS:
            words = words[1:]
        if len(words) != 2 or "/" not in words[0] or words[1] not in FULL_CHECK_ACTIONS:
            continue
        text = _read_script(words[0], segment.cwd)
        if len({match.lastgroup for match in TOOLCHAIN.finditer(text)}) >= FULL_CHECK_TOOLCHAINS:
            return True
    return False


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
    command = str(call.tool_input.get("command", ""))
    cwd = call.data.get("cwd")
    cwd = cwd if isinstance(cwd, str) else None
    if is_device_test(command, cwd):
        return hookkit.GuardResult(deny=DEVICE_TEST_REASON, rule_id="device_test")
    if is_full_check(command, cwd):
        return hookkit.GuardResult(deny=FULL_CHECK_REASON, rule_id="full_check")
    declared = declared_seconds(command)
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
