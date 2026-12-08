"""Builds Slack table blocks from markdown pipe tables.

A long table cell forces horizontal scrolling, which is unreadable on
mobile. When Slack converts a markdown block's pipe table it adds no
column_settings, so every column stays on one line, and a <br> in a cell is
kept as literal text. Tables are therefore built here as table blocks with
is_wrapped on every column, and <br> becomes a newline inside the cell. A
null entry in column_settings is rejected with invalid_blocks, an explicit
object passes, and "\n" inside a rich_text cell is stored as-is.

Everything outside a table stays a markdown block. When conversion is not
possible to_blocks() returns None and the caller keeps the single markdown
block.
"""

from __future__ import annotations

import re
from typing import Any

TABLE_CHAR_LIMIT = 10000  # max total chars of table cells per message
TABLE_ROW_LIMIT = 100
TABLE_COL_LIMIT = 20
MARKDOWN_LIMIT = 12000  # max total chars of markdown blocks per message

_SEP = re.compile(r"^\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?$")
_BR = re.compile(r"<br\s*/?>", re.IGNORECASE)
_INLINE = re.compile(
    r"\[([^\]]+)\]\((https?://[^)\s]+)\)"  # groups 1,2 markdown link
    r"|<(https?://[^|>]+)\|([^>]+)>"  # groups 3,4 Slack link
    r"|\*\*(.+?)\*\*"  # group 5 bold
    r"|<@([UW][A-Z0-9]+)>"  # group 6 user mention
    r"|<#(C[A-Z0-9]+)(?:\|[^>]*)?>"  # group 7 channel
    r"|(https?://[^\s<>|]+)"  # group 8 bare URL
)


def _is_row(line: str) -> bool:
    s = line.strip()
    return len(s) >= 2 and s.startswith("|") and s.endswith("|")


def _split_row(line: str) -> list[str]:
    s = line.strip()[1:-1]
    cells: list[str] = []
    cur, i = "", 0
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s) and s[i + 1] == "|":
            cur += "|"
            i += 2
            continue
        if ch == "|":
            cells.append(cur.strip())
            cur = ""
        else:
            cur += ch
        i += 1
    cells.append(cur.strip())
    return cells


def _text(t: str, bold: bool = False) -> dict[str, Any]:
    el: dict[str, Any] = {"type": "text", "text": t}
    if bold:
        el["style"] = {"bold": True}
    return el


def _cell(raw: str) -> dict[str, Any]:
    raw = _BR.sub("\n", raw)
    els: list[dict[str, Any]] = []
    pos = 0
    for m in _INLINE.finditer(raw):
        if m.start() > pos:
            els.append(_text(raw[pos:m.start()]))
        if m.group(1):
            els.append({"type": "link", "url": m.group(2), "text": m.group(1)})
        elif m.group(3):
            els.append({"type": "link", "url": m.group(3), "text": m.group(4)})
        elif m.group(5):
            els.append(_text(m.group(5), bold=True))
        elif m.group(6):
            els.append({"type": "user", "user_id": m.group(6)})
        elif m.group(7):
            els.append({"type": "channel", "channel_id": m.group(7)})
        else:
            els.append({"type": "link", "url": m.group(8)})
        pos = m.end()
    if pos < len(raw):
        els.append(_text(raw[pos:]))
    if not els:
        els = [_text(" ")]
    return {"type": "rich_text",
            "elements": [{"type": "rich_text_section", "elements": els}]}


def _table_block(lines: list[str]) -> tuple[dict[str, Any] | None, int]:
    rows = [_split_row(line) for line in lines if not _SEP.match(line.strip())]
    if not rows:
        return None, 0
    ncol = max(len(r) for r in rows)
    if ncol > TABLE_COL_LIMIT or len(rows) > TABLE_ROW_LIMIT:
        return None, 0
    chars = 0
    out: list[list[dict[str, Any]]] = []
    for r in rows:
        r = r + [""] * (ncol - len(r))
        chars += sum(len(c) for c in r)
        out.append([_cell(c) for c in r])
    return {"type": "table",
            "column_settings": [{"is_wrapped": True} for _ in range(ncol)],
            "rows": out}, chars


def to_blocks(text: str) -> list[dict[str, Any]] | None:
    """Markdown and table blocks when the text has a table; None when it has none or cannot be converted."""
    lines = text.split("\n")
    segs: list[tuple[str, list[str]]] = []
    fenced = False
    i = 0
    found = False
    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("```"):
            fenced = not fenced
        # Only a header row followed by a separator line starts a table.
        if (not fenced and _is_row(line) and i + 1 < len(lines)
                and _SEP.match(lines[i + 1].strip())):
            j = i + 2
            while j < len(lines) and _is_row(lines[j]):
                j += 1
            segs.append(("table", lines[i:j]))
            found = True
            i = j
            continue
        if segs and segs[-1][0] == "md":
            segs[-1][1].append(line)
        else:
            segs.append(("md", [line]))
        i += 1
    if not found:
        return None
    blocks: list[dict[str, Any]] = []
    tchars, mchars = 0, 0
    for kind, ls in segs:
        if kind == "table":
            blk, n = _table_block(ls)
            if blk is None:
                return None
            tchars += n
            blocks.append(blk)
        else:
            body = "\n".join(ls).strip("\n")
            if body.strip():
                mchars += len(body)
                blocks.append({"type": "markdown", "text": body})
    if tchars > TABLE_CHAR_LIMIT or mchars > MARKDOWN_LIMIT or len(blocks) > 50:
        return None
    return blocks
