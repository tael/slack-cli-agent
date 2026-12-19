#!/usr/bin/env python3
"""Map changed files to the tests/unit files that cover them.

Tier 1 is tests/unit/test_<module>.py. Tier 2 is every tests/unit file that
imports the changed module in an import statement, at any depth, so an import
inside a function counts and a mention in a string does not.
"""

from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_PREFIX = "src/"
DEFAULT_LIMIT = 8


def module_name(path: str) -> str | None:
    """Dotted name of a src file, or None when the path is not a src module."""
    if not path.startswith(SRC_PREFIX) or not path.endswith(".py"):
        return None
    parts = path[len(SRC_PREFIX) : -len(".py")].split("/")
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts) if parts else None


def imported_names(source: str) -> set[str]:
    """Every module name a file imports, plus the from-import member paths."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module)
            # `from pkg import mod` may import a submodule.
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def pick(changed: list[str], root: Path = REPO_ROOT, limit: int = DEFAULT_LIMIT) -> tuple[list[str], list[str]]:
    """Return (picked, dropped) test paths relative to root, picked capped at limit."""
    unit = root / "tests" / "unit"
    tier1: list[str] = []
    wanted: set[str] = set()
    for path in changed:
        if path.startswith("tests/unit/test_") and path.endswith(".py") and (root / path).is_file():
            tier1.append(path)
            continue
        name = module_name(path)
        if name is None:
            continue
        wanted.add(name)
        candidate = f"tests/unit/test_{name.rsplit('.', 1)[-1]}.py"
        if (root / candidate).is_file():
            tier1.append(candidate)
    tier1 = list(dict.fromkeys(tier1))
    tier2: list[str] = []
    if wanted:
        for test_file in sorted(unit.glob("test_*.py")):
            rel = test_file.relative_to(root).as_posix()
            if rel in tier1:
                continue
            if imported_names(test_file.read_text(encoding="utf-8")) & wanted:
                tier2.append(rel)
    ordered = tier1 + tier2
    return ordered[:limit], ordered[limit:]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="*", help="changed file paths relative to the repo root")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="most test files to print")
    args = parser.parse_args(argv)
    picked, dropped = pick(args.files, limit=args.limit)
    if dropped:
        print(f"상한 {args.limit}개를 넘어 {len(dropped)}개를 뺐다: {' '.join(dropped)}", file=sys.stderr)
    print(" ".join(picked))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
