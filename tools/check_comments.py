"""Comment convention checker. Rules and rationale live in the comment convention section of docs/coding-rules.md."""

from __future__ import annotations

import argparse
import ast
import io
import re
import subprocess
import sys
import tokenize
import unicodedata
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import NamedTuple

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_ROOTS = ("src", "tests", "tools")

DEFAULT_EXTRA_TARGETS = (".gitignore", "pyproject.toml", ".github/workflows", ".beads/hooks")

SKIP_DIRS = frozenset({"__pycache__", ".git", ".venv", "node_modules"})

PATTERNS: dict[str, re.Pattern[str]] = {
    # Hyphens only. A slashed date is a URL path ("/changelog/2024/05/01") and a
    # dotted one is a version ("tzdata 2024.1.15").
    "date": re.compile(r"20\d\d-\d{1,2}-\d{1,2}|\b\d{1,2}월 ?\d{1,2}일"),
    # Only the Korean forms. A bare "HH:MM" is a slice ("text[0:40]"), a ratio
    # ("16:10") or a reported position ("file.py:12:34") far more often than a clock.
    "time": re.compile(r"오전 ?\d|오후 ?\d"),
    # A beads id is short, so "sca-knowledge" and "sca-figurative" are names rather
    # than ids -- both are real strings in src. The review form has to be
    # parenthesised: a bare "P0 review" is ordinary English, and so are "(S3)",
    # "(H264)" and "(A4)" without a review word.
    "ticket": re.compile(
        r"\bsca-[a-z0-9]{2,4}\b"
        r"|\(\s*[A-Z]\d{1,3}\s+(?:review|단계)\s*[).,]"
        r"|\b[A-Z]\d{1,3}\s+(?:\d+\s*단계|단계)\b"
    ),
    # What the convention bans is a line-number citation, not naming the file.
    "srcline": re.compile(r"\bbot\.py:\d+|\bbot_profile\.py:\d+"),
    "measure": re.compile(r"측정|실측|\d[\d,]*\s*(?:건|회|턴|토큰)\b"),
    # Anchored: "# the marker is #####" is prose about a divider, not one.
    "divider": re.compile(r"^#\s*[-=*~#_]{4,}\s*$"),
    "empty": re.compile(r"^#\s*$"),
    # Compatibility jamo, conjoining jamo, the extended blocks, halfwidth forms
    # and the circled letters. Text is NFC-normalised before this runs, so a
    # decomposed syllable pasted from macOS arrives here composed.
    "hangul": re.compile(
        r"[\uac00-\ud7a3\u1100-\u11ff\u3130-\u318f"
        r"\ua960-\ua97f\ud7b0-\ud7ff\uffa0-\uffdc\u3200-\u321e\u3260-\u327f]"
    ),
}

EXEMPT_COMMENT = re.compile(r"^#\s*(?:noqa|type:|pragma|ruff:|mypy:|fmt:|!)")

HASH_COMMENT_SUFFIXES = (".sh", ".bash", ".zsh", ".yml", ".yaml", ".toml", ".cfg", ".ini", ".mk")

# Files whose name is the whole file name. A suffix-only dispatch skips these and
# prints nothing, so a comment in one of them is checked by nobody.
HASH_COMMENT_NAMES = (
    ".gitignore",
    ".dockerignore",
    "ripgreprc",
    ".curlrc",
    "Makefile",
    "makefile",
    "GNUmakefile",
    "hot-files.txt",
)

HASH_COMMENT_DIRS = (".beads/hooks",)

SEMICOLON_COMMENT_SUFFIXES = (".cfg", ".ini")

# TOML takes a comment straight after a value, with no whitespace between, so
# requiring a separator in front of the marker skips it.
MARKER_ANYWHERE_SUFFIXES = (".toml",)

# YAML, whose plain scalars are unquoted text that may contain an apostrophe.
PLAIN_SCALAR_SUFFIXES = (".yml", ".yaml")

# A TOML multi-line string. Its body is the value, so a "#" there is text.
TOML_MULTILINE = re.compile('"""(?:[^"\\\\]|\\\\.|"(?!""))*"""' + "|'''(?:.|\\n)*?'''")

