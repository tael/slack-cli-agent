"""PreToolUse Bash guard: refuse in-turn polling loops that sleep while waiting.

The instructions already say "do not poll a long external job with a sleep
loop inside the turn; check once and hand it to WATCH". A reminder does not
stop that, so this guard denies the call itself.

Behaviour
- Deny a foreground Bash command that sleeps inside a loop: a shell
  ``while``/``until``/``for`` loop whose body runs ``sleep``, or Python
  ``time.sleep``/``sleep`` inside a ``for``/``while`` loop.
- Exempt ``run_in_background`` calls and commands detached with ``nohup`` --
  they do not hold the turn open. The counted-loop rule exempts only the
  detached command itself, not a loop that runs before it.
- Deny a counted loop (``seq``, ``{a..b}``, a list of numbers, Python
  ``range``) whose iterations times sleep exceed LONG_SLEEP_SECONDS. A loop
  over items paces its calls and is left alone.
- Deny a foreground ``gh pr checks --watch`` or ``gh run watch``: they block
  until CI finishes, so the reason points to ``gh pr merge --auto`` instead.
- Deny a foreground ``sleep`` of CI_SLEEP_SECONDS or more whose next step
  queries CI (``gh pr checks``, ``gh run list|view``): repeated under the
  single-sleep limit, it is the same wait as ``--watch``. When everything after
  the sleep only reads, the sleep is set to 0 and the command runs instead: a
  denial would lose the steps around it.
- A denied wait that queries CI gets the CI reason whichever rule caught it,
  so the next attempt is not another form of the same wait.
- Deny a foreground single ``sleep N`` (or Python ``time.sleep(N)``) of
  LONG_SLEEP_SECONDS or more, loop or not: it holds the turn open for the
  whole wait. A shorter sleep is left alone, and so is a short counted loop
  (fewer than POLL_MIN_ITER iterations and within the total above), which is
  a retry with backoff.
- Deny a command whose sleeps of COUNTED_SLEEP_SECONDS or more add up to more
  than LONG_SLEEP_SECONDS: ``sleep 26; step; sleep 14`` is the same wait.
- Deny a foreground sleep of COUNTED_SLEEP_SECONDS or more once the caller's
  sleeps in this request would add up to more than SPLIT_WAIT_SECONDS: short
  sleeps spread over calls are the same wait. A worker is judged by its own
  transcript. When everything after the sleep only reads, the sleep is set to 0
  and the command runs instead. A dropped sleep was never slept and is not added.
- Deny a foreground slack-read ``ask``/``wait`` whose ``--wait`` exceeds
  REPLY_WAIT_SECONDS: the sleep is inside the script, out of reach of the
  rules above.
- A ``curl`` with a time limit to an address that never answers runs for the
  whole limit, so every rule above reads it as a sleep of that length.
- A loop inside a heredoc that ``cat``/``tee`` only writes to a file is not
  run by the command, so it is ignored, unless the same command also runs
  that file as a shell script in the foreground. So is a string literal in a heredoc
  that Python runs: it is data, such as the text of a file being patched.

Never fails the tool call on its own error.
"""

from __future__ import annotations

import ast
import os
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

try:
    from slack_cli_agent.guard import hookkit
    from slack_cli_agent.guard.command_writes import bash_writes
    from slack_cli_agent.guard.pretool.worker_wait_cap import worker_transcript
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit
    from slack_cli_agent.guard.command_writes import bash_writes
    from slack_cli_agent.guard.pretool.worker_wait_cap import worker_transcript

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "sleep_poll_guard"
#: One rule id for every CI wait, whichever pattern matched.
CI_WAIT = "ci_wait"

