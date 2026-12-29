"""PreToolUse Bash rewrite: zsh runs an unmatched glob and a command kept in a variable the way bash does.

zsh's default ``nomatch`` option aborts a command whose unquoted glob matches
nothing ("no matches found") before the command runs, even for arguments
that are not file names such as ``grep --include=*.py``. bash passes the
pattern through as a literal word. Telling the model to quote or add a
``(N)`` qualifier does not stop it, so this guard prepends ``setopt
nonomatch`` to a command that has an unquoted glob character.

nonomatch keeps every argument the model wrote (unlike ``nullglob``, which
would turn ``cat *.yaml`` into a read from stdin), so the command runs and
reports its own result.

zsh also does not split an unquoted variable into words, so ``B="python3 x.py";
$B run`` looks for a program named ``python3 x.py``. The guard prepends
``setopt shwordsplit`` when the command runs such a variable. Quoted variables
and arrays keep their words.

Behaviour
- Rewrite a Bash command that has an unquoted ``*``, ``?`` or ``[...]``
  outside heredoc bodies; the prefix is a no-op outside zsh.
- Rewrite a Bash command that assigns a quoted value with a space to a
  variable and has that variable, unquoted, where a program name goes.
- Leave out an option the command already sets itself.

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
SPLIT_PREFIX = 'if [ -n "$ZSH_VERSION" ]; then setopt shwordsplit; fi; '
ALREADY_SET = re.compile(r"nonomatch|no_nomatch|nullglob|null_glob|\(N\)", re.IGNORECASE)
SPLIT_ALREADY_SET = re.compile(r"sh_?word_?split|\$\{=", re.IGNORECASE)
MULTIWORD_ASSIGNMENT = re.compile(
    r"""(?:^|[\s;&|({])(?P<name>[A-Za-z_]\w*)=(?:"[^"\n]*[ ][^"\n]*"|'[^'\n]*[ ][^'\n]*')(?=[\s;&|)]|$)""")
VARIABLE_AS_PROGRAM = re.compile(
    r"""(?:^|[;&|({\n]|\b(?:do|then|else|if|while|until|time)\s|!\s)[ \t]*(?:timeout\s+\d+[smh]?\s+)?"""
    r"""\$(?:(?P<bare>[A-Za-z_]\w*)|\{(?P<braced>[A-Za-z_]\w*)\})(?=[\s;&|)]|$)""")
BRACKET_CLASS = re.compile(r"\[[^\]\s]+\]")

NOTE = (
    "[글롭 보정] 따옴표 없는 글롭이 일치 파일이 없을 때 zsh 가 명령을 실행하기 전에 "
    "\"no matches found\" 로 중단하지 않도록 nonomatch 를 앞에 붙였다. 일치하지 않은 패턴은 "
    "그대로 인자가 되므로, 파일 존재가 불확실하면 find 나 rg --files -g 로 찾고 빈 결과를 분기한다."
)
SPLIT_NOTE = (
    "[변수 명령 보정] zsh 는 따옴표 없는 변수를 단어로 나누지 않아 명령과 인자를 담은 변수를 "
    "실행하면 실패한다. bash 처럼 나누도록 shwordsplit 을 앞에 붙였다. 공백이 든 값을 "
    "인자 하나로 넘길 때는 \"$변수\" 로 감싼다."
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


def runs_multiword_variable(command: str) -> bool:
    command = hookkit.strip_heredocs(command)
    assigned = {found["name"] for found in MULTIWORD_ASSIGNMENT.finditer(command)}
    return bool(assigned) and any(
        (found["bare"] or found["braced"]) in assigned for found in VARIABLE_AS_PROGRAM.finditer(command))


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name != "Bash":
        return None
    tool_input = call.tool_input
    command = str(tool_input.get("command", ""))
    fixes: list[tuple[str, str, str]] = []
    if not ALREADY_SET.search(command) and has_unquoted_glob(command):
        fixes.append(("unquoted_glob", PREFIX, NOTE))
    if not SPLIT_ALREADY_SET.search(command) and runs_multiword_variable(command):
        fixes.append(("multiword_variable", SPLIT_PREFIX, SPLIT_NOTE))
    if not fixes:
        return None
    rules, prefixes, notes = zip(*fixes, strict=True)
    return hookkit.GuardResult(
        context="\n".join(notes),
        updated_input={**tool_input, "command": "".join(prefixes) + command},
        rule_id="+".join(rules),
        match=command[:200],
    )


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
