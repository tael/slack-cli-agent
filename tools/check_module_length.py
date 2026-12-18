"""Module length ratchet.

New modules may not exceed LIMIT lines. Modules already over it are listed in
the baseline file with their current length and may only shrink. --update only
lowers entries; adding or raising one is a hand edit that shows up in review.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_ROOTS = ("src", "tests", "tools")

BASELINE = REPO_ROOT / "tools" / "module_length_baseline.json"

LIMIT = 1000

SKIP_DIRS = frozenset({"__pycache__", ".venv", "node_modules"})


def measure(roots: Iterable[Path], base: Path, limit: int = LIMIT) -> dict[str, int]:
    """Python modules over `limit` lines, keyed by path relative to `base`."""
    found: dict[str, int] = {}
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            if SKIP_DIRS.intersection(path.relative_to(root).parts):
                continue
            with path.open("rb") as handle:
                lines = sum(1 for _ in handle)
            if lines > limit:
                found[path.resolve().relative_to(base.resolve()).as_posix()] = lines
    return found


def compare(measured: Mapping[str, int], baseline: Mapping[str, int], limit: int = LIMIT) -> list[str]:
    problems = []
    for key, lines in measured.items():
        allowed = baseline.get(key)
        if allowed is None:
            problems.append(f"{key}: {lines} 줄이 상한 {limit} 을 넘는다. 모듈을 나눈다")
        elif lines > allowed:
            problems.append(f"{key}: 기준선 {allowed} 줄에서 {lines} 줄로 늘었다. 늘린 만큼 다른 모듈로 옮긴다")
    for key, allowed in baseline.items():
        current = measured.get(key)
        if current is None or current < allowed:
            now = current if current is not None else f"{limit} 이하"
            problems.append(f"{key}: 기준선 {allowed} 줄이 실제 {now} 보다 높다. --update 로 낮춘다")
    return problems


def tightened(measured: Mapping[str, int], baseline: Mapping[str, int]) -> dict[str, int]:
    """Baseline lowered to the measured lengths; entries are never added or raised."""
    return {key: min(allowed, measured[key]) for key, allowed in baseline.items() if key in measured}


def load(path: Path) -> dict[str, int]:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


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
