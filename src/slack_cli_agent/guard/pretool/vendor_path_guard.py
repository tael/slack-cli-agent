"""PreToolUse guard: deny a lookup aimed inside vendored dependency code.

A virtualenv (`venv/lib/python3.14/site-packages/...`) and `node_modules`
hold third-party code the bot never owns. A search that wanders in there
reads a vendored file instead of the project's own source: the answer comes
from a copy nobody maintains here, and one directory can hold tens of
thousands of files, so the turn is spent reading them.

Denied: a Grep or Glob call, or an Edit/Write-style call, whose target path
has a vendored directory segment (`venv`, `.venv`, `site-packages`,
`dist-packages`, `node_modules`, `.tox`), and a Bash command that reads what
is inside such a path. Naming the directory is not reading it, so the Bash
deny asks what the command does with the path:

- it walks the tree (`grep -r`, `rg`, `find`, `fd`, `tree`, `ls -R`, `du`
  without `-s`), or
- a glob in the word expands to a listing of it (`cat <venv>/lib/*`), or
- it copies the tree in bulk (`cp -r`, `tar`, `rsync`), or
- the command walks the tree while the shell already sits inside one
  (`cd <site-packages> && rg x`): the search root is the vendored directory
  itself, which `_vendor_below` cannot see from the root it is handed. A walk
  whose every root is named and lies elsewhere (`cd <site-packages> && grep
  -rn x <repo>/src`) does not read the directory and passes.

Everything else passes, including a tool this guard does not know. Shell
keywords, wrappers and leading assignments are stripped before the tool is
read (`for v in <venv>; do ls "$v"; done`, `if [ -d <venv> ]`, `FOO=1 ls`,
`command`, `time`, `sudo`), so wrapping a call does not change the verdict in
either direction. A path that appears only in a stripped assignment
(`UV_PROJECT_ENVIRONMENT=<repo>/.venv uv run`) names an environment to use.

Also allowed:

- a pattern word that merely mentions a vendored name (`... | grep -v .venv/`):
  the first plain argument of grep/rg is text to match, not a path. A
  `grep` fed by a pipe is a stdin filter and names no path at all.
- the interpreter and tools a virtualenv exists for -- anything under its
  `bin/` or `Scripts/` (`.venv/bin/python -m pytest`,
  `source .venv/bin/activate`).
- a macOS clone (`cp -Rc <repo>/node_modules .`): it shares the blocks of the
  original, so it takes seconds and is the fast way to equip a new worktree.
  Elsewhere `cp -c` copies every byte and stays denied.
- creating and removing the environment (`uv venv`, `python -m venv`,
  `rm -rf <venv>`) and asking about it without opening it (`ln -s`,
  `readlink`, `stat`, `test -d`).
- an argument that *excludes* the path (`--exclude-dir`, `--glob=!`, ...),
  so narrowing a scan is never what gets blocked.
- every call on a turn whose env sets `VENDOR_PATH_GUARD` to 0/false/off.
- a recursive `rg` while `RIPGREP_CONFIG_PATH` names an existing file and the
  command does not pass `--no-config`: guard/ripgreprc already skips every
  vendored name.

One named file is not denied, whichever tool opens it: `cat`, `head`, a
`Read`, and a `grep`/`sed -n` all pass, `grep -r` included when every target is
a file. A turn is spent on a
directory, not on one file, and denying `grep <file>` while `cat <file>`
passes only moves the call. `ls -d <dir>/name*` passes too: it prints names
only, fewer than `ls <dir>`. So does `ls` through a glob that names one
directory (`ls .venv/lib/*/site-packages`).

A walk of named packages (`grep -rn x node_modules/expo/ios`) passes while
they hold at most MAX_PACKAGE_ENTRIES files and directories together, and so
does a glob that names a few files of one (`cat node_modules/expo/ios/*.h`): what
costs a turn is the whole dependency folder, and an SDK's behaviour is often
only written in its source. `rg` without `--no-config` and the Grep and Glob
tools stay denied there, because guard/ripgreprc drops every vendored path
and they would report no match for text that exists.

A `sh -c '...'` body is scanned as its own command, so quoting the walk does
not hide it. Two values are carried between the segments of one command
line, so the segment that walks the tree sees its path: the words an `echo`
or `printf` pipes into `xargs` become arguments of the command `xargs` runs,
and a plain assignment (`V=<site-packages>`, `export V=...`) is substituted
for `$V`, `${V}` and `"$V"` in later segments. A value that needs the shell
to compute it (`$(...)`, another unresolved variable) stays unknown, and the
verdict is the one the segment would get without it.

Rewritten, not denied: a recursive `grep` over a tree with a vendored
directory and no exclusion that names one; `--exclude-dir=.git` alone does
not count. The guard inserts `--exclude-dir=<name>` for every vendored name
right after `grep` and lets the call run, so the search the model meant still
happens without the vendored copies. Only this check reads a third directory
level (`build/<checkout>/node_modules`).

A `find` over such a tree is rewritten the same way: a prune group
(`( -name venv -o ... ) -prune -false -o`, parentheses escaped) goes right after the start
directories, so the walk never enters a vendored directory and the rest of
the expression is evaluated as written. A `find` with `-delete` or `-depth`
is still denied: `-prune` does nothing under a depth-first walk.

Runs for every tool (matcher ``*``), not just Bash: `Read`, `Grep` and
`Glob` reach a vendored path without a shell.

Shell lines are split by guard/hookkit, so a heredoc body is not a command
and a path after ``cd`` is resolved against the directory ``cd`` moved to.
Never fails the tool call -- every path here ends in exit 0. A denial is communicated through the
PreToolUse JSON on stdout.
"""

