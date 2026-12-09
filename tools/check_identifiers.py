"""Non-ASCII identifier checker. Rules live in the comment convention section of CLAUDE.md.

ruff's PLC2401 covers definitions. This also counts uses, and reaches module
names and file names, which ruff does not read at all.
"""

from __future__ import annotations

import argparse
import ast
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_ROOTS = ("src", "tests", "tools")

# A stub declares names like any module, and ast parses it.
PYTHON_SUFFIXES = (".py", ".pyi")

SKIP_DIRS = frozenset({"__pycache__", ".git", ".venv", "node_modules"})


def is_ascii_name(name: str) -> bool:
    return name.isascii()


def iter_files(targets: Iterable[Path]) -> Iterator[Path]:
    """Every file under the targets. A file name is a name whatever the suffix."""
    seen: set[Path] = set()
    for target in targets:
        candidates = [target] if target.is_file() else sorted(target.rglob("*"))
        for path in candidates:
            # Relative to the target: a checkout that happens to sit under a
            # directory named ".venv" would otherwise report nothing at all.
            inside = path.relative_to(target).parts if path != target else ()
            if not path.is_file() or SKIP_DIRS & set(inside):
                continue
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            yield path


def is_python_file(path: Path) -> bool:
    return path.suffix in PYTHON_SUFFIXES


# PEP 695 type-parameter nodes only exist on 3.12+, and the checker runs on 3.11.
TYPE_PARAM_NODES: tuple[type[ast.AST], ...] = tuple(
    node for node in (getattr(ast, name, None) for name in ("TypeVar", "ParamSpec", "TypeVarTuple")) if node is not None
)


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
            # Both: an alias hides a non-ASCII module name from every later line.
            yield node.name
            if node.asname:
                yield node.asname
        elif isinstance(node, ast.ImportFrom) and node.module:
            yield node.module
        elif isinstance(node, ast.ExceptHandler) and node.name is not None:
            yield node.name
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            yield from node.names
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name is not None:
            yield node.name
        elif isinstance(node, ast.MatchMapping) and node.rest is not None:
            yield node.rest
        elif isinstance(node, ast.MatchClass):
            # A class pattern keeps its keyword names here, not in ast.keyword.
            yield from node.kwd_attrs
        elif TYPE_PARAM_NODES and isinstance(node, TYPE_PARAM_NODES):
            yield node.name


def path_names(path: Path) -> Iterator[str]:
    """The parts a module name is built from, so a renamed file cannot hide one."""
    relative = path.relative_to(REPO_ROOT) if path.is_relative_to(REPO_ROOT) else path
    yield from relative.parent.parts
    yield relative.stem if is_python_file(path) else relative.name


def count_path_only(path: Path) -> int:
    """For a file nothing else reads: its own name is still an identifier here."""
    return sum(1 for name in path_names(path) if not is_ascii_name(name))


def count_file(path: Path) -> int:
    # utf-8-sig: a BOM is legal in Python source but ast.parse rejects it.
    tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    found = sum(1 for name in _names(tree) if not is_ascii_name(name))
    return found + count_path_only(path)


def display_name(path: Path) -> str:
    resolved = path.resolve()
    if resolved.is_relative_to(REPO_ROOT):
        return str(resolved.relative_to(REPO_ROOT))
    return str(path)


def count_paths(targets: Iterable[Path]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for path in iter_files(targets):
        found = count_file(path) if is_python_file(path) else count_path_only(path)
        if found:
            counts[display_name(path)] = found
    return counts


def default_targets() -> list[Path]:
    return [REPO_ROOT / name for name in DEFAULT_ROOTS if (REPO_ROOT / name).is_dir()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="비ASCII 식별자 검사기 (CLAUDE.md 참조)")
    parser.add_argument("paths", nargs="*", type=Path, help="검사할 파일이나 디렉터리")
    args = parser.parse_args(argv)

    targets = list(args.paths) or default_targets()
    counts = count_paths(targets)
    for name, count in sorted(counts.items()):
        print(f"{name}: 비ASCII 식별자 {count}")
    print(f"위반 파일 {len(counts)}")
    return 1 if counts else 0


if __name__ == "__main__":
    sys.exit(main())
