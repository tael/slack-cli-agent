"""PreToolUse Bash rewrite: zsh runs an unmatched glob, a command kept in a variable and a function
definition the way bash does, and a command never waits on the engine's open stdin.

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

The shell that runs the command has the user's aliases, and zsh expands them
while parsing, so ``g(){ ...; }`` fails when ``g`` is an alias. zsh parses the
whole command before running any of it, so the guard removes the aliases first
and hands the command to a second ``eval``.

The engine gives a command ``/dev/null`` as stdin, except when the text has a
heredoc or something that looks like an input redirect, even inside quotes
(``python3 -c '... a <= b'``). The command then gets a pipe nobody writes to, and
a program that reads stdin (``cat > /dev/null``) waits until the Bash timeout. The
guard prepends ``exec </dev/null``; heredocs, pipes and redirects still feed
their own programs.

Behaviour
- Rewrite a Bash command that has an unquoted ``*``, ``?`` or ``[...]``
  outside heredoc bodies; the prefix is a no-op outside zsh.
- Rewrite a Bash command that assigns a quoted value with a space to a
  variable and has that variable, unquoted, where a program name goes.
- Rewrite a Bash command that defines a shell function into ``unalias`` of the
  function names followed by ``eval`` of the quoted command.
- Rewrite a Bash command that has ``<`` anywhere so its stdin is ``/dev/null``,
  without a note: the command does what it does without the ``<``.
- Leave out an option the command already sets itself.

Never fails the tool call on its own error.
"""

from __future__ import annotations

import re
import shlex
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
STDIN_PREFIX = "exec </dev/null; "
ALREADY_SET = re.compile(r"nonomatch|no_nomatch|nullglob|null_glob|\(N\)", re.IGNORECASE)
SPLIT_ALREADY_SET = re.compile(r"sh_?word_?split|\$\{=", re.IGNORECASE)
MULTIWORD_ASSIGNMENT = re.compile(
    r"""(?:^|[\s;&|({])(?P<name>[A-Za-z_]\w*)=(?:"[^"\n]*[ ][^"\n]*"|'[^'\n]*[ ][^'\n]*')(?=[\s;&|)]|$)""")
VARIABLE_AS_PROGRAM = re.compile(
    r"""(?:^|[;&|({\n]|\b(?:do|then|else|if|while|until|time)\s|!\s)[ \t]*"""
    r"""(?:timeout\s+\d+[smh]?\s+|env\s+(?:(?:-u\s+\w+|-i|\w+=[^\s;&|]*)\s+)*)*"""
    r"""\$(?:(?P<bare>[A-Za-z_]\w*)|\{(?P<braced>[A-Za-z_]\w*)\})(?=[\s;&|)]|$)""")
FUNCTION_DEFINITION = re.compile(
    r"""(?:^|[;&|({\n]|\b(?:then|do|else)\s)[ \t]*"""
    r"""(?:function[ \t]+(?P<keyword>[A-Za-z_][\w-]*)|(?P<name>[A-Za-z_][\w-]*)[ \t]*\([ \t]*\)\s*[{(])""")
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
ALIAS_NOTE = (
    "[함수 정의 보정] 사용자 셸의 별칭과 함수 이름이 같으면 zsh 가 정의를 해석하지 못한다. "
    "함수 이름의 별칭을 먼저 풀고 명령 전체를 eval 로 실행하도록 바꿨다."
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


def _code_text(command: str) -> str:
    """``command`` without heredoc bodies, quoted text and comments."""
    command = hookkit.strip_heredocs(command)
    kept: list[str] = []
    quote = ""
    escaped = False
    comment = False
    for char in command:
        if comment:
            comment = char != "\n"
            if comment:
                continue
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif quote:
            if char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
        elif char == "#" and (not kept or kept[-1] in " \t\n;&|("):
            comment = True
        else:
            kept.append(char)
    return "".join(kept)


def defined_functions(command: str) -> list[str]:
    found = FUNCTION_DEFINITION.finditer(_code_text(command))
    return sorted({match["keyword"] or match["name"] for match in found})


def _unaliased(names: list[str], command: str) -> str:
    unalias = f'if [ -n "$ZSH_VERSION" ]; then unalias {" ".join(names)} 2>/dev/null; fi; '
    return f"{unalias}eval {shlex.quote(command)}"


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name != "Bash":
        return None
    tool_input = call.tool_input
    command = str(tool_input.get("command", ""))
    fixes: list[tuple[str, str, str]] = []
    if "<" in command and STDIN_PREFIX not in command:
        fixes.append(("open_stdin", STDIN_PREFIX, ""))
    if not ALREADY_SET.search(command) and has_unquoted_glob(command):
        fixes.append(("unquoted_glob", PREFIX, NOTE))
    if not SPLIT_ALREADY_SET.search(command) and runs_multiword_variable(command):
        fixes.append(("multiword_variable", SPLIT_PREFIX, SPLIT_NOTE))
    names = defined_functions(command)
    if not fixes and not names:
        return None
    rules = [rule for rule, _, _ in fixes]
    notes = [note for _, _, note in fixes if note]
    prefixes = [prefix for _, prefix, _ in fixes]
    body = command
    if names:
        rules.append("alias_function")
        notes.append(ALIAS_NOTE)
        body = _unaliased(names, command)
    return hookkit.GuardResult(
        context="\n".join(notes),
        updated_input={**tool_input, "command": "".join(prefixes) + body},
        rule_id="+".join(rules),
        match=command[:200],
    )


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
