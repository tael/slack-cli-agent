"""Card sections in a rich answer, rendered as Slack container blocks.

The model marks a card with `:::card <title> | <subtitle>` and closes it with
`:::`. Slack rejects a container inside a container and a markdown block
inside a container, so a nested card becomes a header plus its body, and
card text is converted to mrkdwn. Text outside cards is untouched.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .markdown import MarkdownConverter
from .table_blocks import to_blocks as table_to_blocks

CARD_OPEN = re.compile(r"^\s*:::card(?:\s+(.*))?$")
CARD_CLOSE = re.compile(r"^\s*:::\s*$")
_FENCE = re.compile(r"^\s*```")
_DIVIDER = re.compile(r"^\s*(?:-{3,}|\*{3,})\s*$")
_BULLET = re.compile(r"^(\s*)[-*+]\s+", re.MULTILINE)

#: Slack caps a container's children and a section's text.
MAX_CHILDREN = 10
SECTION_LIMIT = 3000
TITLE_LIMIT = 150

_MRKDWN = MarkdownConverter()


def is_open(line: str) -> bool:
    return bool(CARD_OPEN.match(line))


def has_card(text: str) -> bool:
    """True when the text carries a card marker outside code fences."""
    if ":::" not in text:
        return False
    fenced = False
    for line in text.split("\n"):
        if _FENCE.match(line):
            fenced = not fenced
        elif not fenced and (CARD_OPEN.match(line) or CARD_CLOSE.match(line)):
            return True
    return False


class CardScanner:
    """Feed lines in order; `feed` says whether a line belongs to a card."""

    def __init__(self) -> None:
        self.depth = 0
        self.fenced = False

    def feed(self, line: str) -> bool:
        if _FENCE.match(line):
            self.fenced = not self.fenced
            return self.depth > 0
        if self.fenced:
            return self.depth > 0
        if CARD_OPEN.match(line):
            self.depth += 1
            return True
        if self.depth and CARD_CLOSE.match(line):
            self.depth -= 1
            return True
        return self.depth > 0


@dataclass(frozen=True)
class Segment:
    kind: str  # "text" or "card"
    lines: list[str]


def segments(text: str) -> list[Segment]:
    """Splits text into plain runs and top-level card spans. A stray closing
    marker outside a card is dropped."""
    scanner = CardScanner()
    out: list[Segment] = []
    for line in text.split("\n"):
        before = scanner.depth
        if scanner.feed(line):
            if before == 0:
                out.append(Segment("card", [line]))
            else:
                out[-1].lines.append(line)
        elif before == 0 and CARD_CLOSE.match(line) and not scanner.fenced:
            continue
        elif out and out[-1].kind == "text":
            out[-1].lines.append(line)
        else:
            out.append(Segment("text", [line]))
    return out


def _header(line: str) -> tuple[str, str]:
    match = CARD_OPEN.match(line)
    rest = (match.group(1) or "") if match else ""
    title, _, subtitle = rest.partition("|")
    return title.strip(), subtitle.strip()


def _body(lines: list[str]) -> list[str]:
    """The lines between a card's opening marker and its closing one."""
    scanner = CardScanner()
    for line in lines:
        scanner.feed(line)
    inner = lines[1:]
    if scanner.depth == 0 and inner and CARD_CLOSE.match(inner[-1]):
        inner = inner[:-1]
    return inner


def flatten(text: str) -> str:
    """Markers replaced by a bold title line, for channels and fallbacks
    that cannot show a container. Text without markers is returned as is."""
    if not has_card(text):
        return text
    out: list[str] = []
    fenced = False
    for line in text.split("\n"):
        if _FENCE.match(line):
            fenced = not fenced
        elif not fenced and CARD_CLOSE.match(line):
            continue
        elif not fenced and CARD_OPEN.match(line):
            title, subtitle = _header(line)
            if title:
                out.append(f"**{title}**")
            if subtitle:
                out.append(subtitle)
            continue
        out.append(line)
    return "\n".join(out)


