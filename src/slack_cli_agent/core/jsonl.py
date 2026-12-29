"""Splitting JSONL text into its lines, in one place.

``str.splitlines()`` also breaks at U+2028, U+2029 and U+0085, which a JSON
string may hold unescaped, so it cuts a valid record in two. Stdlib only: hooks
import this.
"""

from __future__ import annotations


def jsonl_lines(text: str) -> list[str]:
    lines = text.split("\n")
    if not lines[-1]:
        lines.pop()
    return [line.removesuffix("\r") for line in lines]
