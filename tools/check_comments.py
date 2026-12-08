"""Comment convention checker. Rules and rationale live in the comment convention section of CLAUDE.md."""

from __future__ import annotations

import argparse
import ast
import io
import re
import sys
import tokenize
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import NamedTuple

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_ROOTS = ("src", "tests", "tools")

# Config and hook files outside those roots that also carry "#" comments.
DEFAULT_EXTRA_TARGETS = (".gitignore", "pyproject.toml", ".github/workflows", ".beads/hooks")

SKIP_DIRS = frozenset({"__pycache__", ".git", ".venv", "node_modules"})

PATTERNS: dict[str, re.Pattern[str]] = {
    "date": re.compile(r"20\d\d[-./]\d{1,2}[-./]\d{1,2}|\b\d{1,2}월 ?\d{1,2}일"),
    "time": re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b|오전 ?\d|오후 ?\d"),
    "ticket": re.compile(
        r"\bsca-[a-z0-9]{2,}"
        r"|\(\s*[A-Z]\d{1,3}(?:\s+review)?\s*[).,]"
        r"|\b[A-Z]\d{1,3}\s+(?:review|\d+\s*단계|단계)\b"
    ),
    "srcline": re.compile(r"\bbot\.py\b|\bbot_profile\.py\b"),
    "measure": re.compile(r"측정|실측|measured|measurement|\d[\d,]*\s*(?:건|회|턴|토큰)\b"),
    "divider": re.compile(r"#\s*[-=*~#_]{4,}\s*$"),
    "empty": re.compile(r"^#\s*$"),
    "hangul": re.compile(r"[\uac00-\ud7a3\u3131-\u318e]"),
}

EXEMPT_COMMENT = re.compile(r"^#\s*(?:noqa|type:|pragma|ruff:|mypy:|fmt:|!)")

# Files outside .py whose "#" comments are checked. Only a line whose first
# non-space character is "#" counts: a "#" later in the line can sit inside a
# shell string or a glob, and telling those apart needs a parser per format.
HASH_COMMENT_SUFFIXES = (".sh", ".yml", ".yaml", ".toml", ".cfg", ".ini")

HASH_COMMENT_NAMES = (".gitignore", ".dockerignore")

HASH_COMMENT_DIRS = (".beads/hooks",)

# Shipped web assets. Their comment markers differ from "#", so they need their
# own extractor; the rule they have to satisfy is the same one.
BLOCK_COMMENT_SUFFIXES = (".html", ".htm", ".css", ".js", ".mjs")

BLOCK_COMMENT = re.compile(r"/\*.*?\*/|<!--.*?-->", re.DOTALL)

# Only a line that starts with "//" counts. A "//" later in the line sits in a
# URL or a string far more often than it opens a comment.
LINE_COMMENT = re.compile(r"^\s*//.*$", re.MULTILINE)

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


def check_block_comment_file(path: Path) -> list[Violation]:
    """Only UNSKIPPABLE_KINDS applies, for the reason check_hash_comment_file gives."""
    source = path.read_text(encoding="utf-8")
    found: list[Violation] = []
    for pattern in (BLOCK_COMMENT, LINE_COMMENT):
        for match in pattern.finditer(source):
            text = match.group(0)
            kinds = _match_kinds(text, comment=True, only=UNSKIPPABLE_KINDS)
            if kinds:
                lineno = source.count("\n", 0, match.start()) + 1
                found.append(Violation(path, lineno, f"cmt/{','.join(kinds)}", text.strip()[:120]))
    return sorted(found, key=lambda v: v.lineno)


def is_hash_comment_file(path: Path) -> bool:
    if path.suffix in HASH_COMMENT_SUFFIXES or path.name in HASH_COMMENT_NAMES:
        return True
    parent = path.parent.as_posix()
    return any(parent.endswith(name) for name in HASH_COMMENT_DIRS)


# "<<<" is a here-string and "$((1 << n))" is a shift: neither opens a body.
# Reading either as one turns the check off for the rest of the file, silently.
HEREDOC_START = re.compile(r"<<(?!<)-?[ \t]*[\"\']?([A-Za-z_][A-Za-z0-9_]*)[\"\']?")
SHIFT = re.compile(r"[0-9A-Za-z_)\]]\s*<<\s")


def _outside_heredoc(lines: Iterable[str]) -> Iterator[tuple[int, str]]:
    """Lines that are not inside a shell heredoc body.

    A heredoc writes a file, so a "#" there is the written file's content: the
    markdown heading in new-bot.sh's PERSONA.md, for one.
    """
    terminator: str | None = None
    for lineno, line in enumerate(lines, start=1):
        if terminator is not None:
            if line.strip() == terminator:
                terminator = None
            continue
        match = HEREDOC_START.search(line)
        if match and not line.strip().startswith("#") and not SHIFT.search(line):
            terminator = match.group(1)
            continue
        yield lineno, line


def check_hash_comment_file(path: Path) -> list[Violation]:
    """Only UNSKIPPABLE_KINDS applies here.

    The other kinds encode a Python comment convention: a bare "#" separates
    paragraphs in a shell doc block, and a shebang-adjacent divider is the
    normal form there.
    """
    found: list[Violation] = []
    for lineno, line in _outside_heredoc(path.read_text(encoding="utf-8").splitlines()):
        text = line.strip()
        if not text.startswith("#"):
            continue
        kinds = _match_kinds(text, comment=True, only=UNSKIPPABLE_KINDS)
        if kinds:
            found.append(Violation(path, lineno, f"cmt/{','.join(kinds)}", text[:120]))
    return found


def iter_checked_files(targets: Iterable[Path]) -> Iterator[Path]:
    seen: set[Path] = set()
    for target in targets:
        candidates = [target] if target.is_file() else sorted(target.rglob("*"))
        for path in candidates:
            if not path.is_file() or SKIP_DIRS & set(path.parts):
                continue
            if path.suffix != ".py" and not is_hash_comment_file(path) and not is_block_comment_file(path):
                continue
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            yield path


def iter_python_files(targets: Iterable[Path]) -> Iterator[Path]:
    for path in iter_checked_files(targets):
        if path.suffix == ".py":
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


def check_file(path: Path) -> list[Violation]:
    source = path.read_text(encoding="utf-8")
    found: list[Violation] = []
    for lineno, line in _docstring_lines(source):
        kinds = _match_kinds(line, comment=False)
        if kinds:
            found.append(Violation(path, lineno, f"doc/{','.join(kinds)}", line.strip()[:120]))
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type != tokenize.COMMENT:
            continue
        text = token.string.strip()
        exempt = EXEMPT_COMMENT.match(text) is not None
        kinds = _match_kinds(text, comment=True, only=UNSKIPPABLE_KINDS if exempt else None)
        if kinds:
            found.append(
                Violation(path, token.start[0], f"cmt/{','.join(kinds)}", text[:120])
            )
    return sorted(found, key=lambda v: (str(v.path), v.lineno))


def check_paths(targets: Iterable[Path]) -> list[Violation]:
    found: list[Violation] = []
    for path in iter_checked_files(targets):
        if path.suffix == ".py":
            found.extend(check_file(path))
        elif is_block_comment_file(path):
            found.extend(check_block_comment_file(path))
        else:
            found.extend(check_hash_comment_file(path))
    return found


def default_targets() -> list[Path]:
    names = (*DEFAULT_ROOTS, *DEFAULT_EXTRA_TARGETS)
    return [REPO_ROOT / name for name in names if (REPO_ROOT / name).exists()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="주석 규약 검사기 (CLAUDE.md 참조)")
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
