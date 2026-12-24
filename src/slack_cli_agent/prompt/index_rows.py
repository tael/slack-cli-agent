"""Rows of an index document, and which of them a request asks about."""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from .retrieval import tokenize
from .trigger_match import TRIGGER_TAILS, trigger_matches, words

#: A comment line among the leading ones: the document's rows stay out of the
#: fixed prompt and only the matching ones travel with a turn.
ROWS_MARK = "<!-- rows: on-match -->"
#: Cap on rows that only share a word. Rows matched by a whole name are never cut.
MAX_WORD_ROWS = 15
#: What follows it on a row is searched but never shown.
DEFINITION_MARK = " :: "
#: Below this a row is noise: a word every row has, or a lone fragment of a definition.
MIN_SCORE = 1.3
_NAME_WEIGHT = 2.0
_FRAGMENT_WEIGHT = 0.5

_STOPWORDS = frozenset({
    "관련", "문서", "방법", "정리", "기록", "노트", "설정", "내용", "목록", "안내",
    "the", "and", "for", "of", "to", "in", "on", "an", "is", "md",
})
_TAIL_CHAIN = re.compile("(?:" + "|".join(sorted(map(re.escape, TRIGGER_TAILS), key=len, reverse=True)) + ")+")
_ASCII_ALNUM = re.compile(r"[a-z0-9]")
_COMMENT = re.compile(r"<!--.*?-->")


@dataclass(frozen=True)
class RowMatches:
    """Indexes into the rows given to match_rows."""

    whole: tuple[int, ...]
    #: (row index, score), best first.
    partial: tuple[tuple[int, float], ...]


def split_rows(text: str) -> tuple[str, tuple[str, ...]]:
    """The text without its index rows, and the rows: the `- ` lines below the
    last `## ` heading. Learner lines are not rows."""
    lines = text.split("\n")
    headings = [i for i, line in enumerate(lines) if line.startswith("## ")]
    if not headings:
        return text, ()
    kept = lines[: headings[-1] + 1]
    rows: list[str] = []
    for line in lines[headings[-1] + 1 :]:
        if line.startswith("- ") and "<!-- learn:" not in line:
            rows.append(line.rstrip())
        else:
            kept.append(line)
    return "\n".join(kept), tuple(rows)


def row_names(row: str) -> tuple[str, ...]:
    """Every name a row answers to: the head with and without its parentheses,
    and each alias inside them."""
    head = _head(shown_row(_COMMENT.sub("", row)).removeprefix("- "))
    found: list[str] = []
    _collect(head, found)
    parts = _split_top_level(head, "·")
    if len(parts) > 1:
        for part in parts:
            # A lone syllable would match almost any request.
            if len(part.strip()) > 1:
                _collect(part, found)
    return tuple(dict.fromkeys(found))


def shown_row(row: str) -> str:
    """The row as the prompt carries it, without its definition."""
    return row.partition(DEFINITION_MARK)[0].rstrip()


def match_rows(rows: Sequence[str], prompt: str) -> RowMatches:
    """Rows named whole, then rows scored by shared words.

    A row scores, for each request word, weight * ln(1 + rows / rows having the token):
    the weight is higher for a name than a definition, and a syllable pair counts
    for part of what the word itself does."""
    low = _normalize(prompt)
    tokens = words(low)
    names = [[_normalize(name) for name in row_names(row)] for row in rows]
    name_tokens = [_index_tokens(" ".join(row)) for row in names]
    all_tokens = [
        name_tokens[i] | _index_tokens(_COMMENT.sub("", row).partition(DEFINITION_MARK)[2])
        for i, row in enumerate(rows)
    ]
    frequency = Counter(token for found in all_tokens for token in found)
    query = [tokenize(word) for word in dict.fromkeys(tokens)]
    whole: list[int] = []
    partial: list[tuple[int, float]] = []
    for index in range(len(rows)):
        if any(_names_match(name, low, tokens) for name in names[index]):
            whole.append(index)
            continue

        weights = {
            token: (_NAME_WEIGHT if token in name_tokens[index] else 1.0)
            * math.log(1 + len(rows) / frequency[token])
            for token in all_tokens[index]
        }
        score = sum(
            max([
                weights.get(group[0], 0.0),
                *(_FRAGMENT_WEIGHT * weights.get(part, 0.0) for part in group[1:]),
            ])
            for group in query if group
        )
        if score >= MIN_SCORE:
            partial.append((index, score))
    partial.sort(key=lambda item: (-item[1], item[0]))
    return RowMatches(tuple(whole), tuple(partial))


def _index_tokens(text: str) -> set[str]:
    return {token for token in tokenize(text) if len(token) > 1} - _STOPWORDS


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def _head(body: str) -> str:
    """The part before the first `→` or `=` that is outside parentheses."""
    depth = 0
    for i, char in enumerate(body):
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and (char in "→=" or body.startswith("->", i)):
            return body[:i].strip()
    return body.strip()


def _collect(text: str, found: list[str]) -> None:
    text = text.strip()
    if not text:
        return
    found.append(text)
    outside: list[str] = []
    inside: list[str] = []
    current: list[str] = []
    depth = 0
    for char in text:
        if char == "(":
            depth += 1
            if depth == 1:
                continue
        elif char == ")" and depth:
            depth -= 1
            if depth == 0:
                inside.append("".join(current))
                current = []
                continue
        (current if depth else outside).append(char)
    if current:
        inside.append("".join(current))
    if not inside:
        return
    base = "".join(outside).strip()
    if base:
        found.append(base)
    for group in inside:
        for alias in _split_top_level(group, ",·"):
            _collect(alias, found)


def _split_top_level(group: str, separators: str) -> list[str]:
    aliases = [""]
    depth = 0
    for char in group:
        depth += (char == "(") - (char == ")")
        if depth == 0 and char in separators:
            aliases.append("")
        else:
            aliases[-1] += char
    return aliases


def _names_match(name: str, low: str, tokens: list[str]) -> bool:
    """A whole name in the request, also when spaces, hyphens or middle dots differ."""
    if trigger_matches(name, low, tokens):
        return True
    key = "".join(words(name))
    if len(key) < 2:
        return False
    for start in range(len(tokens)):
        joined = ""
        for token in tokens[start:]:
            joined += token
            if len(joined) >= len(key):
                break
        if joined.startswith(key) and _is_tail(key, joined[len(key) :]):
            return True
    return False


def _is_tail(key: str, tail: str) -> bool:
    if not tail or _TAIL_CHAIN.fullmatch(tail):
        return True
    return bool(_ASCII_ALNUM.match(key[-1])) and not _ASCII_ALNUM.match(tail[0])