from __future__ import annotations

import fnmatch
import glob
import os
import pwd
import re
import sys
from dataclasses import replace
from itertools import islice
from pathlib import Path
from typing import Any

try:
    from slack_cli_agent.guard import hookkit
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "vendor_path_guard"

#: Directory names that hold code installed from elsewhere.
VENDOR_SEGMENTS = (
    "site-packages",
    "dist-packages",
    "node_modules",
    "venv",
    ".venv",
    ".tox",
    "site-python",
)

#: Subdirectories of a vendored tree that are there to be run, not read.
RUNNABLE_SEGMENTS = ("bin", "Scripts")

#: Start of the denial reason. The denied call's tool_result carries this
#: text, so a later guard or replay can tell which guard spoke.
MARKER = "[의존성 사본 경로]"

REASON = (
    MARKER + " {where} 는 설치된 라이브러리 폴더다. 그 안을 훑는 호출이라 막았다. "
    "우리 코드가 아니고 파일이 수만 개라 턴을 다 쓴다. "
    "대신 저장소의 소스와 설정에서 찾는다. 패키지 버전이 궁금하면 `importlib.metadata` 로 묻는다. "
    "패키지 코드가 어디 있는지 모르면 `python -c 'import 패키지; print(패키지.__file__)'` 로 묻는다. "
    "편집 가능 설치면 저장소 경로가 나오고, 거기서 찾으면 된다. "
    "막는 것 : `Grep`·`Glob` 도구와 `grep`·`rg`·`find`·`fd`·`tree`·`ls -R` 로 폴더 안을 훑는 호출, "
    "`*` 로 여러 건의 내용을 펼치는 호출, `cp -r`·`tar`·`rsync` 같은 대량 복사, "
    "그 폴더 안에서 `cd` 한 뒤 도는 재귀 탐색. "
    "패키지 하나의 코드를 봐야 하면 `grep -rn 패턴 <폴더>/패키지이름` 이나 `find <폴더>/패키지이름` 으로 짚는다. "
    "작은 패키지는 막지 않고, 큰 패키지는 그 아래 폴더까지 짚으면 된다. "
    "`rg`·`Grep`·`Glob` 은 설정이 이 폴더를 빼서 있는 것도 0건으로 나오므로 패키지를 짚어도 막는다. "
    "막지 않는 것 : 가상환경 실행 파일(`bin/`, `Scripts/`) 실행, `ln -s` 로 링크 걸기, "
    "`readlink`·`stat`·`test`, 경로를 짚는 `ls`·`cat`·`head`·`tail`·`wc`·`file`·`du -s`, "
    "`ls -d <폴더>/이름*` 처럼 마지막 칸의 이름만 뽑는 조회, "
    "`Read`·`grep`·`sed -n` 으로 파일을 지정해 읽기(`grep -r` 도 대상이 파일이면 된다), 환경변수로 경로 지정, "
    "`uv venv`·`rm -rf` 로 만들고 지우기, 맥에서 `cp -Rc` 로 복제하기. "
    "같은 명령을 루프·조건문으로 감싸도 판정은 같다."
)

#: Arguments whose value is an exclusion, not a target.
EXCLUDE_OPTS = (
    "--exclude-dir", "--exclude", "--exclude-from", "-g", "--glob", "--ignore",
    "--ignore-file", "-path", "-ipath", "-wholename", "-not", "!", "-E",
)

#: Token prefixes that start an exclusion in one word (`--exclude-dir=x`).
EXCLUDE_PREFIXES = ("--exclude", "--glob=!", "-g!", "--ignore", "-prune")

#: Tools that walk a tree with no recursion flag.
ALWAYS_RECURSIVE = frozenset({"rg", "ag", "find", "fd", "fdfind", "tree", "du"})

#: Shell keywords and wrappers that may lead a segment before the real tool.
#: `hookkit` splits on `;`, `&&`, `|` and parentheses only, so without this the
#: keyword itself is read as the tool and every known tool looks unknown.
LEADING_WORDS = frozenset({
    "if", "then", "elif", "else", "fi", "do", "done", "while", "until", "for", "in", "case", "esac",
    "!", "{", "}", "time", "command", "env", "sudo", "nohup", "exec", "builtin", "eval",
})

#: Tools that read a whole tree at once. Walking tools are judged by
#: `_is_recursive` instead, and one named file is not a turn (`Read` and `cat`
#: already pass), so only the bulk copiers are listed.
READING_TOOLS = frozenset({"cp", "scp", "rsync", "tar", "zip", "ditto"})

#: Tools that only change directory: a glob in the argument
#: (`cd <venv>/lib/python3.*/site-packages`) opens no file.
DIRECTORY_TOOLS = frozenset({"cd", "pushd"})

