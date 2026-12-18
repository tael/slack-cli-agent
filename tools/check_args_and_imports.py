"""Argument count and function-level import ratchet.

PLR0913 (more than LIMIT arguments) is kept per function and PLC0415 (import
outside the top of the module) per file, both over src. What already exceeds is
listed in the baseline file with its current value and may only shrink. --update
only lowers entries; adding or raising one is a hand edit that shows up in review.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_ROOTS = ("src",)

BASELINE = REPO_ROOT / "tools" / "args_and_imports_baseline.json"

LIMIT = 5

RULE_ARGS = "PLR0913"
RULE_IMPORTS = "PLC0415"

_ARGS_MESSAGE = re.compile(r"\((?P<count>\d+) > \d+\)")

Measured = dict[str, dict[str, int]]


def _ruff(rule: str, roots: Iterable[Path], limit: int) -> list[dict[str, Any]]:
    command = [
        sys.executable, "-m", "ruff", "check", "--isolated", "--select", rule,
        "--config", f"lint.pylint.max-args={limit}",
        "--output-format", "json", "--exit-zero", "--quiet",
        *(str(r) for r in roots),
    ]
    proc = subprocess.run(command, capture_output=True, text=True, check=True, timeout=300)
    findings: list[dict[str, Any]] = json.loads(proc.stdout or "[]")
    return findings


def _qualified_names(path: Path) -> dict[int, str]:
    """Line of each function's def -> dotted name (Class.method, outer.inner)."""
    names: dict[int, str] = {}

    def walk(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names[node.lineno] = prefix + node.name
                walk(node.body, prefix + node.name + ".")
            elif isinstance(node, ast.ClassDef):
                walk(node.body, prefix + node.name + ".")

    walk(ast.parse(path.read_text(encoding="utf-8")).body, "")
    return names


def _relative(item: Mapping[str, object], base: Path) -> str:
    return Path(str(item["filename"])).resolve().relative_to(base.resolve()).as_posix()


def measure(roots: Iterable[Path], base: Path, limit: int = LIMIT) -> Measured:
    """{"PLR0913": {"path::qualname": args}, "PLC0415": {"path": count}}."""
    roots = list(roots)
    wide: dict[str, int] = {}
    cache: dict[str, dict[int, str]] = {}
    items = sorted(_ruff(RULE_ARGS, roots, limit), key=lambda i: (str(i["filename"]), i["location"]["row"]))
    for item in items:
        matched = _ARGS_MESSAGE.search(str(item["message"]))
        if not matched:
            continue
        rel = _relative(item, base)
        names = cache.setdefault(rel, _qualified_names(Path(str(item["filename"]))))
        name = names.get(item["location"]["row"], f"line{item['location']['row']}")
        key = f"{rel}::{name}"
        n = 2
        while key in wide:
            key = f"{rel}::{name}#{n}"
            n += 1
        wide[key] = int(matched["count"])
    lazy = Counter(_relative(item, base) for item in _ruff(RULE_IMPORTS, roots, limit))
    return {RULE_ARGS: wide, RULE_IMPORTS: dict(sorted(lazy.items()))}


_WHAT = {
    RULE_ARGS: ("인자", "함수의 인자를 줄이거나 묶음 객체로 받는다"),
    RULE_IMPORTS: ("함수 안 import", "import 를 모듈 최상단으로 옮긴다"),
}


def compare(measured: Mapping[str, Mapping[str, int]], baseline: Mapping[str, Mapping[str, int]]) -> list[str]:
    problems = []
    for rule, (what, advice) in _WHAT.items():
        now, allowed = measured.get(rule, {}), baseline.get(rule, {})
        for key, value in now.items():
            limit = allowed.get(key)
            if limit is None:
                problems.append(f"[{rule}] {key}: {what} {value} 개가 새로 생겼다. {advice}")
            elif value > limit:
                problems.append(f"[{rule}] {key}: {what}가 기준선 {limit} 에서 {value} 로 늘었다. {advice}")
        for key, limit in allowed.items():
            current = now.get(key)
            if current is None or current < limit:
                shown = current if current is not None else "0"
                problems.append(f"[{rule}] {key}: 기준선 {limit} 이 실제 {shown} 보다 높다. --update 로 낮춘다")
    return problems


def tightened(measured: Mapping[str, Mapping[str, int]], baseline: Mapping[str, Mapping[str, int]]) -> Measured:
    """Baseline lowered to the measured values; entries are never added or raised."""
    lowered: Measured = {}
    for rule in (RULE_ARGS, RULE_IMPORTS):
        now = measured.get(rule, {})
        lowered[rule] = {key: min(limit, now[key]) for key, limit in baseline.get(rule, {}).items() if key in now}
    return lowered


def load(path: Path) -> Measured:
    if not path.exists():
        return {}
    measured: Measured = json.loads(path.read_text(encoding="utf-8"))
    return measured


def save(path: Path, baseline: Mapping[str, Mapping[str, int]]) -> None:
    body = {rule: dict(sorted(entries.items())) for rule, entries in baseline.items()}
    path.write_text(json.dumps(body, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--update", action="store_true", help="기준선을 실측값으로 낮춘다. 추가·상향은 하지 않는다")
    parser.add_argument("--init", action="store_true", help="기준선 파일이 없을 때 실측값으로 처음 만든다")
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
