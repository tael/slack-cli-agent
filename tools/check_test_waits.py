"""Test wait ratchet.

Counts, per test file, the waits that depend on the real clock or on a child
process that may never end: sleeps with a delay, loops that sleep (polling) and
blocking subprocess calls with no timeout. What a file already has is listed in
the baseline file and may only shrink. --update only lowers entries; adding or
raising one is a hand edit that shows up in review.

A loop that sleeps counts once as a poll, and its sleeps are not counted again.
A sleep of literal 0 yields the scheduler and is not a wait.
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_ROOTS = ("tests",)

BASELINE = REPO_ROOT / "tools" / "test_waits_baseline.json"

RULE_SLEEP = "sleep"
RULE_POLL = "poll"
RULE_SUBPROCESS = "subprocess-no-timeout"

RULES = (RULE_SLEEP, RULE_POLL, RULE_SUBPROCESS)

SKIP_DIRS = frozenset({"__pycache__", ".venv", "node_modules"})

_SLEEPS = frozenset({"time.sleep", "asyncio.sleep"})
_BLOCKING = frozenset({"subprocess.run", "subprocess.call", "subprocess.check_call", "subprocess.check_output"})

Measured = dict[str, dict[str, int]]

_ADVICE = {
    RULE_SLEEP: "실시계 sleep 을 Event 순서화나 주입한 시계로 바꾼다",
    RULE_POLL: "sleep 하는 반복 대신 Event·조건 대기를 쓴다",
    RULE_SUBPROCESS: "subprocess 호출에 timeout 을 붙인다",
}


def _imported_names(tree: ast.Module) -> dict[str, str]:
    """Each name the module binds to a module or a function of one, with what it stands for."""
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


def _is_zero(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and node.value == 0


def _own_nodes(body: list[ast.stmt]) -> Iterator[ast.AST]:
    """Nodes of a loop body, without entering nested functions or classes."""
    stack: list[ast.AST] = list(body)
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            stack.extend(ast.iter_child_nodes(node))


def _is_real_sleep(call: ast.Call, names: Mapping[str, str]) -> bool:
    return _qualified(call, names) in _SLEEPS and not (call.args and _is_zero(call.args[0]))


def _lacks_timeout(call: ast.Call) -> bool:
    return not any(kw.arg is None or kw.arg == "timeout" for kw in call.keywords)


def count_file(source: str) -> dict[str, int]:
    tree = ast.parse(source)
    names = _imported_names(tree)
    counts = dict.fromkeys(RULES, 0)
    looped: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            sleeps = [n for n in _own_nodes(node.body) if isinstance(n, ast.Call) and _is_real_sleep(n, names)]
            if sleeps:
                looped.update(id(n) for n in sleeps)
                counts[RULE_POLL] += 1
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if _is_real_sleep(node, names) and id(node) not in looped:
            counts[RULE_SLEEP] += 1
        elif _qualified(node, names) in _BLOCKING and _lacks_timeout(node):
            counts[RULE_SUBPROCESS] += 1
    return counts


def measure(roots: Iterable[Path], base: Path) -> Measured:
    """{rule: {path relative to base: count}}, files with a zero count left out."""
    found: Measured = {rule: {} for rule in RULES}
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            if SKIP_DIRS.intersection(path.relative_to(root).parts):
                continue
            key = path.resolve().relative_to(base.resolve()).as_posix()
            for rule, count in count_file(path.read_text(encoding="utf-8")).items():
                if count:
                    found[rule][key] = count
    return found


def compare(measured: Mapping[str, Mapping[str, int]], baseline: Mapping[str, Mapping[str, int]]) -> list[str]:
    problems = []
    for rule in RULES:
        now, allowed = measured.get(rule, {}), baseline.get(rule, {})
        for key, count in now.items():
            limit = allowed.get(key)
            if limit is None:
                problems.append(f"[{rule}] {key}: {count} 건이 새로 생겼다. {_ADVICE[rule]}")
            elif count > limit:
                problems.append(f"[{rule}] {key}: 기준선 {limit} 건에서 {count} 건으로 늘었다. {_ADVICE[rule]}")
        for key, limit in allowed.items():
            current = now.get(key)
            if current is None or current < limit:
                now_count = current or 0
                problems.append(f"[{rule}] {key}: 기준선 {limit} 건이 실제 {now_count} 건보다 높다. --update 로 낮춘다")
    return problems


def tightened(measured: Mapping[str, Mapping[str, int]], baseline: Mapping[str, Mapping[str, int]]) -> Measured:
    """Baseline lowered to the measured counts; entries are never added or raised."""
    lowered: Measured = {}
    for rule in RULES:
        now = measured.get(rule, {})
        lowered[rule] = {key: min(limit, now[key]) for key, limit in baseline.get(rule, {}).items() if key in now}
    return lowered


def load(path: Path) -> Measured:
    if not path.exists():
        return {}
    measured: Measured = json.loads(path.read_text(encoding="utf-8"))
    return measured


def save(path: Path, baseline: Mapping[str, Mapping[str, int]]) -> None:
    body = {rule: dict(sorted(baseline.get(rule, {}).items())) for rule in RULES}
    path.write_text(json.dumps(body, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--update", action="store_true", help="기준선을 실측값으로 낮춘다. 추가·상향은 하지 않는다")
    parser.add_argument("--init", action="store_true", help="기준선 파일을 실측값으로 처음 만든다")
    args = parser.parse_args(argv)
    measured = measure([REPO_ROOT / r for r in DEFAULT_ROOTS], REPO_ROOT)
    if args.init:
        save(BASELINE, measured)
    baseline = load(BASELINE)
    if args.update:
        save(BASELINE, tightened(measured, baseline))
        baseline = load(BASELINE)
    problems = compare(measured, baseline)
    for line in problems:
        print(line)
    print(f"위반 {len(problems)}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