#: Characters that make the shell expand one word into a directory listing.
GLOB_CHARS = "*?[{"

#: Tools that search file contents.
SEARCH_TOOLS = frozenset({"grep", "egrep", "fgrep", "rg", "ag"})

#: The most files a glob may name and still count as naming files.
MAX_NAMED_FILES = 20

#: Directories whose children are packages, one directory each.
PACKAGE_HOLDERS = frozenset({"site-packages", "dist-packages", "node_modules", "site-python"})

#: The most files and directories the packages named in one walk may hold.
#: Nearly every package is under it; the largest frameworks are not.
MAX_PACKAGE_ENTRIES = 2000

#: How many child directories get their own children read.
MAX_SUBDIRS = 1000

#: How many grandchild directories are listed when a third level is read.
MAX_DEEP_DIRS = 100

#: Home subdirectories macOS guards with a permission dialog: listing one from
#: a hook stops the turn until someone clicks.
PROTECTED_HOME_DIRS = ("Desktop", "Documents", "Downloads", "Pictures", "Movies", "Music", "Library", ".Trash")

RECURSIVE_REASON = (
    MARKER + " {root} 아래에 의존성 트리({found})가 있는데 제외 인자 없이 재귀 탐색을 한다. "
    "결과에 설치된 패키지 사본이 섞여 턴을 쓴다. 제외 인자를 붙여 다시 부른다. "
    "예: `grep -rn 패턴 {root} --exclude-dir=venv --exclude-dir=.venv "
    "--exclude-dir=site-packages --exclude-dir=node_modules`, "
    "`rg 패턴 {root} --glob='!**/site-packages/**' --glob='!**/venv/**'`."
)

#: Tool input keys that name a path.
PATH_KEYS = ("file_path", "notebook_path", "path", "file", "directory")


def _segments(path: str) -> list[str]:
    cleaned = path.strip().strip("'\"")
    cleaned = cleaned.replace("${HOME}", "~").replace("$HOME", "~")
    return [seg for seg in cleaned.replace("\\", "/").split("/") if seg not in ("", ".")]


def _vendored_at(path: str) -> tuple[str, int] | None:
    """The vendored segment and its index in the path, or None."""
    segments = _segments(path)
    for index, segment in enumerate(segments):
        if segment not in VENDOR_SEGMENTS:
            continue
        rest = segments[index + 1:]
        if rest and rest[0] in RUNNABLE_SEGMENTS:
            return None
        return segment, index
    return None


def vendored(path: str) -> str | None:
    """The vendored directory this path sits in, or None.

    A path that continues into the vendored tree's `bin/`/`Scripts/` is not
    reported: that is the environment being used, not read.
    """
    found = _vendored_at(path)
    return found[0] if found else None


def _vendored_exists(path: str, index: int, cwd: str | None) -> bool:
    """Whether the path up to and including the vendored segment is on disk.

    The parent alone is not enough: a search pattern like `/venv/` has `/` as
    its parent, which always exists.
    """
    cleaned = path.strip().strip("'\"")
    cleaned = cleaned.replace("${HOME}", "~").replace("$HOME", "~")
    joined = "/".join(_segments(path)[:index + 1])
    if cleaned.replace("\\", "/").startswith("/"):
        joined = "/" + joined
    elif cleaned.startswith("~"):
        joined = os.path.expanduser(joined)
    resolved = hookkit.resolve(joined, cwd)
    if resolved is None:
        return False
    try:
        return os.path.exists(resolved)
    except OSError:
        return False


def _looks_like_path(token: str) -> bool:
    if token.startswith("-"):
        return False
    return "/" in token


def _segments_of(command: str, cwd: str | None) -> list[hookkit.Segment]:
    return hookkit.command_segments(command, cwd if cwd is not None else os.getcwd())


#: Search tools whose first plain argument is a pattern, not a path.
PATTERN_TOOLS = frozenset({"grep", "egrep", "fgrep", "rg", "ag"})

#: Options of those tools that take the next word as a value.
VALUE_OPTS = frozenset({
    "-A", "-B", "-C", "-m", "--max-count", "--include", "--exclude", "--exclude-dir",
    "--color", "--colour", "-g", "--glob", "-t", "--type", "-T", "--type-not",
})

#: Options of those tools whose value is a file to read settings from.
FILE_OPTS = frozenset({"-f", "--file", "--exclude-from", "--ignore-file"})

#: Tools whose arguments are text to print, not paths to open.
TEXT_TOOLS = frozenset({"echo", "printf"})


def _sed_script_words(words: list[str]) -> set[int]:
    """Indexes of the sed script words. A script such as
    ``1a\\ export X=<repo>/.venv`` is text to insert, not a path to read."""
    marked: set[int] = set()
    for index in range(1, len(words)):
        if words[index - 1] in ("-e", "--expression") or words[index].startswith("--expression="):
            marked.add(index)
    if marked or any(word in ("-f", "--file") or word.startswith("--file=") for word in words[1:]):
        return marked
    for index, word in enumerate(words[1:], start=1):
        # BSD sed takes the backup suffix of -i as its own word: `sed -i '' ...`
        if word.startswith("-") or (word == "" and words[index - 1] == "-i"):
            continue
        marked.add(index)
        break
    return marked