# A YAML block scalar header. The body is every following line indented past the
# key, so a "#" there is the value's own text and not a comment.
BLOCK_SCALAR_HEADER = re.compile(r"""^(\s*)(?:[\w.\-"']+\s*:|-)\s*[|>][+-]?\d*\s*$""")


def _blank_block_scalars(source: str) -> str:
    """The block scalar bodies blanked, with the line count kept."""
    out: list[str] = []
    body_indent: int | None = None
    for line in source.splitlines(keepends=True):
        bare = line.rstrip("\n")
        ending = line[len(bare) :]
        if body_indent is not None:
            indent = len(bare) - len(bare.lstrip())
            if not bare.strip() or indent > body_indent:
                out.append(" " * len(bare) + ending)
                continue
            body_indent = None
        header = BLOCK_SCALAR_HEADER.match(bare)
        out.append(line)
        if header is not None:
            body_indent = len(header.group(1))
    return "".join(out)

BLOCK_COMMENT_SUFFIXES = (
    ".html",
    ".htm",
    ".css",
    ".js",
    ".mjs",
    ".cjs",
    ".jsx",
    ".ts",
    ".tsx",
    ".scss",
    ".plist",
    ".xml",
)

BLOCK_COMMENT = re.compile(r"/\*.*?(?:\*/|\Z)|<!--.*?(?:-->|\Z)", re.DOTALL)

LINE_COMMENT_MARKERS = ("//",)

# Markup, where "//" is ordinary text: a path, or a separator in Korean prose.
MARKUP_SUFFIXES = (".html", ".htm")

SCRIPT_ELEMENT = re.compile(r"<script\b[^>]*>(.*?)</script\s*>", re.DOTALL | re.IGNORECASE)

# A regex literal, which may hold a quote ("/it's/") that would otherwise read
# as an opener and hide the comment after it. A regex can only start where a
# value can, which is what the lookbehind lists; that keeps division out.
JS_REGEX = re.compile(
    r"(?<=[(,=:\[!&|?{};])\s*/(?![/*])(?:[^/\\\n\[]|\\.|\[(?:[^\]\\\n]|\\.)*\])+/[gimsuyd]*"
)

TEMPLATE_LITERAL = re.compile(r"`(?:[^`\\]|\\.)*`", re.DOTALL)


def _blank(match: re.Match[str]) -> str:
    """Spaces of the same length, so later line and column numbers still line up."""
    return re.sub(r"[^\n]", " ", match.group(0))

HASH_QUOTES = "\"'"
JS_QUOTES = "\"'`"


def normalize(text: str) -> str:
    """NFC, so a decomposed syllable is matched by the composed-syllable range."""
    return unicodedata.normalize("NFC", text)


# A marker has to start the line or follow one of these, or else "http://host"
# and "a//b" read as comments. "&" and "|" are here because a comment can follow
# a backgrounded command or a pipe with no space between.
MARKER_PRECEDERS = " \t;{}()&|"


# Where a quoted span can start. YAML plain scalars carry apostrophes inside a
# word ("it's done"), and reading one as an opener hides the comment after it.
QUOTE_PRECEDERS = " \t[{(,:=>|-"


def scan_line(
    line: str,
    markers: tuple[str, ...],
    quotes: str,
    *,
    opener: str = "",
    needs_preceder: bool = True,
    quote_starts_token: bool = False,
    shell_quotes: bool = False,
    continue_on_backslash: bool = False,
) -> tuple[str | None, str]:
    """The comment on this line (or None) and the quote still open at its end.

    A quote only enters the state while code is being read: once a marker starts
    a comment the rest of the line is returned as is, so an apostrophe in "# don't"
    opens nothing. `opener` carries a quote from the previous line. With
    `shell_quotes` a single-quoted span has no escapes, as in a shell. With
    `continue_on_backslash` a quote stays open past the line end only when the line
    ends in a backslash, which is how a JS string spans lines.
    """
    index = 0
    while index < len(line):
        char = line[index]
        if char == "\\" and not (shell_quotes and opener == "'"):
            # Outside a quoted span too: an escaped quote opens nothing, and
            # reading it as an opener hides every marker after it on the line.
            if continue_on_backslash and opener and index == len(line) - 1:
                return None, opener
            index += 2
            continue
        if opener:
            if char == opener:
                opener = ""
            index += 1
            continue
        if char in quotes and not (quote_starts_token and index > 0 and line[index - 1] not in QUOTE_PRECEDERS):
            opener = char
            index += 1
            continue
        for marker in markers:
            if line.startswith(marker, index) and (
                index == 0 or not needs_preceder or line[index - 1] in MARKER_PRECEDERS
            ):
                return line[index:], ""
        index += 1
    return None, "" if continue_on_backslash else opener


