"""Import cycle check.

Builds the module graph of the package from its import statements, function-level
ones included (a lazy import still runs, and a cycle through one is a cycle the
loader hides until a call), and fails on any strongly connected component of
more than one module. Imports under `if TYPE_CHECKING:` are left out: they never
run. A dynamic import by name (importlib.import_module) is not an edge.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

PACKAGE_ROOT = REPO_ROOT / "src"

PACKAGE = "slack_cli_agent"

SKIP_DIRS = frozenset({"__pycache__"})


def module_names(root: Path, package: str) -> dict[str, tuple[Path, bool]]:
    """dotted module name -> (file, is a package __init__)."""
    found: dict[str, tuple[Path, bool]] = {}
    for path in sorted((root / package).rglob("*.py")):
        parts = list(path.relative_to(root).with_suffix("").parts)
        if SKIP_DIRS.intersection(parts):
            continue
        is_init = parts[-1] == "__init__"
        if is_init:
            parts = parts[:-1]
        found[".".join(parts)] = (path, is_init)
    return found


def _is_type_checking(test: ast.expr) -> bool:
    return "TYPE_CHECKING" in ast.unparse(test)


def _runtime_imports(body: list[ast.stmt]) -> list[ast.Import | ast.ImportFrom]:
    found: list[ast.Import | ast.ImportFrom] = []
    for node in body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            found.append(node)
        elif isinstance(node, ast.If):
            if not _is_type_checking(node.test):
                found.extend(_runtime_imports(node.body))
            found.extend(_runtime_imports(node.orelse))
        elif isinstance(node, ast.Try):
            for part in (node.body, *(h.body for h in node.handlers), node.orelse, node.finalbody):
                found.extend(_runtime_imports(part))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.With, ast.For, ast.While)):
            found.extend(_runtime_imports(node.body))
    return found


def _targets(node: ast.Import | ast.ImportFrom, name: str, is_init: bool) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    package_parts = name.split(".") if is_init else name.split(".")[:-1]
    if node.level:
        package_parts = package_parts[: len(package_parts) - node.level + 1]
        base = ".".join([*package_parts, *([node.module] if node.module else [])])
    else:
        base = node.module or ""
    return [base, *(f"{base}.{alias.name}" for alias in node.names)]


def build_graph(root: Path, package: str) -> dict[str, set[str]]:
    modules = module_names(root, package)
    graph: dict[str, set[str]] = {}
    for name, (path, is_init) in modules.items():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        edges = {t for node in _runtime_imports(tree.body) for t in _targets(node, name, is_init) if t in modules}
        graph[name] = edges - {name}
    return graph


def strongly_connected(graph: dict[str, set[str]]) -> list[list[str]]:
    """Components of more than one module (Tarjan, iterative), sorted."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    found: list[list[str]] = []
    counter = 0
    for root in graph:
        if root in index:
            continue
        work: list[tuple[str, list[str]]] = [(root, sorted(graph[root]))]
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        while work:
            node, pending = work[-1]
            if pending:
                nxt = pending.pop()
                if nxt not in index:
                    index[nxt] = low[nxt] = counter
                    counter += 1
                    stack.append(nxt)
                    on_stack.add(nxt)
                    work.append((nxt, sorted(graph[nxt])))
                elif nxt in on_stack:
                    low[node] = min(low[node], index[nxt])
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index[node]:
                component = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == node:
                        break
                if len(component) > 1:
                    found.append(sorted(component))
    return sorted(found)


def find_cycles(root: Path, package: str) -> list[list[str]]:
    return strongly_connected(build_graph(root, package))


def main() -> int:
    cycles = find_cycles(PACKAGE_ROOT, PACKAGE)
    for component in cycles:
        print("import 순환: " + " <-> ".join(component))
    print(f"위반 {len(cycles)}")
    return 1 if cycles else 0


if __name__ == "__main__":
    sys.exit(main())
