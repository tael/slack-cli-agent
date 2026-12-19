"""Test hygiene ratchet.

Counts, per file under tests/unit, the time.sleep calls and the subprocess uses
(imports and calls). What a file already has is listed in the baseline file and
may only shrink: a larger count in any file or kind fails with file:line
positions. --update-baseline only lowers entries; it never adds or raises one.
String literals and comments are not code, so the ast walk ignores them.
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from collections.abc import Mapping
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_ROOT = "tests/unit"

BASELINE = REPO_ROOT / "tools" / "test_hygiene_baseline.json"

KIND_SLEEP = "sleep"
KIND_SUBPROCESS = "subprocess"

KINDS = (KIND_SLEEP, KIND_SUBPROCESS)

SKIP_DIRS = frozenset({"__pycache__", ".venv", "node_modules"})

Counts = dict[str, int]
Baseline = dict[str, Counts]
Hits = dict[str, list[int]]

_ADVICE = {
    KIND_SLEEP: "실시계 sleep 을 Event 순서화나 주입한 시계로 바꾼다",
    KIND_SUBPROCESS: "subprocess 를 쓰지 않고 함수를 직접 호출하거나 가짜 객체를 주입한다",
}


def _bound_names(tree: ast.Module) -> dict[str, str]:
    """Each name the module binds to a module or a member of one, with its dotted origin."""
    names: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.name if alias.asname else alias.name.partition(".")[0]
                names[alias.asname or bound] = bound
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for alias in node.names:
                names[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return names


def _qualified(call: ast.Call, names: Mapping[str, str]) -> str | None:
    func = call.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        module = names.get(func.value.id)
        return f"{module}.{func.attr}" if module else None
    if isinstance(func, ast.Name):
        return names.get(func.id)
    return None


def _imports_subprocess(node: ast.AST) -> bool:
    if isinstance(node, ast.Import):
        return any(alias.name.partition(".")[0] == "subprocess" for alias in node.names)
    if isinstance(node, ast.ImportFrom):
        return not node.level and (node.module or "").partition(".")[0] == "subprocess"
    return False


def scan_source(source: str) -> Hits:
    """Line numbers of each kind found in one source text."""
    tree = ast.parse(source)
    names = _bound_names(tree)
    hits: Hits = {kind: [] for kind in KINDS}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if _imports_subprocess(node):
                hits[KIND_SUBPROCESS].append(node.lineno)
        elif isinstance(node, ast.Call):
            target = _qualified(node, names)
            if target == "time.sleep":
                hits[KIND_SLEEP].append(node.lineno)
            elif target is not None and target.partition(".")[0] == "subprocess":
                hits[KIND_SUBPROCESS].append(node.lineno)
    return {kind: sorted(lines) for kind, lines in hits.items()}


def scan_tree(root: Path, base: Path) -> dict[str, Hits]:
    """{path relative to base: hits}, files without any hit left out."""
    found: dict[str, Hits] = {}
    for path in sorted(root.rglob("*.py")):
        if SKIP_DIRS.intersection(path.relative_to(root).parts):
            continue
        hits = scan_source(path.read_text(encoding="utf-8"))
        if any(hits.values()):
            found[path.resolve().relative_to(base.resolve()).as_posix()] = hits
    return found


def to_counts(found: Mapping[str, Hits]) -> Baseline:
    return {key: {kind: len(hits[kind]) for kind in KINDS if hits[kind]} for key, hits in found.items()}


def compare(found: Mapping[str, Hits], baseline: Mapping[str, Mapping[str, int]]) -> tuple[list[str], list[str]]:
    """(violations, shrunk): violations are growth with positions, shrunk are lowered entries."""
    problems: list[str] = []
    shrunk: list[str] = []
    for key in sorted(set(found) | set(baseline)):
        for kind in KINDS:
            lines = found.get(key, {}).get(kind, [])
            limit = baseline.get(key, {}).get(kind, 0)
            if len(lines) > limit:
                where = ", ".join(f"{key}:{n}" for n in lines)
                grown = f"기준선 {limit} 건에서 {len(lines)} 건으로 늘었다"
                problems.append(f"[{kind}] {key}: {grown} ({where}). {_ADVICE[kind]}")
            elif len(lines) < limit:
                shrunk.append(f"[{kind}] {key}: 기준선 {limit} 건, 실제 {len(lines)} 건")
    return problems, shrunk


def tightened(found: Mapping[str, Hits], baseline: Mapping[str, Mapping[str, int]]) -> Baseline:
    """Baseline lowered to the measured counts; entries are never added or raised."""
    now = to_counts(found)
    lowered: Baseline = {}
    for key, limits in baseline.items():
        kept = {kind: min(limit, now.get(key, {}).get(kind, 0)) for kind, limit in limits.items()}
        kept = {kind: count for kind, count in kept.items() if count}
        if kept:
            lowered[key] = kept
    return lowered


def load(path: Path) -> Baseline:
    if not path.exists():
        return {}
    data: Baseline = json.loads(path.read_text(encoding="utf-8"))
    return data


def save(path: Path, baseline: Mapping[str, Mapping[str, int]]) -> None:
    body = {key: dict(baseline[key]) for key in sorted(baseline)}
    path.write_text(json.dumps(body, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run(root: Path, base: Path, baseline_path: Path, *, update: bool, init: bool) -> int:
    found = scan_tree(root, base)
    if init:
        save(baseline_path, to_counts(found))
    baseline = load(baseline_path)
    if update:
        save(baseline_path, tightened(found, baseline))
        baseline = load(baseline_path)
    problems, shrunk = compare(found, baseline)
    for line in problems:
        print(line)
    if shrunk:
        for line in shrunk:
            print(line)
        print("기준선보다 줄었다. python3 tools/check_test_hygiene.py --update-baseline 로 낮춘다")
    print(f"위반 {len(problems)}")
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    lower = "기준선을 실측값으로 낮춘다. 추가·상향은 하지 않는다"
    parser.add_argument("--update-baseline", action="store_true", help=lower)
    parser.add_argument("--init", action="store_true", help="기준선 파일을 실측값으로 처음 만든다")
    args = parser.parse_args(argv)
    return run(REPO_ROOT / DEFAULT_ROOT, REPO_ROOT, BASELINE, update=args.update_baseline, init=args.init)


if __name__ == "__main__":
    sys.exit(main())