SHELL_WAIT_LOOP = re.compile(r"\b(?:while|until)\b[^\n]*?(?:;|\n)\s*do\b")
SHELL_SEQ_LOOP = re.compile(r"\bfor\b[^\n]*\$\(seq\s+(?:\d+\s+)?(\d+)\)[^\n]*?(?:;|\n)\s*do\b")
#: ``do`` and ``done`` where a command starts, not as a file name or an argument.
LOOP_EDGE = re.compile(r"(?:;|\n|&)\s*(do|done)(?![.\w/-])")
BODY_SLEEP = re.compile(r"\bsleep\s+\d")
PY_SLEEP = re.compile(r"\b(time\.)?sleep\s*\(")
PY_WHILE = re.compile(r"(^|[\s;:])while\b", re.MULTILINE)
PY_RANGE = re.compile(r"\bfor\s+\w+\s+in\s+range\(\s*(?:\d+\s*,\s*)?(\d+)")
#: A shell loop over attempt numbers: the list, then the body up to ``done``.
SHELL_COUNTED_LOOP = re.compile(
    r"\bfor\s+\w+\s+in\s+(\$\(seq(?:\s+\d+){1,3}\)|\{\d+\.\.\d+\}|\d+(?:[ \t]+\d+)*)"
    r"\s*(?:;|\n)\s*do\b(.*?)(?:;|\n|&)\s*done(?![.\w/-])",
    re.DOTALL,
)
#: A command handed to nohup, with its quoted arguments and redirects.
NOHUP_COMMAND = re.compile(r"""\bnohup\s(?:'[^']*'|"[^"]*"|\d?>&\d?|&>|[^'"\n;&|])*""")
#: A short counted loop with a sleep is a retry with backoff, not a wait.
POLL_MIN_ITER = 20
#: Commands that only write a heredoc body to a file: the loop inside is
#: not run by this command.
FILE_WRITERS = frozenset({"cat", "tee"})
#: Stands in for a heredoc body while the lines around it are read.
BODY_MARK = "\0"
HEREDOC_TARGET = re.compile(r"""(?:(?<!\d)>>?\s*|\btee\s+(?:-a\s+)?)["']?([^\s;&|<>"']+)""")
#: Redirects whose ``&`` is not a control operator.
FD_REDIRECT = re.compile(r"\d?>&\d?|&>>?")
#: A script run by a shell or by its own path, with its trailing arguments.
#: ``bash -n`` only checks syntax.
SCRIPT_RUN = re.compile(
    r"""(?:^|[;&|(\n'"]|\b(?:do|then|else)\b)\s*"""
    r"""(?:\w+=\S*\s+|(?:timeout|nice|time|command|exec)\s+(?:-\S+\s+|\d\S*\s+)*)*"""
    r"""(?:(?:\S*/)?(?:(?:ba|z|da)?sh|source|\.)\s+(?:-o\s+\S+\s+|-(?!n\b)\S+\s+)*)?"""
    r"""["']?([^\s;&|<>"'()]+)["']?([^;&|\n]*)(&(?!&))?"""
)
PYTHON_NAME = re.compile(r"python[\d.]*$")
DETACHED = re.compile(r"\bnohup\b")
#: Quoted text that is only printed or stored, never run.
INERT_QUOTED = re.compile(
    r"""(?:-m|--message|--body|--title|--notes|echo|printf)\s+(?:'[^']*'|"(?:\\.|[^"\\])*")""", re.DOTALL)
#: The options and quoted patterns of a search or sed: text to match, never
#: run. Double quotes holding a substitution stay, since the shell runs it.
PATTERN_ARGS = re.compile(
    r"""\b(grep|egrep|fgrep|rg|sed)(?:\s+(?:-[^\s'"]+|'[^']*'|"(?:\\.|[^"\\`$])*"))+""")