def _pattern_words(tool: str, words: list[str]) -> set[int]:
    """Indexes of the words that are search patterns or text. A pattern such
    as `.venv/` is text to match, and naming a vendored directory in it is not
    a read of that directory. The same holds for a sed script and for what
    `echo` and `printf` print, unless a glob in it makes the shell list files."""
    if tool == "sed":
        return _sed_script_words(words)
    if tool in TEXT_TOOLS:
        return {i for i, word in enumerate(words[1:], start=1) if not any(c in word for c in "*?[")}
    if tool not in PATTERN_TOOLS:
        return set()
    marked: set[int] = set()
    explicit = False
    for index in range(1, len(words)):
        if words[index - 1] in ("-e", "--regexp"):
            marked.add(index)
            explicit = True
    if explicit:
        return marked
    for index, word in enumerate(words[1:], start=1):
        if word.startswith("-") or words[index - 1] in VALUE_OPTS:
            continue
        marked.add(index)
        break
    return marked


def _summarizes(args: list[str]) -> bool:
    return "--summarize" in args or any(re.fullmatch(r"-[A-Za-z]*s[A-Za-z]*", a) for a in args)


_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _tool_words(words: tuple[str, ...]) -> list[str]:
    """The segment's words from the real tool on. Shell keywords, wrappers and
    leading ``NAME=value`` assignments are dropped: a path that only appears in
    a dropped word (``UV_PROJECT_ENVIRONMENT=<repo>/.venv uv run``) is not read."""
    index = 0
    while index < len(words) and (words[index] in LEADING_WORDS or _ASSIGNMENT.match(words[index])):
        index += 1
    return list(words[index:])


_VAR_REF = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")

#: xargs options that take the next word as their value.
XARGS_VALUE_OPTS = frozenset({"-I", "-n", "-P", "-L", "-d", "-E", "-s", "-a", "-J", "-R", "-S"})


def _expand_vars(word: str, known: dict[str, str]) -> str:
    return _VAR_REF.sub(lambda m: known.get(m.group(1) or m.group(2), m.group(0)), word)


def _assigned_values(words: tuple[str, ...]) -> dict[str, str | None] | None:
    """NAME -> value for an assignment-only segment (``export`` allowed), None
    as a value when it needs the shell to compute it, None when the segment is
    anything else."""
    body = list(words[1:]) if words and words[0] == "export" else list(words)
    if not body or not all(_ASSIGNMENT.match(word) for word in body):
        return None
    pairs = [word.split("=", 1) for word in body]
    return {name: (None if "$" in value or "`" in value else value) for name, value in pairs}


def _xargs_command(words: tuple[str, ...], piped: list[str] | None) -> tuple[str, ...] | None:
    """The command `xargs` runs, with the piped words as its arguments, or
    None when this segment is not xargs. Without piped words the command is
    returned as typed."""
    if not words or os.path.basename(words[0]) != "xargs":
        return None
    index, replstr = 1, ""
    while index < len(words) and words[index].startswith("-") and words[index] != "--":
        word = words[index]
        if word == "-I" and index + 1 < len(words):
            replstr = words[index + 1]
        elif word.startswith("-I") and len(word) > 2:
            replstr = word[2:]
        index += 2 if word in XARGS_VALUE_OPTS else 1
    command = list(words[index + 1:] if index < len(words) and words[index] == "--" else words[index:])
    if not command or piped is None:
        return tuple(command) if command else None
    if replstr and any(replstr in word for word in command):
        return tuple(
            part for word in command
            for part in ([word.replace(replstr, item) for item in piped] if replstr in word else [word])
        )
    return tuple(command + piped)


def _is_pipe(between: str) -> bool:
    return "|" in between.replace("||", "")


def _flow_segments(command: str, cwd: str | None) -> list[hookkit.Segment]:
    """The command's segments with assigned variables substituted and every
    `xargs` replaced by the command it runs, fed by the `echo`/`printf` piped
    into it."""
    flowed: list[hookkit.Segment] = []
    known: dict[str, str] = {}
    previous: tuple[str, ...] = ()
    position = 0
    for segment in _segments_of(command, cwd):
        start = command.find(segment.text, position)
        piped = start >= 0 and _is_pipe(command[position:start])
        position = start + len(segment.text) if start >= 0 else position
        words = tuple(_expand_vars(word, known) for word in segment.words)
        for name, value in (_assigned_values(words) or {}).items():
            if value is None:
                known.pop(name, None)
            else:
                known[name] = value
        text_tool = bool(previous) and os.path.basename(previous[0]) in TEXT_TOOLS
        fed = [w for w in previous[1:] if not w.startswith("-")] if piped and text_tool else None
        carried = _xargs_command(words, fed)
        flowed.append(replace(segment, words=carried if carried is not None else words))
        previous = words
    return flowed


