"""Function complexity ratchet.

New functions may not exceed LIMIT. Functions already over it are listed in the
baseline file with their current score and may only go down. The baseline can
only be tightened by --update; raising an entry or adding one is a hand edit
that shows up in review.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_ROOTS = ("src", "tests", "tools")

BASELINE = REPO_ROOT / "tools" / "complexity_baseline.json"

LIMIT = 15

_MESSAGE = re.compile(r"`(?P<name>[^`]+)` is too complex \((?P<score>\d+) > \d+\)")


def measure(roots: Iterable[Path], base: Path, limit: int = LIMIT) -> dict[str, int]:
    """Functions over `limit`, keyed "path::name" relative to `base`."""
    command = [
        sys.executable, "-m", "ruff", "check", "--isolated", "--select", "C901",
        "--config", f"lint.mccabe.max-complexity={limit}",
        "--output-format", "json", "--exit-zero", "--quiet",
        *(str(r) for r in roots),
    ]
    proc = subprocess.run(command, capture_output=True, text=True, check=True)
    found: dict[str, int] = {}
    for item in sorted(json.loads(proc.stdout or "[]"), key=lambda i: (i["filename"], i["location"]["row"])):
        matched = _MESSAGE.search(item["message"])
        if not matched:
            continue
        rel = Path(item["filename"]).resolve().relative_to(base.resolve()).as_posix()
        key = f"{rel}::{matched['name']}"
        n = 2
        while key in found:
            key = f"{rel}::{matched['name']}#{n}"
            n += 1
        found[key] = int(matched["score"])
    return found


def compare(measured: Mapping[str, int], baseline: Mapping[str, int], limit: int = LIMIT) -> list[str]:
    problems = []
    for key, score in measured.items():
        allowed = baseline.get(key)
        if allowed is None:
            problems.append(f"{key}: 복잡도 {score} 가 상한 {limit} 을 넘는다. 함수를 나눈다")
        elif score > allowed:
            problems.append(f"{key}: 복잡도가 기준선 {allowed} 에서 {score} 로 늘었다")
    for key, allowed in baseline.items():
        current = measured.get(key)
        if current is None or current < allowed:
            now = current if current is not None else f"{limit} 이하"
            problems.append(f"{key}: 기준선 {allowed} 이 실제 {now} 보다 높다. --update 로 낮춘다")
    return problems


def tightened(measured: Mapping[str, int], baseline: Mapping[str, int]) -> dict[str, int]:
    """Baseline lowered to the measured scores; entries are never added or raised."""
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