_GH = r"\bgh(?:\s+(?:-R|--repo)\s+\S+)?\s+"
CI_WATCH = re.compile(
    _GH + r"pr\s+checks\b[^;&|\n]*\s--watch(?!=false)\b(?![^;&|\n]*\s--help\b)"
    r"|" + _GH + r"run\s+watch\b(?![^;&|\n]*\s--help\b)"
)
CI_QUERY = re.compile(_GH + r"(?:pr\s+checks|run\s+(?:list|view))\b")
SHELL_BACKGROUND = re.compile(r"&\s*$")
#: A single sleep at or above this many seconds is a wait for something
#: else, not a pause between two steps.
LONG_SLEEP_SECONDS = 30
SLEEP_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
SHELL_SLEEP = re.compile(
    r"(?:^|[;&|(){}\n]|\bdo\b|\bthen\b)\s*"
    r"(?:\w+=\S*\s+|(?:timeout|nice|time|command)\s+(?:-\S+\s+|\d\S*\s+)*)*"
    r"sleep\s+(\d+(?:\.\d+)?)([smhd]?)(?![\w.])"
)
#: A shorter sleep is a pause between two steps and is not added up.
COUNTED_SLEEP_SECONDS = 10
#: The most a caller may sleep in one request, over all its calls.
SPLIT_WAIT_SECONDS = 60
DETACHED_SLEEP = re.compile(r"\bsleep\s+[\d.]+[smhd]?\s*&(?!&)")
#: ``curl`` to an address reserved to never answer; it only passes the time.
UNANSWERED_CURL = re.compile(
    r"\bcurl\b(?=[^\n;&|]*\s(?:--max-time|--connect-timeout|-m)[ =]*(\d+))"
    r"(?=[^\n;&|]*\s[\"']?(?:https?://)?(?:10\.255\.255|192\.0\.2|198\.51\.100|203\.0\.113)\.\d)[^\n;&|]*"
)
#: The longest foreground wait for another bot's reply in slack-read.
REPLY_WAIT_SECONDS = 90
REPLY_SCRIPT = re.compile(r"\bslackread\b")
REPLY_WAIT = re.compile(r"(?<!\S)--wait(?:=|[ \t]+)(\d+)")
QUOTED = re.compile(r"""'[^']*'|"(?:\\.|[^"\\])*\"""")
#: A sleep this long right before a CI query waits for CI.
CI_SLEEP_SECONDS = 10
#: The step after a sleep queries CI. Steps that only set up or report
#: (``cd``, ``date``, an assignment, another ``gh`` call) may come between.
CI_QUERY_NEXT = re.compile(
    r"\s*(?:;|&&|\n)\s*"
    r"(?:(?:(?:cd|date|echo|for|gh)\b|\w+=)[^;&\n]*(?:;|&&|\n)\s*(?:do\s+)?)*?"
    r"(?:\w+=\$\()?" + _GH + r"(?:pr\s+checks|run\s+(?:list|view))\b"
)
BACKGROUND_SUBSHELL = re.compile(r"\([^()]*\)[^;&|\n]*&(?!&)")
PY_LONG_SLEEP = re.compile(r"\b(?:time\.)?sleep\s*\(\s*(\d+(?:\.\d+)?)\s*\)")
#: A JavaScript sleep helper takes milliseconds; Python awaits ``asyncio.sleep``.
JS_SLEEP = re.compile(r"\bawait\s+sleep\s*\(\s*(\d+(?:\.\d+)?)\s*\)")
#: Steps that may follow a dropped sleep: they only read.
READ_HEADS = frozenset({
    "cat", "cd", "cut", "date", "df", "echo", "grep", "head", "jq", "ls", "lsof", "pgrep", "ps", "stat", "tail", "wc",
})
GH_READS = frozenset({("pr", "checks"), ("pr", "view"), ("run", "list"), ("run", "view")})
GIT_READS = frozenset({"log", "rev-parse", "status"})

#: Each command named here passes this guard; the unit tests run them through it.
WAIT_ALTERNATIVES = (
    "직접 띄운 설치·빌드(npm ci 등)는 & 와 pgrep 루프로 기다리지 않고 포그라운드로 이어서 실행한다"
    "(npm ci && npm test). 그동안 다른 명령을 함께 돌리려면 같은 셸에서 "
    "npm ci > 로그 2>&1 & p=$!; 다른 명령; wait $p && npm test 로 쓴다. "
    "내가 띄운 서버의 기동은 curl -s --retry 20 --retry-connrefused --retry-delay 1 <URL> 로 확인한다. "
    "화면에 데이터가 나오기를 기다릴 때는 browser 스킬의 wait --text, wait --selector 를 한 번 부른다. "
    "파일이나 서버 데이터는 지금 상태를 한 번만 조회하고 다른 일을 먼저 한다. "
    "턴보다 오래 걸리면 메인은 요청에 붙은 백그라운드 명령 블록(watch-out 의 nohup)에 대기와 다음 단계를 함께 넣고 "
    "답 마지막 줄의 [[WATCH: 무엇이 어떻게 되면 확인할지]] 로 넘긴다. "
    "하위 에이전트는 현재 상태와 남은 단계를 반환에 적고 끝낸다."
)