def _lists_names_only(tool: str, args: list[str], token: str) -> bool:
    """`ls -d` with a glob in the last component only: it prints matched names,
    no more than the plain `ls` of the directory that already passes."""
    if tool != "ls" or _is_recursive(tool, args):
        return False
    if not any(re.fullmatch(r"-[A-Za-z0-9]*d[A-Za-z0-9]*", arg) for arg in args):
        return False
    parent, _, last = token.rstrip("/").rpartition("/")
    return "**" not in last and not any(char in parent for char in GLOB_CHARS)


def _clones(tool: str, args: list[str]) -> bool:
    return tool == "cp" and sys.platform == "darwin" and any(re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", a) for a in args)


def _reads_inside(tool: str, args: list[str], token: str) -> bool:
    """Whether this command reads what is inside the vendored path it names."""
    if tool in DIRECTORY_TOOLS:
        return False
    if any(char in token for char in GLOB_CHARS):
        return not _lists_names_only(tool, args, token)
    if tool == "du":
        return not _summarizes(args)
    if _is_recursive(tool, args):
        return True
    return tool in READING_TOOLS and not _clones(tool, args)


_REDIRECT = re.compile(r"(?:\d*|&)[<>]")


def _walk_roots(tool: str, words: list[str]) -> list[str]:
    """The words a walking tool starts from; empty when it falls back to the
    working directory."""
    patterns = _pattern_words(tool, words)
    roots: list[str] = []
    previous = ""
    for index, word in enumerate(words[1:], start=1):
        before, previous = previous, word
        if _REDIRECT.match(word) or re.fullmatch(r"(?:\d*|&)[<>]+", before):
            continue
        if tool == "find" and word not in FIND_LEADING and word.startswith(("-", "(", "\\(", "!")):
            break
        if word.startswith("-") or index in patterns or before in VALUE_OPTS or before in FILE_OPTS:
            continue
        roots.append(word)
    return roots


def _walks_elsewhere(tool: str, words: list[str], cwd: str) -> bool:
    """Whether the walk names its roots and all of them are outside vendored
    code. A root that only the shell can compute counts as inside."""
    if not _is_recursive(tool, words[1:]):
        return False
    roots = [hookkit.resolve(word, cwd) for word in _walk_roots(tool, words)]
    return bool(roots) and all(root is not None and not vendored(root) for root in roots)


def _matches(path: str, limit: int) -> list[str]:
    """What the glob names, at most ``limit + 1`` entries."""
    return list(islice(glob.iglob(path), limit + 1))


def _names_files(word: str, cwd: str | None) -> bool:
    """Whether ``word`` names only existing files: one path, or a glob in a
    directory component below the vendored directory that matches a few."""
    path = hookkit.resolve(word, cwd)
    if path is None:
        return False
    first = next((i for i, char in enumerate(path) if char in GLOB_CHARS), None)
    if first is None:
        return os.path.isfile(path)
    if "**" in path or any(c in os.path.basename(path) for c in GLOB_CHARS) or not vendored(path[:first]):
        return False
    found = _matches(path, MAX_NAMED_FILES)
    return 0 < len(found) <= MAX_NAMED_FILES and all(os.path.isfile(name) for name in found)


def _searches_files_only(tool: str, words: list[str], cwd: str | None) -> bool:
    """A content search whose every target is a file: ``-r`` walks nothing."""
    if tool not in SEARCH_TOOLS:
        return False
    targets = _walk_roots(tool, words)
    return bool(targets) and all(_names_files(target, cwd) for target in targets)


def _names_package(path: str) -> bool:
    """Whether the path goes into one package of a vendored directory. A scope
    (`node_modules/@expo`) is a folder of packages, not a package."""
    segments = path.split("/")
    last = max((i for i, segment in enumerate(segments) if segment in PACKAGE_HOLDERS), default=-1)
    package = [segment for segment in segments[last + 1:][:2] if not segment.startswith("@")]
    return last >= 0 and "**" not in path and bool(package) and package[0][0] not in GLOB_CHARS


def _walks_small_packages(tool: str, words: list[str], cwd: str | None) -> bool:
    """Whether the vendored roots of this walk are named packages that hold at
    most MAX_PACKAGE_ENTRIES together, and at least one of them exists."""
    if not _is_recursive(tool, words[1:]) or (tool == "rg" and "--no-config" not in words):
        return False
    seen = entries = 0
    for word in _walk_roots(tool, words) or ["."]:
        root = hookkit.resolve(word, cwd)
        if root is not None and not vendored(root):
            continue
        found = _matches(root, MAX_NAMED_FILES) if root is not None and _names_package(root) else None
        if found is None or len(found) > MAX_NAMED_FILES:
            return False
        seen += len(found)
        for path in found:
            for _directory, subdirs, files in os.walk(path):
                entries += len(subdirs) + len(files)
                if entries > MAX_PACKAGE_ENTRIES:
                    return False
    return seen > 0


def _opens_few(tool: str, args: list[str], token: str, cwd: str | None) -> bool:
    """Whether a glob in the word expands to a few files of one package, or to
    the one directory that `ls` lists."""
    path = hookkit.resolve(token, cwd)
    if path is None or "**" in path or tool in READING_TOOLS or _is_recursive(tool, args):
        return False
    found = _matches(path, MAX_NAMED_FILES)
    if _names_package(path) and 0 < len(found) <= MAX_NAMED_FILES and all(map(os.path.isfile, found)):
        return True
    return tool == "ls" and len(found) == 1 and not any(char in os.path.basename(path) for char in GLOB_CHARS)


def bash_hit(command: str, cwd: str | None = None) -> str | None:
    """The vendored directory a Bash command reads inside, or None.

    Naming the directory is not enough: the command has to walk it, expand a
    glob in it, copy it in bulk, or be one of READING_TOOLS. ``cwd`` is the
    session directory, the hook's own when not given.
    """
    for inner in hookkit.inner_shell_cmds(hookkit.strip_heredocs(command)):
        quoted = bash_hit(inner, cwd)
        if quoted:
            return quoted
    for segment in _flow_segments(command, cwd):
        words = _tool_words(segment.words)
        if not words:
            continue
        tool = os.path.basename(words[0])
        args = words[1:]
        if _searches_files_only(tool, words, segment.cwd) or _walks_small_packages(tool, words, segment.cwd):
            continue
        if _reads_inside(tool, args, "") and segment.cwd:
            inside = vendored(segment.cwd)
            if inside and not _walks_elsewhere(tool, words, segment.cwd):
                return inside
        patterns = _pattern_words(tool, words)
        previous = ""
        for index, token in enumerate(words):
            skip = previous in EXCLUDE_OPTS or index in patterns
            previous = token
            if skip or token.startswith(("--exclude", "--glob=!", "-g!", "--ignore")):
                continue
            for piece in re.split(r"[=:,]", token):
                if not _looks_like_path(piece):
                    continue
                found = _vendored_at(piece)
                if found and _vendored_exists(piece, found[1], segment.cwd) \
                        and _reads_inside(tool, args, piece) \
                        and not _opens_few(tool, args, piece, segment.cwd):
                    return found[0]
    return None


def _is_recursive(tool: str, args: list[str]) -> bool:
    if tool in ALWAYS_RECURSIVE:
        return True
    if tool in ("grep", "egrep", "fgrep"):
        return any(
            arg == "--recursive" or arg == "--dereference-recursive"
            or (re.fullmatch(r"-[A-Za-z]+", arg) is not None and ("r" in arg or "R" in arg))
            for arg in args
        )
    if tool == "ls":
        return any(re.fullmatch(r"-[A-Za-z]+", arg) is not None and "R" in arg for arg in args)
    return False


def _excludes_vendor(args: list[str]) -> bool:
    """Whether a grep exclusion names a vendored directory. Excluding only
    ``.git`` still walks every installed package."""
    for index, token in enumerate(args):
        if not token.startswith("--exclude"):
            continue
        option, equals, value = token.partition("=")
        if not equals:
            value = args[index + 1] if index + 1 < len(args) else ""
        if option == "--exclude-from":
            return True
        patterns = (piece.strip("'\"{}") for piece in value.split(","))
        if any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns for name in VENDOR_SEGMENTS):
            return True
    return False