def comment_after_marker(
    line: str,
    markers: tuple[str, ...],
    quotes: str,
    *,
    needs_preceder: bool = True,
    quote_starts_token: bool = False,
) -> str | None:
    """The comment on this line, or None. Skips a marker inside a quoted span.

    `needs_preceder` is off for the formats that take a marker straight after a
    value, where "retries = 3# note" carries a comment.
    """
    return scan_line(
        line, markers, quotes, needs_preceder=needs_preceder, quote_starts_token=quote_starts_token
    )[0]


def comments_by_line(
    lines: Iterable[tuple[int, str, bool]],
    markers: tuple[str, ...],
    quotes: str,
    *,
    carry: bool,
    **options: bool,
) -> list[tuple[int, str]]:
    """Each (lineno, comment text) in the lines, with quotes carried across lines.

    A whole-line comment (the third item) is taken as is. If a quote is still open
    at the end, the carry was wrong -- an unpaired apostrophe in code -- and the
    lines are read again one by one: more lines checked beats a silent tail.
    """
    found: list[tuple[int, str]] = []
    opener = ""
    materialized = list(lines)
    for lineno, line, whole_line_is_comment in materialized:
        if whole_line_is_comment:
            found.append((lineno, line))
            continue
        text, opener = scan_line(line, markers, quotes, opener=opener if carry else "", **options)
        if text is not None:
            found.append((lineno, text))
    if carry and opener:
        return comments_by_line(materialized, markers, quotes, carry=False, **options)
    return found

COMMENT_ONLY_KINDS = ("divider", "empty")

# Checked even in a comment EXEMPT_COMMENT would otherwise skip, so that text
# after a noqa or type directive is not a way around the rule.
UNSKIPPABLE_KINDS = ("hangul",)


class Violation(NamedTuple):
    path: Path
    lineno: int
    kind: str
    text: str

    def format(self, root: Path) -> str:
        try:
            shown = self.path.relative_to(root)
        except ValueError:
            shown = self.path
        return f"{shown}:{self.lineno} [{self.kind}] {self.text}"


def is_block_comment_file(path: Path) -> bool:
    return path.suffix in BLOCK_COMMENT_SUFFIXES


def _only_script_elements(source: str) -> str:
    """The script bodies, with everything else blanked and the lines kept."""
    kept = re.sub(r"[^\n]", " ", source)
    pieces = list(kept)
    for match in SCRIPT_ELEMENT.finditer(source):
        start, end = match.span(1)
        pieces[start:end] = list(source[start:end])
    return "".join(pieces)


def check_block_comment_file(path: Path) -> list[Violation]:
    """Only UNSKIPPABLE_KINDS applies, for the reason check_hash_comment_file gives."""
    source = read_source(path)
    found: list[Violation] = []
    for match in BLOCK_COMMENT.finditer(source):
        kinds = _match_kinds(match.group(0), comment=True, only=UNSKIPPABLE_KINDS)
        if kinds:
            lineno = source.count("\n", 0, match.start()) + 1
            found.append(Violation(path, lineno, f"cmt/{','.join(kinds)}", match.group(0).strip()[:120]))
    # Blank the block comments already reported, then the template literals: a
    # template spans lines, so a "//" inside one is not a comment and the
    # per-line scan below cannot see where it started.
    blanked = BLOCK_COMMENT.sub(_blank, source)
    blanked = TEMPLATE_LITERAL.sub(_blank, blanked)
    blanked = JS_REGEX.sub(_blank, blanked)
    if path.suffix in MARKUP_SUFFIXES:
        blanked = _only_script_elements(blanked)
    js_lines = ((lineno, line, False) for lineno, line in enumerate(blanked.splitlines(), start=1))
    for lineno, text in comments_by_line(
        js_lines, LINE_COMMENT_MARKERS, JS_QUOTES, carry=True, continue_on_backslash=True
    ):
        kinds = _match_kinds(text.strip(), comment=True, only=UNSKIPPABLE_KINDS)
        if kinds:
            found.append(Violation(path, lineno, f"cmt/{','.join(kinds)}", text.strip()[:120]))
    return sorted(found, key=lambda v: v.lineno)


