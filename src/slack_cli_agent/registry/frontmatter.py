"""Frontmatter parser for SOURCE.md and WORKFLOW.md.

To avoid a yaml dependency, it accepts only the parts this file format uses.

    ---
    key: string            # quotes are optional
    flag: true             # every scalar is a string; the caller converts booleans
    caps: [a.b, c]         # inline list
    more:                  # block list
      - x
    ---
    body

Anything else (nested mappings, multi-line strings, anchors) is rejected with its
line number. Rejecting one entry beats silently reading it differently.
"""

from __future__ import annotations

import re

from .common import RegistryError

Value = str | list[str]

_FENCE = "---"
_KEY = re.compile(r"^([a-z][a-z0-9_]*)\s*:(?:\s+(.*)|\s*)$")
_ITEM = re.compile(r"^\s+-\s+(.*?)\s*$")


class FrontmatterError(RegistryError):
    pass


def _scalar(raw: str) -> str:
    """Unquoted string. `health: true` may be the command true, so it is not turned into a boolean."""
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        return raw[1:-1]
    return raw


def _inline_list(raw: str, number: int) -> list[str]:
    if not raw.endswith("]"):
        raise FrontmatterError(f"{number}번째 줄: 목록의 닫는 ] 가 없다")
    inner = raw[1:-1].strip()
    return [_scalar(p) for p in inner.split(",") if p.strip()] if inner else []


def parse_document(text: str) -> tuple[dict[str, Value], str]:
    """(frontmatter dict, body). Raises FrontmatterError on a malformed file."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != _FENCE:
        raise FrontmatterError("프론트매터가 없다. 첫 줄이 --- 여야 한다")
    meta: dict[str, Value] = {}
    pending: str | None = None
    end = None
    for index, line in enumerate(lines[1:], start=2):
        if line.strip() == _FENCE:
            end = index
            break
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        item = _ITEM.match(line)
        if item:
            if pending is None:
                raise FrontmatterError(f"{index}번째 줄: 목록 항목이 키 아래에 있지 않다")
            current = meta[pending]
            meta[pending] = ([*current, _scalar(item.group(1))] if isinstance(current, list)
                             else [_scalar(item.group(1))])
            continue
        key = _KEY.match(line)
        if not key:
            raise FrontmatterError(f"{index}번째 줄을 읽지 못했다: {line.strip()[:40]!r} (키 형식 오류)")
        name, raw = key.group(1), (key.group(2) or "").strip()
        if name in meta:
            raise FrontmatterError(f"{index}번째 줄: 키 중복 {name}")
        if raw.startswith("["):
            meta[name] = _inline_list(raw, index)
            pending = None
        else:
            meta[name] = _scalar(raw) if raw else ""
            pending = name if not raw else None
    if end is None:
        raise FrontmatterError("닫는 --- 가 없다")
    return meta, "\n".join(lines[end:]) + ("\n" if lines[end:] else "")