#: Without this the next call is often the same command with a sleep just under the limit.
NO_SHORTER_SLEEP = (
    "sleep 을 짧게 줄이거나 반복문을 sleep 한 번으로 바꿔 다시 부르지 않는다. "
    "응답하지 않는 주소에 요청을 보내 시간을 보내지도 않는다. 모두 같은 대기다. "
)

REASON = (
    "[대기 루프 차단] 턴 안에서 sleep 루프로 다른 작업이 끝나기를 기다리는 명령은 막는다. "
    "기다리는 동안 요청 처리 시간이 그대로 늘어난다. " + NO_SHORTER_SLEEP + WAIT_ALTERNATIVES
)

LONG_SLEEP_REASON = (
    "[긴 대기 차단] 턴 안에서 sleep 으로 다른 작업이 끝나기를 기다리지 않는다. "
    "한 명령에 여러 sleep 을 나눠 적어도 합계만큼 기다리므로 같은 대기다. "
    "기다리는 동안 요청 처리 시간이 그대로 늘고, Bash 2분 제한을 넘으면 그 시간만 버려진다. " + NO_SHORTER_SLEEP +
    "sleep 을 빼고 지금 상태를 한 번만 조회해 답에 쓰고, 턴을 끝내면서 답 마지막 줄에 "
    "[[WATCH: 무엇이 어떻게 되면 확인할지]] 를 써서 감시로 넘긴다. 날짜를 지정하려면 "
    "[[WATCH@YYYY-MM-DD: ...]] 로 쓴다. 정해진 시각마다 화면을 캡처해야 하면 메인은 "
    "요청에 붙은 백그라운드 명령 블록(watch-out 의 nohup)에 대기와 캡처를 함께 넣고 다른 일을 한다. "
    "도구에 run_in_background 가 있으면 꼭 돌려야 하는 작업은 그것으로 띄운다."
)

SPLIT_WAIT_REASON = (
    f"[나눠 기다리기 차단] 이번 요청에서 sleep 으로 기다린 시간이 이 호출까지 더하면 {SPLIT_WAIT_SECONDS}초를 넘어 "
    "명령 전체를 실행하지 않았다. 짧은 sleep 을 여러 호출로 나눠도 같은 대기라 요청 처리 시간이 그대로 늘어난다. "
    "sleep 을 빼고 지금 상태를 한 번만 조회한다. "
    "하위 에이전트는 결과가 아직 없으면 확인한 상태와 남은 단계를 반환에 적고 끝낸다. "
    "메인은 다른 일을 먼저 하고, 남은 확인은 답 마지막 줄의 [[WATCH: 무엇이 어떻게 되면 확인할지]] 로 넘긴다."
)

