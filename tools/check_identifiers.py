"""Non-ASCII identifier checker. Rules live in the comment convention section of CLAUDE.md.

Counts every occurrence, not every distinct name, so that adding a use of an
existing non-ASCII name also raises the file's count.
"""

from __future__ import annotations

import argparse
import ast
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_ROOTS = ("src", "tests", "tools")

BASELINE_PATH = REPO_ROOT / "tests" / "ascii-identifier-baseline.txt"


def is_ascii_name(name: str) -> bool:
    return name.isascii()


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


def _names(tree: ast.AST) -> Iterator[str]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            yield node.id
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield node.name
        elif isinstance(node, ast.arg):
            yield node.arg
        elif isinstance(node, ast.Attribute):
            yield node.attr
        elif isinstance(node, ast.keyword) and node.arg is not None:
            yield node.arg
        elif isinstance(node, ast.alias):
            yield node.asname or node.name
        elif isinstance(node, ast.ExceptHandler) and node.name is not None:
            yield node.name
        elif isinstance(node, ast.Global):
            yield from node.names
        elif isinstance(node, ast.Nonlocal):
            yield from node.names


def count_file(path: Path) -> int:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return 0
    return sum(1 for name in _names(tree) if not is_ascii_name(name))


def count_paths(targets: Iterable[Path]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for path in iter_python_files(targets):
        found = count_file(path)
        if found:
            counts[str(path.relative_to(REPO_ROOT))] = found
    return counts


def read_baseline(path: Path = BASELINE_PATH) -> dict[str, int]:
    if not path.is_file():
        return {}
    baseline: dict[str, int] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        name, _, count = stripped.rpartition(" ")
        baseline[name.strip()] = int(count)
    return baseline


def write_baseline(counts: dict[str, int], path: Path = BASELINE_PATH) -> None:
    width = max((len(name) for name in counts), default=0)
    body = "".join(f"{name.ljust(width)} {count}\n" for name, count in sorted(counts.items()))
    path.write_text(HEADER + body, encoding="utf-8")


HEADER = """\
# Per-file count of non-ASCII identifier occurrences, for files still being
# migrated. A file absent here must have none. The checker fails when a count
# differs in either direction, so a file that shrinks has to be recorded here.
# Counts only go down. Delete this file and the tests/** ruff exemption once it
# is empty.
"""


def diff_against_baseline(counts: dict[str, int], baseline: dict[str, int]) -> list[str]:
    problems: list[str] = []
    for name in sorted(set(counts) | set(baseline)):
        found = counts.get(name, 0)
        allowed = baseline.get(name, 0)
        if found > allowed:
            problems.append(f"{name}: {found} non-ASCII identifiers, baseline allows {allowed}")
        elif found < allowed:
            problems.append(f"{name}: {found} non-ASCII identifiers, baseline still lists {allowed}; lower it")
    return problems


def default_targets() -> list[Path]:
    return [REPO_ROOT / name for name in DEFAULT_ROOTS if (REPO_ROOT / name).is_dir()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="비ASCII 식별자 검사기 (CLAUDE.md 참조)")
    parser.add_argument("paths", nargs="*", type=Path, help="검사할 파일이나 디렉터리")
    parser.add_argument("--write-baseline", action="store_true", help="현재 건수로 기준선 파일을 다시 쓴다")
    args = parser.parse_args(argv)

    targets = list(args.paths) or default_targets()
    counts = count_paths(targets)

    if args.write_baseline:
        write_baseline(counts)
        print(f"기준선 {len(counts)}개 파일, 합계 {sum(counts.values())}")
        return 0

    problems = diff_against_baseline(counts, read_baseline())
    for problem in problems:
        print(problem)
    print(f"어긋남 {len(problems)}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