def is_hash_comment_file(path: Path) -> bool:
    if path.suffix in HASH_COMMENT_SUFFIXES or path.name in HASH_COMMENT_NAMES:
        return True
    parent = path.parent.as_posix()
    return any(parent.endswith(name) for name in HASH_COMMENT_DIRS)


# No preceding separator is required: "cat<<EOF" opens one, and so does "a<<b".
# The here-string "<<<word" is excluded and an arithmetic shift is blanked
# first, because reading either as an opener turns the check off for the rest of
# the file with nothing printed.
HEREDOC_START = re.compile(
    r"(?<!<)<<(?!<)-?[ \t]*"
    r"(?:\"([^\"]+)\"|\'([^\']+)\'|([^\s;&|<>()]+))"
)

# Arithmetic, where "<<" is a shift however it is spaced. The bare "(( ... ))"
# form counts: it is a valid command on its own, not only inside "$( )".
ARITHMETIC = re.compile(r"\$?\(\(.*?\)\)|\$\[.*?\]")


def heredoc_terminator(line: str) -> str | None:
    """The terminator this line opens a heredoc body with, or None.

    Only the part of the line outside quotes and outside its own trailing
    comment counts: `echo "<<EOF"` and `x=1 # <<EOF` open nothing.
    """
    comment = comment_after_marker(line, ("#",), HASH_QUOTES)
    code = line[: len(line) - len(comment)] if comment is not None else line
    stripped = ARITHMETIC.sub(_blank, code)
    stripped = re.sub(r"\"[^\"]*\"|\'[^\']*\'", _blank, stripped)
    # Matched on the raw line, then kept only where the blanked copy still has
    # the operator: that is what rules out a quoted or arithmetic "<<".
    for match in HEREDOC_START.finditer(code):
        if stripped[match.start() : match.start() + 2] != "<<":
            continue
        word = next(group for group in match.groups() if group is not None)
        # "<<\\EOF" quotes it like "<<'EOF'" does, and the closing line is bare.
        return word.lstrip("\\")
    return None


SHELL_SUFFIXES = (".sh", ".bash", ".zsh")


def is_shell_file(path: Path) -> bool:
    """Whether heredoc rules apply. A ".yml" <<: is the merge key, not an opener."""
    if path.suffix in SHELL_SUFFIXES:
        return True
    if path.suffix:
        return False
    parent = path.parent.as_posix()
    return any(parent.endswith(name) for name in HASH_COMMENT_DIRS)


# ": <<EOF" and "true <<EOF" discard the body, which is the shell idiom for a
# block comment. Skipped as data, a whole commented block goes unchecked.
NULL_COMMAND = re.compile(r"^\s*(?::|true)\s+(?=<<)")


def _outside_heredoc(lines: Iterable[str]) -> Iterator[tuple[int, str, bool]]:
    """Lines to check, each with whether the whole line is comment text.

    A heredoc writes a file, so a "#" there is the written file's content: the
    markdown heading in new-bot.sh's PERSONA.md, for one. The exception is a
    body the shell throws away.
    """
    terminator: str | None = None
    whole_line_is_comment = False
    for lineno, line in enumerate(lines, start=1):
        if terminator is not None:
            if line.strip() == terminator:
                terminator = None
                continue
            if whole_line_is_comment:
                yield lineno, line, True
            continue
        opened = heredoc_terminator(line)
        if opened is not None and not line.strip().startswith("#"):
            terminator = opened
            whole_line_is_comment = NULL_COMMAND.search(line) is not None
            continue
        yield lineno, line, False