CI_WATCH_REASON = (
    "[CI 대기 차단] 턴 안에서 gh pr checks --watch, gh run watch, sleep 루프나 sleep 뒤 CI 조회로 "
    "CI 가 끝나기를 기다리지 않는다. 기다리는 동안 요청 처리 시간이 그대로 늘어난다. 머지할 PR 이면 "
    "gh pr merge <번호> --auto 에 지시된 머지 방식 옵션을 붙여 자동 머지를 걸고 바로 돌아온다. "
    "자동 머지를 이미 걸었으면 CI 를 기다리지 않고 다음 일을 한다. "
    "필수 검사가 없는 저장소는 --auto 가 검사 전에 머지할 수 있으므로 쓰지 않는다. 그 저장소는 메인이 "
    "요청에 붙은 백그라운드 명령 블록(watch-out 의 nohup)에 "
    "sleep 20; gh pr checks <번호> -R <저장소> --watch --fail-fast && gh pr merge <번호> -R <저장소> <머지 방식> "
    "--match-head-commit <SHA> 를 넣어 띄우고, 머지 뒤 할 일은 WATCH 로 넘긴다. "
    "체크 상태는 gh pr checks <번호> 로 sleep 없이 한 번만 조회하고, 끝나지 않았으면 남은 확인과 머지를 "
    "답 마지막 줄의 [[WATCH: 무엇이 어떻게 되면 확인할지]] 로 넘긴다. "
    "하위 에이전트는 체크 상태와 남은 단계를 반환에 적고 끝낸다. "
    "도구에 run_in_background 가 있으면 꼭 돌려야 하는 작업은 그것으로 띄운다."
)

CI_SLEEP_DROPPED = (
    "[CI 대기 생략] CI 조회 앞의 sleep 을 0초로 바꿔 바로 실행했다. 체크가 아직 끝나지 않았거나 없다고 나오면 "
    "이번 턴에 다시 조회하지 않는다. 필수 검사가 있는 저장소는 gh pr merge <번호> --auto 로 자동 머지를 걸고, "
    "남은 확인은 답 마지막 줄의 [[WATCH: 무엇이 어떻게 되면 확인할지]] 로 넘긴다. "
    "하위 에이전트는 체크 상태와 남은 단계를 반환에 적고 끝낸다."
)

SPLIT_SLEEP_DROPPED = (
    "[나눠 기다리기 생략] 이번 요청에서 sleep 으로 기다린 시간이 상한을 넘어 "
    "이 명령의 sleep 을 0초로 바꿔 바로 실행했다. "
    "출력은 지금 상태다. 결과가 아직 없으면 이번 턴에 다시 조회하지 않는다. 메인은 다른 일을 먼저 하고, 남은 확인은 "
    "답 마지막 줄의 [[WATCH: 무엇이 어떻게 되면 확인할지]] 로 넘긴다. "
    "하위 에이전트는 확인한 상태와 남은 단계를 반환에 적고 끝낸다."
)

REPLY_WAIT_REASON = (
    f"[답 대기 차단] 턴 안에서 다른 봇의 답을 {REPLY_WAIT_SECONDS}초 넘게 기다리지 않는다. "
    "기다리는 동안 요청 처리 시간이 그대로 늘어난다. "
    f"--wait 는 {REPLY_WAIT_SECONDS} 이하로 한 번만 쓴다. 이미 전송한 질문은 다시 보내지 않는다. "
    "답이 없으면 지금까지 확인한 것으로 답을 쓰고, 늦은 답은 답 마지막 줄의 "
    "[[WATCH: 무엇이 어떻게 되면 확인할지]] 로 넘겨 thread 명령으로 확인한다."
)


def without_text(command: str) -> str:
    """``command`` without quoted messages and search patterns."""
    return PATTERN_ARGS.sub(r"\1", INERT_QUOTED.sub("", command))


def is_long_reply_wait(command: str) -> bool:
    command = NOHUP_COMMAND.sub("", _run_text(command))
    if not REPLY_SCRIPT.search(command):
        return False
    return any(int(n) > REPLY_WAIT_SECONDS for n in REPLY_WAIT.findall(QUOTED.sub("''", command)))


def is_ci_watch(command: str) -> bool:
    command = without_text(_run_text(command))
    for match in CI_WATCH.finditer(command):
        rest = command[match.end():].split("\n", 1)[0]
        if not SHELL_BACKGROUND.search(rest.split(";", 1)[0].split("&&", 1)[0]):
            return True
    return False


def foreground_text(command: str) -> str:
    """``command`` without printed text, redirects and the parts it detaches."""
    command = NOHUP_COMMAND.sub("", without_text(_run_text(command)))
    return BACKGROUND_SUBSHELL.sub("", FD_REDIRECT.sub("", command))


