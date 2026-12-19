#!/usr/bin/env python3
"""Replay `when:` matching over past requests: old substring rule against the new one.

usage: replay_when_match.py AUDIT_JSONL KNOWLEDGE_DIR

Reads the `question` of every `request` row. Prints counts and rates per knowledge
file, and the trigger/eojeol pairs the new rule lost. Never prints a request.
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from slack_cli_agent.prompt.knowledge import KnowledgeLoader
from slack_cli_agent.prompt.trigger_match import trigger_matches, words

TOP_LOST = 15


def questions(audit: Path) -> list[str]:
    found = []
    with audit.open(encoding="utf-8") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("kind") == "request" and isinstance(row.get("question"), str):
                found.append(row["question"].lower())
    return found


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__)
        return 2
    asked = questions(Path(argv[1]))
    total = len(asked)
    lost: Counter[tuple[str, str]] = Counter()
    lost_requests = 0

    def rate(n: int) -> str:
        return f"{n}/{total} = {100 * n / total:.1f}%" if total else "n/a"

    print(f"request rows with question (denominator): {total}")
    for path in sorted(Path(argv[2]).glob("_*.md")):
        triggers = KnowledgeLoader._triggers(path.read_text(encoding="utf-8"))
        if triggers is None:
            continue
        old = new = 0
        for low in asked:
            tokens = words(low)
            old_hits = [t for t in triggers if t in low]
            new_hits = [t for t in triggers if trigger_matches(t, low, tokens)]
            old += bool(old_hits)
            new += bool(new_hits)
            if old_hits and not new_hits:
                lost_requests += 1
                for trigger in old_hits:
                    for token in tokens:
                        if trigger in token:
                            lost[(trigger, token)] += 1
        print(f"{path.name}: old {rate(old)}, new {rate(new)}, dropped {old - new}")
    print(f"(file, request) pairs matched by old but by no trigger of the same file in new: {lost_requests}")
    print(f"top {TOP_LOST} lost (trigger, eojeol):")
    for (trigger, token), count in lost.most_common(TOP_LOST):
        print(f"  {count}x  {trigger} <- {token}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
