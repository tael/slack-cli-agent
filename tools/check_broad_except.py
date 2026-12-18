"""Broad except ratchet.

Counts handlers that catch `Exception`, `BaseException` or everything (bare
`except:`) per file over src and compares the counts with the baseline file. A
count may not rise and a file missing from the baseline may not gain one. What
is allowed to stay broad is the boundary list in docs/coding-rules.md; inside
the code a handler narrows to the exceptions its try block can raise. --update
only lowers entries; adding or raising one is a hand edit that shows up in review.
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from collections import Counter
from collections.abc import Iterable, Mapping
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_ROOTS = ("src",)

BASELINE = REPO_ROOT / "tools" / "broad_except_baseline.json"

SKIP_DIRS = frozenset({"__pycache__", ".venv", "node_modules"})

BROAD_NAMES = frozenset({"Exception", "BaseException"})


def _aliases(tree: ast.AST) -> frozenset[str]:
    """Names bound to a broad exception by a plain assignment, such as `Broad = Exception`."""
    found = set(BROAD_NAMES)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Name) and node.value.id in found:
            found.update(target.id for target in node.targets if isinstance(target, ast.Name))
    return frozenset(found)


def _is_broad(handler: ast.ExceptHandler, names: frozenset[str]) -> bool:
    if handler.type is None:
        return True
    caught = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(
        (isinstance(node, ast.Name) and node.id in names)
        or (isinstance(node, ast.Attribute) and node.attr in BROAD_NAMES)
        for node in caught
    )


def count_file(path: Path) -> int:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names = _aliases(tree)
    return sum(1 for node in ast.walk(tree) if isinstance(node, ast.ExceptHandler) and _is_broad(node, names))


def measure(roots: Iterable[Path], base: Path) -> dict[str, int]:
    """Broad handler count per file, keyed by path relative to `base`; zero counts are left out."""
    found: Counter[str] = Counter()
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            if SKIP_DIRS.intersection(path.relative_to(root).parts):
                continue
            count = count_file(path)
            if count:
                found[path.resolve().relative_to(base.resolve()).as_posix()] = count
    return dict(found)


def compare(measured: Mapping[str, int], baseline: Mapping[str, int]) -> list[str]:
    problems = []
    for key, now in measured.items():
        allowed = baseline.get(key, 0)
        if now > allowed:
            problems.append(
                f"{key}: `except Exception` 이 기준선 {allowed} 건에서 {now} 건으로 늘었다. "
                "try 블록이 던지는 구체 예외로 좁힌다. 턴 경계·워커 루프 같은 허용 경계라면 "
                "docs/coding-rules.md 의 경계 목록에 근거를 두고 기준선을 손으로 올려 검토에 보이게 한다"
            )
    for key, allowed in baseline.items():
        now = measured.get(key, 0)
        if now < allowed:
            problems.append(f"{key}: 기준선 {allowed} 이 실제 {now} 보다 높다. --update 로 낮춘다")
    return problems


def tightened(measured: Mapping[str, int], baseline: Mapping[str, int]) -> dict[str, int]:
    """Baseline lowered to the measured counts; entries are never added or raised."""
    result = {}
    for key, allowed in baseline.items():
        now = measured.get(key, 0)
        if now:
            result[key] = min(allowed, now)
    return result


def load(path: Path) -> dict[str, int]:
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {key: int(value) for key, value in raw.items()}


def save(path: Path, baseline: Mapping[str, int]) -> None:
    path.write_text(json.dumps(dict(sorted(baseline.items())), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--update", action="store_true", help="기준선을 실측값으로 낮춘다. 추가·상향은 하지 않는다")
    args = parser.parse_args(argv)
    measured = measure([REPO_ROOT / r for r in DEFAULT_ROOTS], REPO_ROOT)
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