# An XML comment is a comment wherever it sits. A shell heredoc that writes a
# plist carries its own, and that body is skipped as data, so nothing read them.
XML_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)


def _shell_xml_source(source: str) -> str:
    """Quoted shell text blanked, heredoc bodies left alone.

    A heredoc that writes a plist carries real XML comments, while an echoed
    "<!--" is a string the shell prints.
    """
    lines = source.splitlines(keepends=True)
    outside = {lineno for lineno, _, _ in _outside_heredoc([line.rstrip("\n") for line in lines])}
    out: list[str] = []
    for lineno, line in enumerate(lines, start=1):
        if lineno in outside:
            out.append(re.sub(r"\"[^\"]*\"|'[^']*'", _blank, line))
        else:
            out.append(line)
    return "".join(out)


def _xml_comment_violations(path: Path, source: str) -> list[Violation]:
    found: list[Violation] = []
    for match in XML_COMMENT.finditer(source):
        text = " ".join(match.group(0).split())
        kinds = _match_kinds(text, comment=True, only=UNSKIPPABLE_KINDS)
        if kinds:
            lineno = source.count("\n", 0, match.start()) + 1
            found.append(Violation(path, lineno, f"cmt/{','.join(kinds)}", text[:120]))
    return found


def check_hash_comment_file(path: Path) -> list[Violation]:
    """Only UNSKIPPABLE_KINDS applies here.

    The other kinds encode a Python comment convention: a bare "#" separates
    paragraphs in a shell doc block, and a shebang-adjacent divider is the
    normal form there.
    """
    markers = ("#", ";") if path.suffix in SEMICOLON_COMMENT_SUFFIXES else ("#",)
    source = read_source(path)
    xml_source = _shell_xml_source(source) if is_shell_file(path) else source
    found: list[Violation] = _xml_comment_violations(path, xml_source)
    if path.suffix in MARKER_ANYWHERE_SUFFIXES:
        source = TOML_MULTILINE.sub(_blank, source)
    if path.suffix in PLAIN_SCALAR_SUFFIXES:
        source = _blank_block_scalars(source)
    lines = source.splitlines()
    shell = is_shell_file(path)
    if shell:
        numbered: Iterable[tuple[int, str, bool]] = _outside_heredoc(lines)
    else:
        numbered = ((lineno, line, False) for lineno, line in enumerate(lines, start=1))
    for lineno, text in comments_by_line(
        numbered,
        markers,
        HASH_QUOTES,
        carry=shell,
        needs_preceder=path.suffix not in MARKER_ANYWHERE_SUFFIXES,
        quote_starts_token=path.suffix in PLAIN_SCALAR_SUFFIXES,
        shell_quotes=shell,
    ):
        kinds = _match_kinds(text.strip(), comment=True, only=UNSKIPPABLE_KINDS)
        if kinds:
            found.append(Violation(path, lineno, f"cmt/{','.join(kinds)}", text.strip()[:120]))
    return sorted(found, key=lambda v: v.lineno)


# A stub carries comments and docstrings like any module, and ast parses it.
PYTHON_SUFFIXES = (".py", ".pyi")

#: A vendored Python copy kept byte-identical to the installed file (the Langfuse hook). It is
#: read as Python, but only for Korean text: dates, dividers and ids come from upstream or from
#: operational edits that must match the installed file exactly.
VENDORED_PYTHON_SUFFIX = ".py.asset"
VENDORED_KINDS = ("hangul",)


def is_vendored_python(path: Path) -> bool:
    return path.name.endswith(VENDORED_PYTHON_SUFFIX)


def is_python_file(path: Path) -> bool:
    return path.suffix in PYTHON_SUFFIXES or is_vendored_python(path)


