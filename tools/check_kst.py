"""Korea time is defined once, in slack_cli_agent.core.timezones.

A second definition can drift from the first (a named zone against a fixed
offset, or a different offset), and then two screens disagree on the time.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_ROOTS = ("src", "tests", "tools")

SKIP_DIRS = frozenset({"__pycache__", ".venv", "node_modules"})

ALLOWED = frozenset(
    {
        "src/slack_cli_agent/core/timezones.py",
        # A hook run by the bare interpreter: it may import nothing outside the stdlib.
        "src/slack_cli_agent/guard/plan_start.py",
        # Run without the package installed.
        "tools/backfill_thread_ledger.py",
        "tools/orchestration_replay.py",
        "tools/check_kst.py",
        "tools/measure_worker_cache_read.py",
        "tests/unit/test_kst_single_source.py",
    }
)

DEFINITION = re.compile(
    r"timezone\(\s*(?:dt\.)?timedelta\(\s*hours\s*=\s*\+?9\s*\)"
    r"|ZoneInfo\(\s*[\"']Asia/Seoul[\"']\s*\)"
)


def offenders(roots: Iterable[Path], base: Path, allowed: frozenset[str] = ALLOWED) -> list[str]:
    found = []
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            if SKIP_DIRS.intersection(path.relative_to(root).parts):
                continue
            rel = path.resolve().relative_to(base.resolve()).as_posix()
            if rel in allowed:
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if DEFINITION.search(line):
                    found.append(f"{rel}:{number}: 한국 시간대는 slack_cli_agent.core.timezones.KST 를 쓴다")
    return found


def main() -> int:
    found = offenders([REPO_ROOT / r for r in DEFAULT_ROOTS], REPO_ROOT)
    for line in found:
        print(line)
    print(f"위반 {len(found)}")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
