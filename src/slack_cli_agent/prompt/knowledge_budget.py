"""Standing-knowledge budget check: ``python -m slack_cli_agent.prompt.knowledge_budget``.

Files without a ``when:`` marker load on every turn, so their total and the
size of any single big file are capped. Only common ``_*.md`` files count; the
loader honours ``when:`` on those alone.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from ..config.paths import StatePaths
from .knowledge import WHEN_MARK

STANDING_TOTAL_LIMIT = 24 * 1024
FILE_LIMIT = 4 * 1024
DEFAULT_BOT = "shinji"


@dataclass(frozen=True)
class BudgetReport:
    total: int
    standing: tuple[tuple[str, int], ...]
    problems: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.problems


def has_when(text: str) -> bool:
    """Same rule as the loader: a ``when:`` among the leading comment lines."""
    for line in text.lstrip().split("\n"):
        line = line.strip()
        if line.startswith(WHEN_MARK):
            return True
        if not (line.startswith("<!--") and line.endswith("-->")):
            return False
    return False


def common_files(knowledge_dir: Path) -> list[Path]:
    return sorted(knowledge_dir.glob("_*.md")) if knowledge_dir.is_dir() else []


def check_budget(
    knowledge_dir: Path, total_limit: int = STANDING_TOTAL_LIMIT, file_limit: int = FILE_LIMIT,
) -> BudgetReport:
    standing: list[tuple[str, int]] = []
    problems: list[str] = []
    for path in common_files(knowledge_dir):
        data = path.read_bytes()
        conditional = has_when(data.decode("utf-8", errors="replace"))
        if not conditional:
            standing.append((path.name, len(data)))
        if len(data) > file_limit and not conditional:
            problems.append(f"{path.name} : {len(data)}B 로 {file_limit}B 를 넘고 첫 줄에 when: 이 없다")
    total = sum(size for _, size in standing)
    if total > total_limit:
        problems.append(f"상시 지식 합계 {total}B 가 {total_limit}B 를 넘었다")
    return BudgetReport(total=total, standing=tuple(standing), problems=tuple(problems))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="상시 지식 예산 검사")
    parser.add_argument("--state-dir", type=Path, default=StatePaths.for_bot(DEFAULT_BOT).root)
    args = parser.parse_args(argv)
    report = check_budget(StatePaths(args.state_dir).knowledge)
    print(f"상시 지식 {len(report.standing)}개, 합계 {report.total}B (상한 {STANDING_TOTAL_LIMIT}B)")
    for name, size in report.standing:
        print(f"  {name} {size}B")
    for problem in report.problems:
        print(f"실패 : {problem}")
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
