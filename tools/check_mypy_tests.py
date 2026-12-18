"""Type check ratchet for tests.

Runs mypy over src and tests in one pass. src must stay free of errors. What
tests, and the tools modules they import, already have is listed per file in the baseline file and may only shrink;
a file missing from the baseline must have no errors. --update only lowers
entries; adding or raising one is a hand edit that shows up in review.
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

BASELINE = REPO_ROOT / "tools" / "mypy_tests_baseline.json"

SRC_PREFIX = "src/"

MISSING_TOOL = 69

MYPY_ARGS = ("mypy", "--platform", "darwin", "--no-pretty", "--no-color-output", "src", "tests")

_ERROR_LINE = re.compile(r"^(?P<path>[^\s:]+\.pyi?):(?:\d+:)*\s*error: ")
_FATAL_LINE = re.compile(r"^(?:[^\s:]+: )?error: |errors prevented further checking")

Counts = dict[str, int]


def parse(output: Iterable[str]) -> tuple[Counts, list[str]]:
    """Error count per file, and the lines that stop mypy before it checks anything."""
    counts: Counts = {}
    fatal: list[str] = []
    for line in output:
        match = _ERROR_LINE.match(line)
        if match:
            counts[match["path"]] = counts.get(match["path"], 0) + 1
        elif _FATAL_LINE.search(line):
            fatal.append(line)
    return counts, fatal


def compare(counts: Mapping[str, int], baseline: Mapping[str, int]) -> list[str]:
    problems = []
    for key, count in sorted(counts.items()):
        if key.startswith(SRC_PREFIX):
            problems.append(f"{key}: src 에 타입 오류 {count} 건이 있다. src 는 0 건이어야 한다")
            continue
        limit = baseline.get(key)
        if limit is None:
            problems.append(f"{key}: 타입 오류 {count} 건이 새로 생겼다. 새 파일은 0 건이어야 한다")
        elif count > limit:
            problems.append(f"{key}: 기준선 {limit} 건에서 {count} 건으로 늘었다")
    for key, limit in sorted(baseline.items()):
        count = counts.get(key, 0)
        if count < limit:
            problems.append(f"{key}: 기준선 {limit} 건이 실제 {count} 건보다 높다. --update 로 낮춘다")
    return problems


def tightened(counts: Mapping[str, int], baseline: Mapping[str, int]) -> Counts:
    """Baseline lowered to the measured counts; entries are never added or raised."""
    return {key: min(limit, counts[key]) for key, limit in baseline.items() if counts.get(key)}


def load(path: Path) -> Counts:
    if not path.exists():
        return {}
    loaded: Counts = json.loads(path.read_text(encoding="utf-8"))
    return loaded


def save(path: Path, baseline: Mapping[str, int]) -> None:
    path.write_text(json.dumps(dict(sorted(baseline.items())), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run_mypy() -> list[str]:
    done = subprocess.run(
        ["uv", "run", "--no-sync", *MYPY_ARGS], cwd=REPO_ROOT, capture_output=True, text=True, check=False, timeout=900
    )
    return done.stdout.splitlines() + done.stderr.splitlines()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--update", action="store_true", help="기준선을 실측값으로 낮춘다. 추가·상향은 하지 않는다")
    parser.add_argument("--init", action="store_true", help="기준선 파일을 실측값으로 처음 만든다")
    args = parser.parse_args(argv)
    probe = subprocess.run(
        ["uv", "run", "--no-sync", "mypy", "--version"], cwd=REPO_ROOT, capture_output=True, check=False, timeout=60
    )
    if probe.returncode != 0:
        print("mypy 를 실행하지 못했다. uv sync --extra dev 를 먼저 실행한다")
        return MISSING_TOOL
    counts, fatal = parse(run_mypy())
    if fatal:
        print("\n".join(fatal))
        print("mypy 가 검사를 끝내지 못했다")
        return 1
    if args.init:
        save(BASELINE, {k: v for k, v in counts.items() if not k.startswith(SRC_PREFIX)})
    baseline = load(BASELINE)
    if args.update:
        save(BASELINE, tightened(counts, baseline))
        baseline = load(BASELINE)
    problems = compare(counts, baseline)
    for line in problems:
        print(line)
    print(f"위반 {len(problems)}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