def _has_exclusion(tokens: list[str], *, fd_style: bool) -> bool:
    for token in tokens:
        if token == "-E" and not fd_style:
            continue
        if token in EXCLUDE_OPTS or token.startswith(EXCLUDE_PREFIXES):
            return True
    return False


#: The account's real home. HOME can point elsewhere (a Codex profile sets it
#: to a private config directory), but the permission dialogs guard this one.
ACCOUNT_HOME = os.path.normpath(pwd.getpwuid(os.getuid()).pw_dir)


def _not_listable(root: str) -> bool:
    """Roots this guard never lists: the disk and its top-level directories
    (/net and /home wait on the automounter), the account home, and the home
    directories macOS guards. A scan that broad is scan_guard's to judge."""
    path = os.path.normpath(os.path.abspath(root))
    if path.startswith("/System/Volumes/Data/"):
        path = path[len("/System/Volumes/Data"):]
    if len(Path(path).parts) <= 2 or path == "/System/Volumes/Data":
        return True
    if path == ACCOUNT_HOME:
        return True
    for name in PROTECTED_HOME_DIRS:
        guarded = f"{ACCOUNT_HOME}/{name}"
        if path == guarded or path.startswith(guarded + "/"):
            return True
    return False


def _vendor_below(root: str, *, third_level: bool = False) -> str | None:
    """A vendored directory one or two levels under root, or None.

    Reads root's children and, for the first MAX_SUBDIRS of them, their
    children. ``third_level`` also reads the first MAX_DEEP_DIRS visible
    grandchildren, where a checkout kept under a build folder has its
    packages. Any OSError counts as nothing found.
    """
    root = os.path.expanduser(root)
    if _not_listable(root):
        return None
    found, subdirs = _scan_level([root], MAX_SUBDIRS)
    if found:
        return found
    found, deeper = _scan_level(subdirs, MAX_DEEP_DIRS if third_level else 0, skip_hidden=True)
    if found:
        return found
    return _scan_level(deeper, 0)[0]


