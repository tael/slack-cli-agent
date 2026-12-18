"""Suppression ratchet.

Counts `# noqa` and `# type: ignore` per file and rule code and compares the
counts with the baseline file. A count may not rise, and a suppression without
a reason after its code may not be added. A new suppression with a reason still
raises the count, so it is a hand edit of the baseline that shows up in review.
--update only lowers entries; it never adds or raises one.

A reason is any text after the code list, or a second comment after the
directive: `# noqa: BLE001 - the reply goes out without history`.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
import tokenize
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import NamedTuple

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_ROOTS = ("src", "tests", "tools")

BASELINE = REPO_ROOT / "tools" / "suppression_baseline.json"

SKIP_DIRS = frozenset({"__pycache__", ".venv", "node_modules"})

MIN_REASON_CHARS = 4

UNREADABLE = "unreadable"

NOQA = re.compile(
    r"^(?:ruff:\s*)?noqa(?![\w-])(?::\s*(?P<codes>[A-Z]+[0-9]+(?:\s*,?\s*[A-Z]+[0-9]+)*))?(?P<tail>.*)$",
    re.DOTALL,
)
TYPE_IGNORE = re.compile(r"^type:\s*ignore(?![\w-])(?:\[(?P<codes>[^\]]*)\])?(?P<tail>.*)$", re.DOTALL)
REASON_LEAD = re.compile(r"^[\s\-–—:,;]+")


class Counts(NamedTuple):
    total: int
    unreasoned: int


def _has_reason(tail: str) -> bool:
    text = REASON_LEAD.sub("", tail).strip()
    return len(text) >= MIN_REASON_CHARS and any(ch.isalpha() for ch in text)


def _directive(segment: str) -> tuple[str, list[str], str] | None:
    match = NOQA.match(segment)
    if match:
        codes = re.findall(r"[A-Z]+[0-9]+", match.group("codes") or "")
        return "noqa", codes or ["bare"], match.group("tail")
    match = TYPE_IGNORE.match(segment)
    if match:
        codes = [c.strip() for c in (match.group("codes") or "").split(",") if c.strip()]
        return "type-ignore", codes or ["bare"], match.group("tail")
    return None


def parse_comment(comment: str) -> list[tuple[str, bool]]:
    """(`kind:code`, has_reason) for each rule code suppressed by one comment token."""
    found: list[tuple[list[str], str]] = []
    for segment in comment.split("#")[1:]:
        parsed = _directive(segment.strip())
        if parsed is None:
            if found:
                found[-1] = (found[-1][0], found[-1][1] + " " + segment)
            continue
        kind, codes, tail = parsed
        found.append(([f"{kind}:{code}" for code in codes], tail))
    return [(key, _has_reason(tail)) for keys, tail in found for key in keys]


def count_file(path: Path) -> dict[str, Counts]:
    counts: dict[str, Counts] = {}
    source = path.read_text(encoding="utf-8")
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (tokenize.TokenError, SyntaxError):
        return {UNREADABLE: Counts(1, 1)}
    for token in tokens:
        if token.type != tokenize.COMMENT:
            continue
        for key, reasoned in parse_comment(token.string):
            old = counts.get(key, Counts(0, 0))
            counts[key] = Counts(old.total + 1, old.unreasoned + (0 if reasoned else 1))
    return counts


def measure(roots: Iterable[Path], base: Path) -> dict[str, Counts]:
    """Counts keyed by `path::kind:code`, path relative to `base`."""
    found: dict[str, Counts] = {}
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            if SKIP_DIRS.intersection(path.relative_to(root).parts):
                continue
            relative = path.resolve().relative_to(base.resolve()).as_posix()
            for key, counts in count_file(path).items():
                found[f"{relative}::{key}"] = counts
    return found


def compare(measured: Mapping[str, Counts], baseline: Mapping[str, Counts]) -> list[str]:
    problems = []
    for key, now in measured.items():
        if key.endswith(f"::{UNREADABLE}"):
            problems.append(f"{key}: 파일을 토큰으로 읽지 못해 억제를 셀 수 없다. 문법 오류를 고친다")
            continue
        allowed = baseline.get(key, Counts(0, 0))
        if now.unreasoned > allowed.unreasoned:
            problems.append(
                f"{key}: 사유 없는 억제가 {allowed.unreasoned} 건에서 {now.unreasoned} 건으로 늘었다. "
                "코드 뒤에 `- 사유` 를 적는다"
            )
        elif now.total > allowed.total:
            problems.append(
                f"{key}: 억제가 기준선 {allowed.total} 건에서 {now.total} 건으로 늘었다. "
                "억제 없이 고친다. 불가피하면 사유를 적고 기준선을 손으로 올려 검토에 보이게 한다"
            )
    for key, allowed in baseline.items():
        now = measured.get(key, Counts(0, 0))
        if now.total < allowed.total or now.unreasoned < allowed.unreasoned:
            problems.append(f"{key}: 기준선 {tuple(allowed)} 이 실제 {tuple(now)} 보다 높다. --update 로 낮춘다")
    return problems


def tightened(measured: Mapping[str, Counts], baseline: Mapping[str, Counts]) -> dict[str, Counts]:
    """Baseline lowered to the measured counts; entries are never added or raised."""
    result: dict[str, Counts] = {}
    for key, allowed in baseline.items():
        now = measured.get(key)
        if now is None:
            continue
        result[key] = Counts(min(allowed.total, now.total), min(allowed.unreasoned, now.unreasoned))
    return result


def load(path: Path) -> dict[str, Counts]:
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {key: Counts(value["total"], value["unreasoned"]) for key, value in raw.items()}


def save(path: Path, baseline: Mapping[str, Counts]) -> None:
    raw = {key: {"total": c.total, "unreasoned": c.unreasoned} for key, c in sorted(baseline.items())}
    path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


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
