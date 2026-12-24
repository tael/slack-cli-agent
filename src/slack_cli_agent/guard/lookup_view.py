"""The command line as the write patterns should read it.

The patterns that spot a write match raw text, so ``grep '>' f`` or
``cat restart.py`` looked like one. In commands that cannot run or write what
their arguments say, those arguments are blanked before the patterns run.
Redirects stay. Anything not recognised is left as written.
"""

from __future__ import annotations

import os
import re
import shlex

from slack_cli_agent.guard import hookkit

#: No option of these writes a file or runs another program; ``rg`` is checked separately.
_READERS = frozenset({"cat", "head", "tail", "wc", "ls", "grep", "egrep", "fgrep", "rg", "cut", "jq", "tr"})
_RG_RUNS = ("--pre", "--hostname-bin")
_SED_FLAGS = frozenset({"-n", "-E", "-r"})
_SED_SCRIPT = re.compile(r"\d+(?:,(?:\d+|\$))?p|s/(?:\\.|[^/\\])*/(?:\\.|[^/\\])*/[gIip0-9]*")

_GH_NOUNS = frozenset({"pr", "issue", "run"})
_GH_READS = frozenset({"list", "view", "checks"})
_GIT_READS = frozenset({"log", "show", "grep", "status", "ls-files", "ls-tree", "rev-parse", "diff"})
#: git accepts any unambiguous prefix of a long option.
_GIT_RUNS_OR_WRITES = ("--open-files-in-pager", "--output", "--ext-diff")

_SQLITE_FLAGS = frozenset({
    "-readonly", "-header", "-noheader", "-json", "-csv", "-column", "-line", "-list", "-box", "-table",
    "-markdown",
})
_SQL_UNSAFE = re.compile(r"writefile|load_extension|fts3_tokenizer|\bedit\s*\(|[;$\n]", re.IGNORECASE)

_FIND_TESTS = frozenset({
    "-maxdepth", "-mindepth", "-name", "-iname", "-path", "-type", "-newer", "-mtime", "-mmin", "-size",
    "-print", "-not", "-o", "-a", "-and", "-or", "-prune",
})
_FIND_EXEC_HEADS = frozenset({"cat", "head", "tail", "wc", "grep", "ls"})

#: A command line naming one of these may run text another command prints.
_RUNS_TEXT = frozenset({
    "sh", "bash", "zsh", "dash", "ksh", "eval", "xargs", "source", ".", "ssh", "parallel", "sudo", "env",
    "command", "nohup", "nice", "timeout",
})
_KEYWORDS = frozenset({"if", "then", "else", "elif", "do", "while", "until", "!", "{", "time"})
_QUOTED = re.compile(r"""(\\.)|'[^']*'|"(?:\\.|[^"\\])*\"""", re.DOTALL)
_SUBSTITUTION_IN_QUOTES = re.compile(r"\$\(|`")
#: ``$'...'`` outside any quotes; its escapes end a string where the segment splitter does not.
_ANSI_QUOTE = re.compile(r"""\\.|'[^']*'|"(?:\\.|[^"\\])*"|(\$')""", re.DOTALL)


def _blank_quotes(text: str) -> str:
    return _QUOTED.sub(lambda m: m.group(1) or "''", text)


def _words(segment: str) -> tuple[list[str], list[str]]:
    """(leading shell keywords, the remaining words); no words when quotes do not balance."""
    try:
        words = shlex.split(segment, posix=True)
    except ValueError:
        return [], []
    lead = 0
    while lead < len(words) and words[lead] in _KEYWORDS:
        lead += 1
    return words[:lead], words[lead:]


def _git_reads(args: list[str]) -> bool:
    if args[:1] == ["-C"]:
        args = args[2:]
    if not args or args[0] not in _GIT_READS:
        return False
    for arg in args[1:]:
        name = arg.split("=", 1)[0]
        if len(name) > 3 and any(option.startswith(name) for option in _GIT_RUNS_OR_WRITES):
            return False
        if arg.startswith("-") and not arg.startswith("--") and "O" in arg:
            return False
    return True


def _sed_reads(args: list[str]) -> bool:
    while args and args[0] in _SED_FLAGS:
        args = args[1:]
    if not args or not _SED_SCRIPT.fullmatch(args[0]):
        return False
    return not any(arg.startswith("-") for arg in args[1:])


def _sqlite_reads(args: list[str]) -> bool:
    flags = [arg for arg in args if arg.startswith("-")]
    rest = [arg for arg in args if not arg.startswith("-")]
    if not set(flags) <= _SQLITE_FLAGS or len(rest) != 2:
        return False
    database, sql = rest
    read_only = "-readonly" in flags or (database.startswith("file:") and "?mode=ro" in database)
    return read_only and sql.lstrip().lower().startswith("select") and not _SQL_UNSAFE.search(sql)


def _find_reads(args: list[str]) -> bool:
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if arg in ("-exec", "-execdir"):
            if index >= len(args) or args[index] not in _FIND_EXEC_HEADS:
                return False
            while index < len(args) and args[index] not in (";", "+"):
                index += 1
            index += 1
        elif arg.startswith("-") and arg not in _FIND_TESTS:
            return False
    return True


def _view(segment: str) -> str:
    """`segment` as the write patterns should read it."""
    lead, words = _words(segment)
    if not words:
        return segment
    head, args = words[0], words[1:]
    blanked = _blank_quotes(segment)
    redirects = [word for word in blanked.split() if ">" in word]
    bare = " ".join([*lead, head, *redirects])
    # A redirect with its target as the next word cannot be rebuilt from the words alone.
    if any(word.endswith((">", ">&")) for word in redirects):
        return segment
    if head == "rg" and any(arg.startswith(_RG_RUNS) for arg in args):
        return segment
    if head in _READERS:
        return bare
    if head == "sed" and _sed_reads(args):
        return bare
    if head == "sqlite3" and _sqlite_reads(args):
        return bare
    if head == "find" and _find_reads(args):
        return bare
    if head == "gh" and len(args) > 1 and args[0] in _GH_NOUNS and args[1] in _GH_READS:
        return blanked
    if head == "git" and _git_reads(args):
        return blanked
    return segment


def lookup_view(command: str) -> str:
    """`command` with the arguments of read-only commands blanked; `command` itself when in doubt."""
    if "<<" in command or any(m.group(1) for m in _ANSI_QUOTE.finditer(command)):
        return command
    quoted = (m.group(0) for m in _QUOTED.finditer(command) if m.group(0).startswith('"'))
    if any(_SUBSTITUTION_IN_QUOTES.search(text) for text in quoted):
        return command
    segments = hookkit.split_segments(command)
    for segment in segments:
        _, words = _words(segment)
        if words and (words[0].startswith("$") or os.path.basename(words[0]) in _RUNS_TEXT):
            return command
    out: list[str] = []
    position = 0
    for segment in segments:
        start = command.index(segment, position)
        out += [command[position:start], _view(segment)]
        position = start + len(segment)
    out.append(command[position:])
    return "".join(out)
