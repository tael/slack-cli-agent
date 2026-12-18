"""Reject commit messages that carry a tool attribution line.

Usage: check_commit_msg.py <message-file>

Two shapes are refused, case-insensitively, whatever the model name or emoji:
a `Co-Authored-By:` trailer naming Claude or Anthropic, and a
`Generated with/by ... Claude` line. The editor diff below the scissors line
of `git commit -v` is not part of the message and is skipped.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REJECTED = 1
USAGE = 2

SCISSORS = re.compile(r"^#\s*-+\s*>8\s*-+\s*$")

RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("co-authored-by trailer", re.compile(r"^\W*co-authored-by\s*:.*(claude|anthropic)", re.IGNORECASE)),
    ("generated-with line", re.compile(r"\bgenerated\s+(with|by)\b.*(claude|anthropic)", re.IGNORECASE)),
)


def find_attributions(message: str) -> list[tuple[int, str]]:
    """Return (line number, rule label) for every attribution line in the message."""
    hits: list[tuple[int, str]] = []
    for number, line in enumerate(message.splitlines(), start=1):
        if SCISSORS.match(line):
            break
        for label, pattern in RULES:
            if pattern.search(line):
                hits.append((number, label))
                break
    return hits


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: check_commit_msg.py <message-file>", file=sys.stderr)
        return USAGE
    message = Path(argv[1]).read_text(encoding="utf-8", errors="replace")
    hits = find_attributions(message)
    for number, label in hits:
        print(f"커밋 메시지 {number}번째 줄에 attribution 이 있다 ({label})", file=sys.stderr)
    if hits:
        print("Co-Authored-By: Claude, Generated with Claude Code 류 줄을 지우고 다시 커밋한다", file=sys.stderr)
        return REJECTED
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