def iter_checked_files(targets: Iterable[Path]) -> Iterator[Path]:
    seen: set[Path] = set()
    for target in targets:
        candidates = [target] if target.is_file() else sorted(target.rglob("*"))
        for path in candidates:
            # Relative to the target: a checkout that happens to sit under a
            # directory named ".venv" would otherwise report nothing at all.
            inside = path.relative_to(target).parts if path != target else ()
            if not path.is_file() or SKIP_DIRS & set(inside):
                continue
            if not is_python_file(path) and not is_hash_comment_file(path) and not is_block_comment_file(path):
                continue
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            yield path


def _match_kinds(text: str, comment: bool, *, only: tuple[str, ...] | None = None) -> list[str]:
    kinds = []
    for kind, pattern in PATTERNS.items():
        if only is not None and kind not in only:
            continue
        if not comment and kind in COMMENT_ONLY_KINDS:
            continue
        if pattern.search(text):
            kinds.append(kind)
    return kinds


def _docstring_lines(source: str) -> Iterator[tuple[int, str]]:
    seen: set[int] = set()
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Expr):
            continue
        value = node.value
        if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
            continue
        if node.lineno in seen:
            continue
        seen.add(node.lineno)
        for offset, line in enumerate(value.value.splitlines()):
            yield node.lineno + offset, line


def read_source(path: Path) -> str:
    """NFC text with any BOM dropped, so neither hides a Korean comment."""
    return normalize(path.read_text(encoding="utf-8-sig"))


def check_file(path: Path) -> list[Violation]:
    source = read_source(path)
    only = VENDORED_KINDS if is_vendored_python(path) else None
    found: list[Violation] = []
    for lineno, line in _docstring_lines(source):
        kinds = _match_kinds(line, comment=False, only=only)
        if kinds:
            found.append(Violation(path, lineno, f"doc/{','.join(kinds)}", line.strip()[:120]))
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type != tokenize.COMMENT:
            continue
        text = token.string.strip()
        exempt = EXEMPT_COMMENT.match(text) is not None
        kinds = _match_kinds(text, comment=True, only=only or (UNSKIPPABLE_KINDS if exempt else None))
        if kinds:
            found.append(
                Violation(path, token.start[0], f"cmt/{','.join(kinds)}", text[:120])
            )
    return sorted(found, key=lambda v: (str(v.path), v.lineno))


# A file the checker cannot read is reported, not raised: a traceback ends the
# sweep, so every file after it goes unchecked with nothing said about them.
UNREADABLE = (UnicodeDecodeError, SyntaxError, ValueError, tokenize.TokenError)


def check_paths(targets: Iterable[Path]) -> list[Violation]:
    found: list[Violation] = []
    for path in iter_checked_files(targets):
        try:
            found.extend(_check_one(path))
        except UNREADABLE as error:
            found.append(Violation(path, 1, "read/unreadable", str(error)[:120]))
    return found


def _check_one(path: Path) -> list[Violation]:
    if is_python_file(path):
        return check_file(path)
    if is_block_comment_file(path):
        return check_block_comment_file(path)
    return check_hash_comment_file(path)


def tracked_files() -> list[Path] | None:
    """Every file git has in the index, or None where git cannot answer.

    A hand-kept list of roots and extra targets leaves each new config file
    uncovered until somebody remembers to add it. The index is the repo's own
    file list, and it excludes virtualenvs and caches without naming them.
    Returns None in a `git archive` export, which is not a repository.
    """
    done = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        return None
    paths = [REPO_ROOT / name for name in done.stdout.split("\0") if name]
    return [path for path in paths if path.is_file()] or None


def default_targets() -> list[Path]:
    tracked = tracked_files()
    if tracked is not None:
        return tracked
    names = (*DEFAULT_ROOTS, *DEFAULT_EXTRA_TARGETS)
    return [REPO_ROOT / name for name in names if (REPO_ROOT / name).exists()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="주석 규약 검사기 (docs/coding-rules.md 참조)")
    parser.add_argument("paths", nargs="*", type=Path, help="검사할 파일이나 디렉터리")
    args = parser.parse_args(argv)

    targets = list(args.paths) or default_targets()
    violations = check_paths(targets)
    for violation in violations:
        print(violation.format(REPO_ROOT))
    print(f"위반 {len(violations)}")
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())