def is_ci_sleep(command: str) -> bool:
    """Whether ``command`` sleeps in the foreground and then queries CI."""
    command = foreground_text(command)
    return any(
        float(match.group(1)) * SLEEP_UNITS[match.group(2)] >= CI_SLEEP_SECONDS
        and CI_QUERY_NEXT.match(command, match.end())
        for match in SHELL_SLEEP.finditer(command)
    )


def _only_reads(command: str) -> bool:
    if re.search(r"[`<]|\$\(", command) or bash_writes(command):
        return False
    for segment in hookkit.split_segments(command):
        head, *args = hookkit.words(segment) or [""]
        if head == "gh":
            args = args[2:] if args[:1] in (["-R"], ["--repo"]) else args
            if tuple(args[:2]) not in GH_READS:
                return False
        elif head == "git":
            args = args[2:] if args[:1] == ["-C"] else args
            if not args or args[0] not in GIT_READS:
                return False
        elif head not in READ_HEADS:
            return False
    return True


def without_ci_sleep(command: str) -> str | None:
    """``command`` with its sleep before a CI query set to 0, or None when the
    steps after the sleep may write or another wait remains."""
    if "<<" in command or DETACHED.search(command):
        return None
    for match in SHELL_SLEEP.finditer(command):
        if not CI_QUERY_NEXT.match(command, match.end()):
            continue
        rest = command[match.end():]
        if SHELL_BACKGROUND.search(rest) or not _only_reads(rest):
            return None
        changed = command[:match.start(1)] + "0" + rest
        return None if counted_sleep({"command": changed}) or is_long_sleep(changed) else changed
    return None


def rewritten_ci_wait(command: str) -> str | None:
    """What runs in place of ``command`` when only its sleep before a CI query is
    at fault; None when the command is denied or left as it is."""
    if not is_ci_sleep(command) or is_ci_watch(command) or is_sleep_poll(command):
        return None
    return without_ci_sleep(command)


def queries_ci(command: str) -> bool:
    return bool(CI_QUERY.search(without_text(_run_text(command))))


def _runs_heredoc(head: Sequence[str]) -> bool:
    return not any(os.path.basename(word) in FILE_WRITERS for word in head)


def _blank_strings(source: str) -> str:
    """Python ``source`` with every string literal emptied; unchanged if it
    does not parse. The last line is the heredoc delimiter."""
    code, newline, delimiter = source.rstrip("\n").rpartition("\n")
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return source
    # ast columns count UTF-8 bytes.
    data = code.encode("utf-8")
    starts = [0]
    for line in data.split(b"\n"):
        starts.append(starts[-1] + len(line) + 1)
    literals = (
        node for node in ast.walk(tree)
        if isinstance(node, ast.JoinedStr) or (isinstance(node, ast.Constant) and isinstance(node.value, str))
    )
    spans = sorted(
        (starts[node.lineno - 1] + node.col_offset, starts[(node.end_lineno or 1) - 1] + (node.end_col_offset or 0))
        for node in literals
    )
    kept: list[bytes] = []
    position = 0
    for start, end in spans:
        if start < position:
            continue
        kept.extend((data[position:start], b"''"))
        position = end
    kept.append(data[position:])
    return b"".join(kept).decode("utf-8") + newline + delimiter + "\n"


def _run_scripts(command: str) -> frozenset[str]:
    """Base names of what ``command``, without its heredoc bodies, runs in the foreground."""
    command = NOHUP_COMMAND.sub("", FD_REDIRECT.sub("", without_text(command)))
    return frozenset(
        os.path.basename(path) for path, _, background in SCRIPT_RUN.findall(command) if not background
    )


def _written_then_run(command: str) -> list[bool]:
    """For each heredoc, whether ``command`` runs the file it is written to as a shell script."""
    chunks = hookkit.map_heredocs(command, lambda _head, _body: BODY_MARK).split(BODY_MARK)
    scripts = _run_scripts("".join(chunks))
    executed: list[bool] = []
    for chunk in chunks[:-1]:
        line = chunk.rstrip("\n").rpartition("\n")[2]
        names = (os.path.basename(target) for target in HEREDOC_TARGET.findall(line))
        executed.append(any(name in scripts and not name.endswith(".py") for name in names))
    return executed