def _scan_level(directories: list[str], limit: int, *, skip_hidden: bool = False) -> tuple[str | None, list[str]]:
    """(vendored directory found, up to ``limit`` subdirectories to read next)."""
    subdirs: list[str] = []
    for directory in directories:
        try:
            with os.scandir(directory) as listing:
                entries = sorted(listing, key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            try:
                if not entry.is_dir():
                    continue
            except OSError:
                continue
            if entry.name in VENDOR_SEGMENTS:
                return entry.path, []
            if len(subdirs) < limit and not (skip_hidden and entry.name.startswith(".")):
                subdirs.append(entry.path)
    return None, subdirs


#: grep spellings the rewrite handles. All accept --exclude-dir (GNU and BSD).
GREP_TOOLS = frozenset({"grep", "egrep", "fgrep"})

#: --exclude-dir flags the rewrite inserts.
GREP_EXCLUDES = " ".join(f"--exclude-dir={name}" for name in VENDOR_SEGMENTS)

#: find prune group the rewrite inserts after the start directories.
FIND_PRUNE = (
    "\\( " + " -o ".join(f"-name {name}" for name in VENDOR_SEGMENTS) + " \\) -prune -false -o"
)

#: find primaries that turn the walk depth-first, where -prune has no effect.
FIND_DEPTH_FIRST = frozenset({"-delete", "-depth", "-d"})

#: find options that may sit between the start directories and the expression.
FIND_LEADING = frozenset({"-H", "-L", "-P", "-E", "-X", "-s", "-x", "-f"})
FIND_GLOBAL_ARG = frozenset({"-maxdepth", "-mindepth"})
FIND_GLOBAL_FLAG = frozenset({"-xdev", "-mount", "-follow", "-noleaf"})

#: One shell word in a segment's text, quotes kept.
_WORD = re.compile(r"""(?:'[^']*'|"[^"]*"|[^\s'"])+""")

REWRITE_NOTE = (
    MARKER + " 재귀 탐색(grep, find)에 의존성 디렉터리 제외 인자({names})를 자동으로 붙여 실행했다. "
    "결과에 설치된 패키지 사본은 없다. 다음부터 재귀 탐색은 `rg` 를 쓴다(의존성 디렉터리를 기본으로 뺀다)."
)


def _find_rewrite(text: str) -> str | None:
    """The find segment with FIND_PRUNE after its start directories, or None
    when the segment cannot be rewritten safely."""
    words = [(m.group(0), m.start(), m.end()) for m in _WORD.finditer(text)]
    if not words or os.path.basename(words[0][0]) not in ("find", "gfind"):
        return None
    index = 1
    while index < len(words) and words[index][0] in FIND_LEADING:
        index += 1
    roots = index
    while index < len(words) and not words[index][0].startswith(("-", "(", "\\(", "!", ")")) \
            and not re.match(r"\d*[<>]", words[index][0]):
        index += 1
    if index == roots:
        return None
    while index < len(words):
        word = words[index][0]
        if word in FIND_GLOBAL_ARG and index + 1 < len(words):
            index += 2
        elif word in FIND_GLOBAL_FLAG:
            index += 1
        else:
            break
    rest = [w for w, _s, _e in words[index:]]
    if any(w in FIND_DEPTH_FIRST for w in rest):
        return None
    expression = [w for w in rest if not re.match(r"\d*[<>]", w)]
    cut = words[index - 1][2]
    insert = " " + FIND_PRUNE + ("" if expression else " -true")
    return text[:cut] + insert + text[cut:]


def _ripgrep_config_active(args: list[str], env: dict[str, str] | None) -> bool:
    """Whether guard/ripgreprc (or any config) applies to this rg call."""
    if "--no-config" in args:
        return False
    source = env if env is not None else os.environ
    config = source.get("RIPGREP_CONFIG_PATH", "")
    return bool(config) and os.path.isfile(config)


def _recursive_segments(
    command: str, cwd: str | None, env: dict[str, str] | None = None,
) -> list[tuple[hookkit.Segment, str, str]]:
    """(segment, searched directory, vendored directory) for every segment
    that walks into a vendored tree with no exclusion."""
    hits: list[tuple[hookkit.Segment, str, str]] = []
    for segment in _segments_of(command, cwd):
        if not segment.words:
            continue
        tool = os.path.basename(segment.words[0])
        args = list(segment.words[1:])
        if not _is_recursive(tool, args) or (tool == "du" and _summarizes(args)):
            continue
        is_grep = tool in GREP_TOOLS
        if _excludes_vendor(args) if is_grep else _has_exclusion(args, fd_style=tool in ("fd", "fdfind")):
            continue
        if tool == "rg" and _ripgrep_config_active(args, env):
            continue
        for arg in args:
            if arg.startswith("-") or not arg:
                continue
            root = hookkit.resolve(arg, segment.cwd)
            found = _vendor_below(root, third_level=is_grep) if root else None
            if found:
                hits.append((segment, arg, found))
                break
    return hits


def grep_rewrite(command: str, cwd: str | None = None, env: dict[str, str] | None = None) -> str | None:
    """The command with vendored directories excluded from every recursive
    grep or find that walks into one, or None when some hit is not a grep or
    find this can rewrite (or nothing hits)."""
    hits = _recursive_segments(command, cwd, env)
    if not hits:
        return None
    new = command
    for segment, _root, _found in hits:
        tool = os.path.basename(segment.words[0])
        text = segment.text.strip()
        if text not in new:
            return None
        if tool in ("find", "gfind"):
            rewritten = _find_rewrite(text)
            if rewritten is None:
                return None
        elif tool in GREP_TOOLS:
            head = re.match(r"(\S*grep)(?=\s)", text)
            if head is None:
                return None
            rewritten = head.group(1) + " " + GREP_EXCLUDES + text[head.end():]
        else:
            return None
        new = new.replace(text, rewritten, 1)
    return new


def recursive_hit(
    command: str, cwd: str | None = None, env: dict[str, str] | None = None,
) -> tuple[str, str] | None:
    """(searched directory, vendored directory under it), or None.

    Only explicit directory arguments are looked at: a bare `rg x` searches
    the working directory, which is the project itself. A relative argument
    is resolved against the directory the command runs in after any ``cd``.
    """
    hits = _recursive_segments(command, cwd, env)
    return (hits[0][1], hits[0][2]) if hits else None


def tool_hit(name: str, tool_input: dict[str, Any], cwd: str | None = None) -> str | None:
    """The vendored directory this tool call targets, or None."""
    if name == "Bash":
        command = tool_input.get("command")
        return bash_hit(command, cwd) if isinstance(command, str) else None
    if name == "Read":
        return None
    for key in PATH_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            hit = vendored(value)
            if hit:
                return hit
    return None


def enabled(env: dict[str, str] | None = None) -> bool:
    raw = (env if env is not None else os.environ).get("VENDOR_PATH_GUARD", "1")
    return raw.strip().lower() not in ("0", "false", "off", "no")


def decide(data: dict[str, Any], env: dict[str, str] | None = None) -> str | None:
    if not enabled(env):
        return None
    name = str(data.get("tool_name") or "")
    tool_input = data.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    cwd = _session_dir(data)
    hit = tool_hit(name, tool_input, cwd)
    if hit:
        return hit
    found = _recursive_for(name, tool_input, cwd, env)
    return found[1] if found else None


def _session_dir(data: dict[str, Any]) -> str | None:
    cwd = data.get("cwd")
    return cwd if isinstance(cwd, str) and cwd else None


def _recursive_for(
    name: str, tool_input: dict[str, Any], cwd: str | None, env: dict[str, str] | None = None,
) -> tuple[str, str] | None:
    command = tool_input.get("command")
    if name != "Bash" or not isinstance(command, str):
        return None
    return recursive_hit(command, cwd, env)


def _window(text: str, needle: str, width: int = 80) -> str:
    """Up to ``width`` characters of ``text`` around the first ``needle``."""
    index = text.find(needle) if needle else -1
    if index < 0:
        return text[:width]
    start = max(0, index - (width - len(needle)) // 2)
    return text[start:start + width]


def _hit_source(name: str, tool_input: dict[str, Any], needle: str) -> str:
    """The input text the vendored name was found in."""
    if name == "Bash":
        return str(tool_input.get("command") or "")
    for key in PATH_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and needle in value:
            return value
    return ""


def deny_detail(data: dict[str, Any], env: dict[str, str] | None = None) -> tuple[str, str, str] | None:
    """(denial text, rule id, matched text) for this call, or None."""
    if not enabled(env):
        return None
    tool_input = data.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    name = str(data.get("tool_name") or "")
    cwd = _session_dir(data)
    hit = tool_hit(name, tool_input, cwd)
    if hit:
        return REASON.format(where=hit), "vendored_path", _window(_hit_source(name, tool_input, hit), hit)
    found = _recursive_for(name, tool_input, cwd, env)
    if found:
        command = str(tool_input.get("command") or "")
        return (
            RECURSIVE_REASON.format(root=found[0], found=found[1]),
            "recursive_into_vendor",
            _window(command, found[0]),
        )
    return None


def deny_reason(data: dict[str, Any], env: dict[str, str] | None = None) -> str | None:
    """The full denial text for this call, or None to let it through."""
    detail = deny_detail(data, env)
    return detail[0] if detail else None


def rewrite_for(data: dict[str, Any], env: dict[str, str] | None = None) -> dict[str, Any] | None:
    """The rewritten Bash input when every vendored hit is a recursive grep
    with no explicit vendored path, or None."""
    if not enabled(env) or str(data.get("tool_name") or "") != "Bash":
        return None
    tool_input = data.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    command = tool_input.get("command")
    if not isinstance(command, str):
        return None
    cwd = _session_dir(data)
    if bash_hit(command, cwd):
        return None
    new = grep_rewrite(command, cwd, env)
    if new is None or new == command:
        return None
    return {**tool_input, "command": new}


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    env = dict(call.env)
    updated = rewrite_for(call.data, env)
    if updated is not None:
        names = ", ".join(VENDOR_SEGMENTS)
        return hookkit.GuardResult(
            context=REWRITE_NOTE.format(names=names), updated_input=updated,
            rule_id="recursive_grep_rewrite", match=str(updated["command"])[:80],
        )
    detail = deny_detail(call.data, env)
    if detail is None:
        return None
    return hookkit.GuardResult(deny=detail[0], rule_id=detail[1], match=detail[2])


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
