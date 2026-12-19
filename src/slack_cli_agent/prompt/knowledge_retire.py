"""Retire audit: ``python -m slack_cli_agent.prompt.knowledge_retire [--apply]``.

Lists ``when:`` knowledge files untouched for 30 days as archive candidates.
The turn records keep no per-file usage (only the loaded text), so unused
means an old mtime. Files move only with --apply.
"""

from __future__ import annotations

import argparse
import shutil
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from ..config.paths import StatePaths
from .knowledge_budget import DEFAULT_BOT, common_files, has_when

UNUSED_DAYS = 30
ARCHIVE_SUBDIR = Path("archive") / "knowledge"


def archive_candidates(knowledge_dir: Path, now: float | None = None, days: int = UNUSED_DAYS) -> list[Path]:
    cutoff = (time.time() if now is None else now) - days * 86400
    return [
        path for path in common_files(knowledge_dir)
        if has_when(path.read_text(encoding="utf-8", errors="replace")) and path.stat().st_mtime < cutoff
    ]


def archive(paths: Sequence[Path], destination: Path) -> list[Path]:
    """Move each file under destination; an existing target is left alone."""
    destination.mkdir(parents=True, exist_ok=True)
    moved: list[Path] = []
    for path in paths:
        target = destination / path.name
        if target.exists():
            continue
        shutil.move(str(path), str(target))
        moved.append(target)
    return moved


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="30일 미사용 when: 지식 퇴역 후보")
    parser.add_argument("--state-dir", type=Path, default=StatePaths.for_bot(DEFAULT_BOT).root)
    parser.add_argument("--days", type=int, default=UNUSED_DAYS)
    parser.add_argument("--apply", action="store_true", help="후보를 archive 로 옮긴다. 없으면 보고만 한다")
    args = parser.parse_args(argv)
    paths = StatePaths(args.state_dir)
    candidates = archive_candidates(paths.knowledge, days=args.days)
    print(f"퇴역 후보 {len(candidates)}개 (mtime 기준 {args.days}일 이상)")
    for path in candidates:
        print(f"  {path.name}")
    if args.apply and candidates:
        for target in archive(candidates, paths.persona / ARCHIVE_SUBDIR):
            print(f"옮김 : {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