def _run_text(command: str) -> str:
    """``command`` reduced to what it runs: heredocs only written to a file
    dropped, string literals of Python heredocs emptied, a ``curl`` that only
    waits turned into the ``sleep`` it stands for."""
    executed = iter(_written_then_run(command))

    def transform(head: Sequence[str], body: str) -> str:
        is_run = next(executed, False)
        if not _runs_heredoc(head):
            return body if is_run else ""
        if any(PYTHON_NAME.match(os.path.basename(word)) for word in head):
            return _blank_strings(body)
        return body

    return UNANSWERED_CURL.sub(r"sleep \1 ", hookkit.map_heredocs(command, transform))


def is_long_sleep(command: str) -> bool:
    if DETACHED.search(command):
        return False
    command = without_text(_run_text(command))
    for match in SHELL_SLEEP.finditer(command):
        if float(match.group(1)) * SLEEP_UNITS[match.group(2)] >= LONG_SLEEP_SECONDS:
            return True
    if counted_sleep({"command": command}) > LONG_SLEEP_SECONDS:
        return True
    if any(float(n) >= LONG_SLEEP_SECONDS * 1000 for n in JS_SLEEP.findall(command)):
        return True
    return any(float(n) >= LONG_SLEEP_SECONDS for n in PY_LONG_SLEEP.findall(JS_SLEEP.sub("", command)))


