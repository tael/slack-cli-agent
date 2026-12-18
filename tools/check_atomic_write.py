"""Atomic file replacement is written once, in storage.atomic_file.write_text_atomic.

A hand-rolled "write a temp file, then rename it over the target" drifts from
the shared one in staging name, permissions and cleanup on failure.
"""

from __future__ import annotations

import ast
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_ROOTS = ("src", "tests", "tools")

SKIP_DIRS = frozenset({"__pycache__", ".venv", "node_modules"})

ALLOWED = frozenset(
    {
        "src/slack_cli_agent/storage/atomic_file.py",
        # A hook run by the bare interpreter: it may import nothing outside the stdlib.
        "src/slack_cli_agent/guard/plan_start.py",
        "tools/check_atomic_write.py",
    }
)

MESSAGE = "임시 파일 쓰기 뒤 교체는 storage.atomic_file.write_text_atomic 을 쓴다"

_WRITE_METHODS = frozenset({"write_text", "write_bytes"})
_MOVE_FUNCTIONS = frozenset({"replace", "rename", "move"})
_MOVE_OWNERS = frozenset({"os", "shutil"})
_STAGING_FACTORIES = frozenset({"mkstemp", "NamedTemporaryFile"})
_Scope = ast.Module | ast.FunctionDef | ast.AsyncFunctionDef


def _dump(node: ast.AST) -> str:
    return ast.dump(node)


def _calls_in_scope(scope: _Scope) -> Iterator[ast.Call]:
    """Calls of this scope, without those of nested functions (own scopes)."""
    stack: list[ast.AST] = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if isinstance(node, ast.Call):
            yield node
        stack.extend(ast.iter_child_nodes(node))


def _opens_for_write(call: ast.Call) -> bool:
    mode = ""
    args = call.args[1:] if isinstance(call.func, ast.Name) else call.args
    if args and isinstance(args[0], ast.Constant) and isinstance(args[0].value, str):
        mode = args[0].value
    for keyword in call.keywords:
        if keyword.arg == "mode" and isinstance(keyword.value, ast.Constant):
            mode = str(keyword.value.value)
    return any(flag in mode for flag in "wxa")


def _written_target(call: ast.Call) -> ast.AST | None:
    func = call.func
    if isinstance(func, ast.Attribute):
        if func.attr in _WRITE_METHODS:
            return func.value
        if func.attr == "open" and _opens_for_write(call):
            return func.value
    elif isinstance(func, ast.Name) and func.id == "open" and call.args and _opens_for_write(call):
        return call.args[0]
    return None


def _moved_source(call: ast.Call) -> ast.AST | None:
    func = call.func
    if not isinstance(func, ast.Attribute) or func.attr not in _MOVE_FUNCTIONS:
        return None
    if isinstance(func.value, ast.Name) and func.value.id in _MOVE_OWNERS:
        return call.args[0] if call.args else None
    if func.attr in {"replace", "rename"} and len(call.args) == 1 and not call.keywords:
        return func.value
    return None


def _is_staging_factory(call: ast.Call) -> bool:
    func = call.func
    name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
    return name in _STAGING_FACTORIES


def _scopes(tree: ast.Module) -> Iterator[_Scope]:
    yield tree
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            yield node


def _scope_offences(scope: _Scope) -> list[int]:
    calls = list(_calls_in_scope(scope))
    written = {_dump(t) for c in calls if (t := _written_target(c)) is not None}
    moves = [(c, src) for c in calls if (src := _moved_source(c)) is not None]
    lines = [c.lineno for c, src in moves if _dump(src) in written]
    if not lines and moves and any(_is_staging_factory(c) for c in calls):
        lines = [moves[0][0].lineno]
    return lines


def offenders(roots: Iterable[Path], base: Path, allowed: frozenset[str] = ALLOWED) -> list[str]:
    found: list[str] = []
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            if SKIP_DIRS.intersection(path.relative_to(root).parts):
                continue
            rel = path.resolve().relative_to(base.resolve()).as_posix()
            if rel in allowed:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for scope in _scopes(tree):
                found.extend(f"{rel}:{line}: {MESSAGE}" for line in _scope_offences(scope))
    return found


def main() -> int:
    found = offenders([REPO_ROOT / r for r in DEFAULT_ROOTS], REPO_ROOT)
    for line in found:
        print(line)
    print(f"위반 {len(found)}")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