def _mrkdwn(text: str) -> str:
    parts = _MRKDWN.to_mrkdwn(text).split("```")
    for i in range(0, len(parts), 2):  # even indices are outside code fences
        parts[i] = _BULLET.sub(r"\1• ", parts[i])
    return "```".join(parts).strip("\n")


def _sections(text: str) -> list[dict[str, Any]]:
    body = _mrkdwn(text)
    if not body.strip():
        return []
    out: list[str] = []
    buf = ""
    for line in body.split("\n"):
        while len(line) > SECTION_LIMIT:
            if buf:
                out.append(buf)
                buf = ""
            out.append(line[:SECTION_LIMIT])
            line = line[SECTION_LIMIT:]
        if buf and len(buf) + len(line) + 1 > SECTION_LIMIT:
            out.append(buf)
            buf = ""
        buf = f"{buf}\n{line}" if buf else line
    if buf:
        out.append(buf)
    return [{"type": "section", "text": {"type": "mrkdwn", "text": t}} for t in out if t.strip()]


def _context(text: str) -> dict[str, Any]:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": _mrkdwn(text)[:SECTION_LIMIT]}]}


def _split_dividers(lines: list[str]) -> list[list[str]]:
    pieces: list[list[str]] = [[]]
    fenced = False
    for line in lines:
        if _FENCE.match(line):
            fenced = not fenced
        if not fenced and _DIVIDER.match(line):
            pieces.append([])
        else:
            pieces[-1].append(line)
    return pieces


def _text_children(lines: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for i, piece in enumerate(_split_dividers(lines)):
        if i:
            out.append({"type": "divider"})
        text = "\n".join(piece).strip("\n")
        if not text.strip():
            continue
        converted = table_to_blocks(text)
        if not converted:
            out.extend(_sections(text))
            continue
        for block in converted:
            if block["type"] == "markdown":
                out.extend(_sections(block["text"]))
            else:
                out.append(block)
    return out


def _children(lines: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for seg in segments("\n".join(lines)):
        if seg.kind == "text":
            out.extend(_text_children(seg.lines))
            continue
        title, subtitle = _header(seg.lines[0])
        if title:
            out.append({"type": "header", "text": {"type": "plain_text", "text": title[:TITLE_LIMIT]}})
        if subtitle:
            out.append(_context(subtitle))
        out.extend(_children(_body(seg.lines)))
    return out


def container(seg: Segment) -> dict[str, Any] | None:
    """The container block for one card segment; None when it cannot be one
    (no title, nothing inside, or more children than Slack accepts)."""
    title, subtitle = _header(seg.lines[0])
    if not title:
        return None
    children = _children(_body(seg.lines))
    if subtitle:
        children.insert(0, _context(subtitle))
    if not children or len(children) > MAX_CHILDREN:
        return None
    return {
        "type": "container",
        "title": {"type": "plain_text", "text": title[:TITLE_LIMIT]},
        "child_blocks": children,
    }


def split_card(chunk: str, limit: int) -> list[str]:
    """Cuts an oversize card at blank lines of its own body, repeating the
    opening and closing markers on each piece. A card with no such line stays whole."""
    lines = chunk.split("\n")
    if len(chunk) <= limit or len(lines) < 3:
        return [chunk]
    head, body = lines[0], _body(lines)
    pieces: list[list[str]] = [[]]
    scanner = CardScanner()
    for line in body:
        top = scanner.depth == 0 and not scanner.fenced
        scanner.feed(line)
        size = len("\n".join([head, *pieces[-1], line, ":::"]))
        if top and not line.strip() and pieces[-1] and size > limit:
            pieces.append([])
            continue
        pieces[-1].append(line)
    if len(pieces) == 1:
        return [chunk]
    return ["\n".join([head, *p, ":::"]) for p in pieces if any(x.strip() for x in p)]