def iterations(spec: str) -> int:
    numbers = [int(n) for n in re.findall(r"\d+", spec)]
    if spec.startswith("{"):
        return abs(numbers[1] - numbers[0]) + 1
    if not spec.startswith("$("):
        return len(numbers)
    first = numbers[0] if len(numbers) > 1 else 1
    step = numbers[1] if len(numbers) == 3 else 1
    return max((numbers[-1] - first) // max(step, 1) + 1, 0)


def _python_loop_waits(command: str) -> list[float]:
    """Worst-case sleep of each ``range`` loop: its own line and the deeper-indented ones."""
    waits = []
    lines = command.split("\n")
    for index, line in enumerate(lines):
        match = PY_RANGE.search(line)
        if not match:
            continue
        indent = len(line) - len(line.lstrip())
        body = [line[match.end():]]
        for following in lines[index + 1:]:
            if following.strip() and len(following) - len(following.lstrip()) <= indent:
                break
            body.append(following)
        pause = sum(float(n) for n in PY_LONG_SLEEP.findall("\n".join(body)))
        waits.append(int(match.group(1)) * pause)
    return waits


def is_long_counted_wait(command: str) -> bool:
    command = without_text(_run_text(command))
    command = NOHUP_COMMAND.sub("", command)
    waits = _python_loop_waits(command)
    for spec, body in SHELL_COUNTED_LOOP.findall(command):
        pause = sum(float(n) * SLEEP_UNITS[unit] for n, unit in SHELL_SLEEP.findall(body))
        waits.append(iterations(spec) * pause)
    return any(wait > LONG_SLEEP_SECONDS for wait in waits)


def _sleeps_in_body(command: str, start: int) -> bool:
    """Whether the shell loop whose body starts at ``start`` sleeps before its own ``done``."""
    depth = 1
    end = len(command)
    for edge in LOOP_EDGE.finditer(command, start):
        depth += 1 if edge.group(1) == "do" else -1
        if depth == 0:
            end = edge.start()
            break
    return BODY_SLEEP.search(command, start, end) is not None


def is_sleep_poll(command: str) -> bool:
    if is_long_counted_wait(command):
        return True
    if DETACHED.search(command):
        return False
    command = _run_text(command)
    if any(_sleeps_in_body(command, match.end()) for match in SHELL_WAIT_LOOP.finditer(command)):
        return True
    for match in SHELL_SEQ_LOOP.finditer(command):
        if int(match.group(1)) >= POLL_MIN_ITER and _sleeps_in_body(command, match.end()):
            return True
    if not PY_SLEEP.search(command):
        return False
    if PY_WHILE.search(command):
        return True
    return any(int(n) >= POLL_MIN_ITER for n in PY_RANGE.findall(command))


def counted_sleep(tool_input: Mapping[str, object]) -> float:
    """Seconds the call holds the turn in sleeps long enough to be a wait."""
    if tool_input.get("run_in_background"):
        return 0
    command = DETACHED_SLEEP.sub("", foreground_text(str(tool_input.get("command", ""))))
    pauses = (float(n) * SLEEP_UNITS[unit] for n, unit in SHELL_SLEEP.findall(command))
    return sum(pause for pause in pauses if pause >= COUNTED_SLEEP_SECONDS)


def without_split_sleep(command: str) -> str | None:
    """``command`` with its one counted sleep set to 0, or None when a step
    after the sleep may write or another wait remains."""
    if "<<" in command or DETACHED.search(command):
        return None
    for match in SHELL_SLEEP.finditer(command):
        if float(match.group(1)) * SLEEP_UNITS[match.group(2)] < COUNTED_SLEEP_SECONDS:
            continue
        rest = command[match.end():]
        if SHELL_BACKGROUND.search(rest) or not _only_reads(rest):
            return None
        changed = command[:match.start(1)] + "0" + rest
        return None if counted_sleep({"command": changed}) else changed
    return None


def is_split_wait(call: hookkit.Call) -> bool:
    """Whether this call takes the caller's sleeps in this request over SPLIT_WAIT_SECONDS.

    A single command is left to the other rules, whatever its own sleeps add up to.
    """
    wanted = counted_sleep(call.tool_input)
    if not wanted:
        return False
    if call.data.get("agent_id"):
        path = worker_transcript(call.data)
        records = hookkit.read_request_records(path) if path else []
    else:
        records = call.records()
    waited = 0.0
    own_id = call.data.get("tool_use_id")
    for response in hookkit.responses_since_prompt(hookkit.request_records(records)):
        for use in response.uses:
            if use.name != "Bash" or use.tool_use_id == own_id or hookkit.is_hook_denied(use.result or ""):
                continue
            # The transcript keeps the command as the model wrote it, not as it ran.
            command = str(use.tool_input.get("command", ""))
            slept = counted_sleep(use.tool_input)
            over = waited > 0 and waited + slept > SPLIT_WAIT_SECONDS
            if rewritten_ci_wait(command) is None and not (over and without_split_sleep(command)):
                waited += slept
    return waited > 0 and waited + wanted > SPLIT_WAIT_SECONDS


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name != "Bash":
        return None
    tool_input = call.tool_input
    if tool_input.get("run_in_background"):
        return None
    command = str(tool_input.get("command", ""))
    if is_ci_watch(command) or is_ci_sleep(command):
        changed = rewritten_ci_wait(command)
        if changed is not None:
            return hookkit.GuardResult(
                updated_input={**tool_input, "command": changed}, context=CI_SLEEP_DROPPED, rule_id="ci_sleep_dropped",
            )
        return hookkit.GuardResult(deny=CI_WATCH_REASON, rule_id=CI_WAIT)
    if is_sleep_poll(command):
        if queries_ci(command):
            return hookkit.GuardResult(deny=CI_WATCH_REASON, rule_id=CI_WAIT)
        return hookkit.GuardResult(deny=REASON, rule_id="wait_loop")
    if is_long_sleep(command):
        return hookkit.GuardResult(deny=LONG_SLEEP_REASON, rule_id="long_sleep")
    if is_split_wait(call):
        changed = without_split_sleep(command)
        if changed is not None:
            return hookkit.GuardResult(
                updated_input={**tool_input, "command": changed}, context=SPLIT_SLEEP_DROPPED,
                rule_id="split_sleep_dropped",
            )
        return hookkit.GuardResult(deny=SPLIT_WAIT_REASON, rule_id="split_wait")
    if is_long_reply_wait(command):
        return hookkit.GuardResult(deny=REPLY_WAIT_REASON, rule_id="reply_wait")
    return None


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
