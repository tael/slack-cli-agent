"""How much of each file is comment. Advisory: the convention is in docs/coding-rules.md.

No threshold and always leaves with 0. A count cannot tell a comment that carries an
external constraint from one that restates the code, so a gate here would block the
comments the convention keeps.
"""

from __future__ import annotations

import argparse
import ast
import io
import sys
import tokenize
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ROOTS = ("src", "tests", "tools")
SKIP_DIRS = {".git", ".venv", "__pycache__", "node_modules"}


@dataclass(frozen=True)
class FileVolume:
    path: Path
    comment_lines: int
    docstring_lines: int
    code_lines: int
    unreadable: bool = False

    @property
    def share(self) -> float:
        """Comment and docstring lines over every line that carries something."""
        total = self.comment_lines + self.docstring_lines + self.code_lines
        if total == 0:
            return 0.0
        return round((self.comment_lines + self.docstring_lines) / total, 3)


def _docstring_line_numbers(tree: ast.AST) -> set[int]:
    lines: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = getattr(node, "body", [])
        if not body:
            continue
        first = body[0]
        if not isinstance(first, ast.Expr) or not isinstance(first.value, ast.Constant):
            continue
        if not isinstance(first.value.value, str):
            continue
        lines.update(range(first.lineno, (first.end_lineno or first.lineno) + 1))
    return lines


def measure_file(path: Path) -> FileVolume:
    # utf-8-sig: a BOM is legal in Python source but ast.parse rejects it.
    source = path.read_text(encoding="utf-8-sig")
    try:
        tree = ast.parse(source)
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (SyntaxError, tokenize.TokenError, IndentationError):
        return FileVolume(path, 0, 0, 0, unreadable=True)
    docstring_lines = _docstring_line_numbers(tree)
    comment_lines = {token.start[0] for token in tokens if token.type == tokenize.COMMENT}
    code_lines: set[int] = set()
    for token in tokens:
        if token.type in (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT):
            continue
        if token.type == tokenize.ENDMARKER or not token.string.strip():
            continue
        code_lines.update(range(token.start[0], token.end[0] + 1))
    code_lines -= docstring_lines
    return FileVolume(path, len(comment_lines), len(docstring_lines), len(code_lines))


def _python_files(targets: Iterable[Path]) -> Iterator[Path]:
    for target in targets:
        candidates = [target] if target.is_file() else sorted(target.rglob("*.py"))
        for path in candidates:
            if path.suffix == ".py" and not SKIP_DIRS & set(path.parts):
                yield path


def measure_paths(targets: Iterable[Path]) -> list[FileVolume]:
    return [measure_file(path) for path in _python_files(targets)]


def display_name(path: Path) -> str:
    resolved = path.resolve()
    if resolved.is_relative_to(REPO_ROOT):
        return str(resolved.relative_to(REPO_ROOT))
    return str(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="주석 비중 보고 (docs/coding-rules.md 주석 규약 참조)")
    parser.add_argument("paths", nargs="*", type=Path, help="볼 파일이나 디렉터리")
    parser.add_argument("--top", type=int, default=20, help="비중 높은 파일 몇 개를 보일지")
    parser.add_argument("--min-lines", type=int, default=40, help="이 줄 수 아래 파일은 목록에서 뺀다")
    args = parser.parse_args(argv)

    targets = list(args.paths) or [REPO_ROOT / name for name in DEFAULT_ROOTS]
    volumes = measure_paths(targets)
    readable = [v for v in volumes if not v.unreadable]
    comments = sum(v.comment_lines for v in readable)
    docstrings = sum(v.docstring_lines for v in readable)
    code = sum(v.code_lines for v in readable)
    total = comments + docstrings + code

    listed = [v for v in readable if v.comment_lines + v.docstring_lines + v.code_lines >= args.min_lines]
    for volume in sorted(listed, key=lambda v: (-v.share, display_name(v.path)))[: args.top]:
        print(
            f"{volume.share:>6.1%}  주석 {volume.comment_lines:>4}  docstring {volume.docstring_lines:>4}"
            f"  코드 {volume.code_lines:>5}  {display_name(volume.path)}"
        )
    for volume in volumes:
        if volume.unreadable:
            print(f"읽지 못함: {display_name(volume.path)}")
    share = (comments + docstrings) / total if total else 0.0
    print(f"파일 {len(readable)}  주석 {comments}  docstring {docstrings}  코드 {code}  비중 {share:.1%}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
