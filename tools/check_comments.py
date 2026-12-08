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
    "hangul": re.compile(r"[\uac00-\ud7a3]"),
}

EXEMPT_COMMENT = re.compile(r"^#\s*(?:noqa|type:|pragma|ruff:|mypy:|fmt:|!)")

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


def iter_python_files(targets: Iterable[Path]) -> Iterator[Path]:
    seen: set[Path] = set()
    for target in targets:
        candidates = [target] if target.is_file() else sorted(target.rglob("*.py"))
        for path in candidates:
            if path.suffix != ".py" or "__pycache__" in path.parts:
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
    for path in iter_python_files(targets):
        found.extend(check_file(path))
    return found


def default_targets() -> list[Path]:
    return [REPO_ROOT / name for name in DEFAULT_ROOTS if (REPO_ROOT / name).is_dir()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="주석 규약 검사기 (CLAUDE.md 참조)")
    parser.add_argument("paths", nargs="*", type=Path, help="검사할 파일이나 디렉터리")
    parser.add_argument(
        "--baseline", type=int, default=0, help="허용할 위반 상한. 넘으면 실패한다"
    )
    args = parser.parse_args(argv)

    targets = list(args.paths) or default_targets()
    violations = check_paths(targets)
    for violation in violations:
        print(violation.format(REPO_ROOT))
    print(f"위반 {len(violations)}, 허용 상한 {args.baseline}")
    return 1 if len(violations) > args.baseline else 0


if __name__ == "__main__":
    sys.exit(main())
