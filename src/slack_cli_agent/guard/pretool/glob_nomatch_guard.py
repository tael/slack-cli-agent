"""PreToolUse Bash rewrite: an unmatched glob must not abort the command in zsh.

zsh's default ``nomatch`` option aborts a command whose unquoted glob matches
nothing ("no matches found") before the command runs, even for arguments
that are not file names such as ``grep --include=*.py``. bash passes the
pattern through as a literal word. Telling the model to quote or add a
``(N)`` qualifier does not stop it, so this guard prepends ``setopt
nonomatch`` to a command that has an unquoted glob character.

nonomatch keeps every argument the model wrote (unlike ``nullglob``, which
would turn ``cat *.yaml`` into a read from stdin), so the command runs and
reports its own result.

Behaviour
- Rewrite a Bash command that has an unquoted ``*``, ``?`` or ``[...]``
  outside heredoc bodies; the prefix is a no-op outside zsh.
- Leave a command alone when it already sets nomatch or nullglob.

Never fails the tool call on its own error.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

try:
    from slack_cli_agent.guard import hookkit
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "glob_nomatch_guard"

PREFIX = 'if [ -n "$ZSH_VERSION" ]; then setopt nonomatch; fi; '
ALREADY_SET = re.compile(r"nonomatch|no_nomatch|nullglob|null_glob|\(N\)", re.IGNORECASE)
BRACKET_CLASS = re.compile(r"\[[^\]\s]+\]")

NOTE = (
    "[글롭 보정] 따옴표 없는 글롭이 일치 파일이 없을 때 zsh 가 명령을 실행하기 전에 "
    "\"no matches found\" 로 중단하지 않도록 nonomatch 를 앞에 붙였다. 일치하지 않은 패턴은 "
    "그대로 인자가 되므로, 파일 존재가 불확실하면 find 나 rg --files -g 로 찾고 빈 결과를 분기한다."
)


def _is_glob_char(command: str, index: int) -> bool:
    char = command[index]
    if char == "?":
        return command[index - 1 : index] != "$"
    if char == "[":
        return BRACKET_CLASS.match(command, index) is not None
    return char == "*"


def has_unquoted_glob(command: str) -> bool:
    command = hookkit.strip_heredocs(command)
    quote = ""
    escaped = False
    for index, char in enumerate(command):
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif quote:
            if char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
        elif _is_glob_char(command, index):
            return True
    return False


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name != "Bash":
        return None
    tool_input = call.tool_input
    command = str(tool_input.get("command", ""))
    if ALREADY_SET.search(command) or not has_unquoted_glob(command):
        return None
    return hookkit.GuardResult(
        context=NOTE,
        updated_input={**tool_input, "command": PREFIX + command},
        rule_id="unquoted_glob",
        match=command[:200],
    )


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
