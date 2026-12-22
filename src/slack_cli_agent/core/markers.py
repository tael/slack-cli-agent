"""Regexes for trailer markers appended to message bodies before sending.

Lives in `core` (not `guard`) so the slack layer doesn't need to import guard.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

# Shapes shared by every pattern that reads or hands back marker lines, so a bold wrapper or an
# indent is judged the same way everywhere. A lead is indent plus an optional bold wrapper stuck
# to the tag: `* [[X]]` is a list bullet, not a wrapped tag. A tail is closing bold plus spaces;
# the lookahead pins it to the whole run so spaces belong to one quantifier only. A tag body may
# hold a single `]` (as in a bracketed word inside a watch description) but never `[[` or `]]`.
TAG_LINE_LEAD = r"[ \t]*\**"
TAG_LINE_END = r"[ \t*]*"
TAIL_TAG = r"\[\[(?:(?!\[\[|\]\])[\s\S])*\]\]"
TAIL_TAG_LINE = rf"(?:[ \t]*\n)+{TAG_LINE_LEAD}(?=\[\[){TAIL_TAG}[ \t*]*(?![ \t*])"
TAIL_TAGS = rf"(?:{TAIL_TAG_LINE})*"
BLOCK_LEAD = r"(?:(?<![^\n])(?=[ \t*])[ \t]*\**|\*\*)(?=\[\[)"

# Trailing marker, not part of the reply body — strip it before follow-up-question detection.
ELAPSED_LINE = re.compile(r"(?:\n\s*>\s*걸린 시간 : \s*\d+초\s*)+$")
# Models sometimes echo this line back from earlier turns; strip it too.
# # The stats footer's token, cache and subagent lines are echoed the same way.
# subagent lines are echoed the same way.
ELAPSED_MODEL_LINE = re.compile(
    r"\n*>\s*(?:(?:주\s*)?실행\s*(?:모델|엔진)|토큰|캐시 적중률|사용한 서브에이전트"
    r"|사용한 도구|블로킹된 도구|실패한 도구)\s*:.*$",
    re.MULTILINE,
)

# The model's own mark that this turn is waiting on a human decision. A short approval
# # A short approval reads the same as a reaction; the only thing that tells them apart
# is whether the bot's own last turn actually asked for one, and that fact has to survive a
# restart since the decision can land hours later (see session/awaiting.py).
ASK_TAG = "[[ASK]]"
# Only a line that is nothing but the tag counts: matching the tag anywhere, including
# mid-sentence, ate real words next to it when a reply merely mentioned the convention.
ASK_RE = re.compile(rf"^{TAG_LINE_LEAD}\[\[ASK\]\]{TAG_LINE_END}(?:\n|$)", re.MULTILINE)


def _real_signal_matches(pattern: re.Pattern[str], text: str) -> list[re.Match[str]]:
    """Whole-line signal matches that are not shown as examples (quote, code fence)."""
    return [m for m in pattern.finditer(text) if not is_example_tag(text, text.index("[[", m.start()))]


def has_signal_line(pattern: re.Pattern[str], text: str) -> bool:
    """True when a whole-line signal tag is present outside quotes and code fences."""
    return bool(text) and bool(_real_signal_matches(pattern, text))


def _sub_signal_lines(pattern: re.Pattern[str], text: str) -> str:
    """Removes only the real signal lines, leaving an example shown in a quote or fence intact."""
    out: list[str] = []
    last = 0
    for m in _real_signal_matches(pattern, text):
        out.append(text[last : m.start()])
        last = m.end()
    out.append(text[last:])
    return "".join(out)


def take_ask_tag(text: str) -> tuple[str, bool]:
    """Strips the `[[ASK]]` line and reports whether it was there."""
    if not text:
        return text, False
    stripped = _sub_signal_lines(ASK_RE, text)
    return stripped.rstrip(), stripped != text


# The model's own mark that this turn needs no background watch. The prompt asks the model
# to end with it so "no watch" is a deliberate signal rather than a forgotten `[[WATCH:]]`
# tag — but it is for the pipeline, never the reader, so every path that reaches the channel
# must strip it.
NOWATCH_TAG = "[[NOWATCH]]"
# Only a line that is nothing but the tag counts, same reasoning as ASK_RE:
# matching mid-sentence would eat real words when a reply merely names the
# convention.
NOWATCH_RE = re.compile(rf"^{TAG_LINE_LEAD}\[\[NOWATCH\]\]{TAG_LINE_END}(?:\n|$)", re.MULTILINE)


def take_nowatch_tag(text: str) -> tuple[str, bool]:
    """Strips the `[[NOWATCH]]` line(s) and reports whether any was there.

    The tag is a signal to the pipeline, never part of the visible body, so
    strip it in every path that reaches the channel.
    """
    if not text:
        return text, False
    stripped = _sub_signal_lines(NOWATCH_RE, text)
    return stripped.rstrip(), stripped != text


# The model's own mark that this turn left work behind. Like NOWATCH it is a signal for the
# pipeline and never part of the visible body, so it is stripped whatever the auto-resume mode.
CONTINUE_TAG = "[[CONTINUE]]"
CONTINUE_RE = re.compile(rf"^{TAG_LINE_LEAD}\[\[CONTINUE\]\]{TAG_LINE_END}(?:\n|$)", re.MULTILINE)


def take_continue_tag(text: str) -> tuple[str, bool]:
    """Strips the `[[CONTINUE]]` line(s) and reports whether any was there."""
    if not text:
        return text, False
    stripped = _sub_signal_lines(CONTINUE_RE, text)
    return stripped.rstrip(), stripped != text


# # The negated form does not match: the verdict word must open the line, so only a reply that
# states closure itself closes the thread.
_CLOSING_LINE_RE = re.compile(r"[ \t>*_]*종결")


def is_closing_reply(text: str) -> bool:
    for line in (text or "").split("\n"):
        if line.strip():
            return _CLOSING_LINE_RE.match(line) is not None
    return False


# Phrases a reply uses to hand work to a turn that was never queued.
_DEFERRAL_RE = re.compile(r"다음\s*턴(?:에|으로)|확인(?:하지)?\s*못\s*(?:함|했|하였)")


def is_deferral_reply(text: str) -> bool:
    """Whether the last paragraph of the reply defers work to a later turn."""
    paragraphs = [p for p in re.split(r"\n\s*\n", text or "") if p.strip()]
    return bool(paragraphs) and _DEFERRAL_RE.search(paragraphs[-1]) is not None


RecipientKind = Literal["owner", "asker", "bot"]


@dataclass(frozen=True)
class Recipient:
    """A resolved `[[RECIPIENT:...]]` value.

    `bot_id` is only set when `kind == "bot"`.
    """

    kind: RecipientKind
    bot_id: str | None = None


# Anchored at the end of the text (via `trailing` + `\Z`) rather than per-line like
# ASK_RE/NOWATCH_RE: the model may put [[NOWATCH]] on the line after [[RECIPIENT:...]], and
# a plain end-of-string anchor then misses the tag entirely. The trailing group swallows
# those later control-tag lines so they're handed back untouched for the other regexes.
RECIPIENT_TAG = re.compile(
    r"(?<!\s)(?:\s*\n)?(?:(?P<lead>(?<![^\n])[ \t]*\*+(?=\[\[))|(?<![^\n])[ \t]*[*+\-][ \t]+|[^\S\n]*)"
    r"\[\[RECIPIENT:(OWNER|ASKER|BOT:([A-Z0-9]+))\]\]"
    r"(?(lead)[ \t*]*(?![ \t*])|[ \t]*(?![ \t]))"
    rf"(?P<trailing>{TAIL_TAGS})\s*\Z"
)


def take_recipient_tag(text: str) -> tuple[str, Recipient | None]:
    """Strips the `[[RECIPIENT:...]]` marker and classifies it.

    Parses and strips only. The parts that need a live Slack lookup
    (ASKER-is-actually-a-bot reclassification, first-line mention
    enforcement) belong to guard/mentions.py, which wraps this with its own
    `GuardContext`.
    """
    if not text:
        return text, None
    m = search_tail_tag(RECIPIENT_TAG, text, code_examples=False)
    if not m:
        return text, None
    kind_raw, bot_id = m.group(2), m.group(3)
    trailing = (m.group("trailing") or "").strip("\n")
    head = text[: m.start()].rstrip()
    clean = f"{head}\n{trailing}" if trailing else head
    recipient = (
        Recipient(kind="bot", bot_id=bot_id)
        if kind_raw.startswith("BOT:")
        else Recipient(kind=kind_raw.lower())  # type: ignore[arg-type]
    )
    return clean, recipient


@dataclass(frozen=True)
class RecipientResolution:
    """Outcome of resolving a `[[RECIPIENT:...]]` marker before publish."""

    text: str
    recipient: Recipient | None
    blocked: bool


def resolve_recipient(text: str, *, require_recipient: bool = False) -> RecipientResolution:
    """Parses and strips the trailing `[[RECIPIENT:...]]` marker, and
    decides whether the caller should block publish.

    With `require_recipient` on, a reply with no tag is blocked
    from publish. The pipeline then re-asks for the tag alone once
    (`missing_recipient_prompt`, `pick_recipient_tag`) and stays silent if
    it still has none. This helper defaults the flag off; the deployment
    default lives in RuntimeSettings.

    Only classifies -- actually refusing to publish, mention enforcement,
    and the ASKER-is-a-bot reclassification are the caller's job (see
    `take_recipient_tag`'s docstring for the guard/mentions.py interface).
    """
    clean, recipient = take_recipient_tag(text)
    blocked = require_recipient and recipient is None
    return RecipientResolution(text=clean, recipient=recipient, blocked=blocked)


# Any recipient tag, in any position -- not anchored at the end like RECIPIENT_TAG. Used by
# pick_recipient_tag to count distinct choices in a reply that was asked for the tag alone.
RECIPIENT_TAG_ANY = re.compile(r"\[\[RECIPIENT:(?:OWNER|ASKER|BOT:[A-Z0-9]+)\]\]")


def pick_recipient_tag(text: str) -> str | None:
    """Returns the single `[[RECIPIENT:...]]` tag in `text`, or None when
    there are zero or two-or-more *distinct* ones.

    The missing-recipient retry re-asks the model for just the tag; only an
    unambiguous single choice is accepted, since a reply naming two different
    recipients is exactly the mistake the block is there to catch. Repeating
    the same tag is unambiguous and accepted.
    """
    tags: set[str] = set(RECIPIENT_TAG_ANY.findall(text or ""))
    if len(tags) != 1:
        return None
    return tags.pop()


# The reprompt handed back to the engine when a reply arrives without a recipient tag.
# Deliberately free of org-specific names/IDs: the three tag options are the protocol, and
# who "OWNER" or a given bot is comes from config, not this string.
_MISSING_RECIPIENT_PROMPT = (
    "방금 답변에 수신자 표식이 없어 게시되지 않았다. 사용자 화면에는 아직 "
    "아무것도 보이지 않는다. 본문은 그대로 두고, 이 답을 받을 쪽을 가리키는 "
    "수신자 표식 하나만 답변 마지막 줄에 붙여 다시 보내라. 본문을 새로 쓰지 마라.\n"
    "- 지금 말을 건 쪽에게 답하면 [[RECIPIENT:ASKER]]\n"
    "- 봇 소유자에게 보고하거나 확인을 구하면 [[RECIPIENT:OWNER]]\n"
    "- 특정 봇에게 답하면 [[RECIPIENT:BOT:그 봇의 사용자 ID]]\n"
    "수신자를 정하지 못했으면 표식 없이 침묵 표식만 남겨라. 두 수신자를 한 "
    "답변에 섞지 마라."
)


def missing_recipient_prompt() -> str:
    """The reprompt string for a reply that lacked a recipient tag.

    The body is already held by the caller; the model is asked only to choose
    a tag so a rerun can't change the answer text (re-running with the full
    task could repeat a side effect the first turn already did).
    """
    return _MISSING_RECIPIENT_PROMPT


# Markers with their own dedicated handling elsewhere (ASK_RE/NOWATCH_RE
# above, guard/watch.py's WATCH_RE, take_recipient_tag). A line matching one
# of these shapes is left untouched by strip_unknown_tags() -- stripping it
# twice would be harmless, but logging it as "unknown" would not be.
_KNOWN_TAG_LINE_RE = re.compile(
    r"\A" + TAG_LINE_LEAD + r"\[\[(?:ASK|NOWATCH|CONTINUE|침묵"
    r"|WATCH(?:@\d{4}-\d{2}-\d{2})?(?::.*)?"
    r"|RECIPIENT:(?:OWNER|ASKER|BOT:[A-Z0-9]+))\]\]" + TAG_LINE_END + r"\Z",
    re.DOTALL,
)

# Any other double-bracket token alone on its own line: a marker the model invented outside
# the agreed set must not reach the channel, but silently eating it would hide the mistake
# just as badly, so it is logged instead.
_UNKNOWN_TAG_LINE_RE = re.compile(r"\A" + TAG_LINE_LEAD + r"\[\[[^\[\]\n]{1,80}\]\]" + TAG_LINE_END + r"\Z")


def strip_unknown_tags(text: str) -> tuple[str, list[str]]:
    """Drops undeclared `[[...]]` marker lines before publish and reports
    them for the audit log.

    Narrowed to undeclared markers: the known ones already have their own
    take_*_tag()/WATCH_RE functions upstream, so this only has to catch what
    they don't recognize. A fenced code block is left alone throughout: a
    reply that explains the marker convention by showing one as an example
    must not have it stripped out from under it.
    """
    if not text or "[[" not in text:
        return text, []
    dropped: list[str] = []
    out: list[str] = []
    in_fence = False
    for line in text.split("\n"):
        stripped = line.strip()
        if _toggles_fence(stripped):
            in_fence = not in_fence
            out.append(line)
            continue
        if not in_fence and _KNOWN_TAG_LINE_RE.match(line):
            out.append(line)
            continue
        if not in_fence and _UNKNOWN_TAG_LINE_RE.match(line):
            dropped.append("unknown:" + stripped)
            continue
        out.append(line)
    if not dropped:
        return text, []
    return "\n".join(out).rstrip(), dropped


# Every marker the engine-to-bot protocol defines, as a whole line. Unlike
# _KNOWN_TAG_LINE_RE, which exists to *skip* these lines, this one exists to drop them.
_CONTROL_TAG_LINE_RE = re.compile(
    r"\A" + TAG_LINE_LEAD + r"\[\[(?:ASK|NOWATCH|CONTINUE|침묵|WATCH_DONE|WATCH_STILL|WATCH_SUPERSEDED"
    r"|WATCH(?:@\d{4}-\d{2}-\d{2})?(?::.*)?"
    r"|RECIPIENT:(?:OWNER|ASKER|BOT:[A-Z0-9]+))\]\]" + TAG_LINE_END + r"\Z",
    re.DOTALL,
)

# A trailing `[[WATCH: ...]]` may span several lines, so the line pass below can't see it.
# Same shape as guard/watch.py's WATCH_RE (kept here so core doesn't import guard), except
# the body may hold no other `[[`/`]]`: without that, the lazy body runs from a mid-sentence
# mention all the way to a later marker and eats the lines in between. With it, only the
# last WATCH can reach `]]\s*\Z`, so the tag may still sit at the end of the conclusion's
# line. Matched only after the line pass, so a trailing [[NOWATCH]] line is already gone
# and can't stretch the match.
_TRAILING_WATCH_RE = re.compile(
    r"(?:(?:(?<![^\n])[ \t]*\*+|\*\*)(?=\[\[))?"
    r"(\[\[WATCH(?:@\d{4}-\d{2}-\d{2})?:(?:(?!\[\[|\]\]).)+?\]\])[ \t*]*(?![ \t*])\s*\Z",
    re.DOTALL,
)


def _toggles_fence(stripped_line: str) -> bool:
    """A fence line opens or closes a block; a span closed on its own line does neither."""
    return stripped_line.startswith("```") and not (len(stripped_line) > 6 and stripped_line.endswith("```"))


_BULLET_ONLY_PREFIX_RE = re.compile(r"[ \t]*(?:[*+\-]|\d+[.)])[ \t]+\Z")


class _FenceScan:
    """Fence state at ever-later offsets of one text, counting each line once."""

    def __init__(self, text: str) -> None:
        self._text = text
        self._line_start = 0
        self._open = False

    def open_at(self, offset: int) -> bool:
        """Same answer as a rescan of `text[:offset]` for non-decreasing `offset`."""
        text = self._text
        while True:
            end = text.find("\n", self._line_start, offset)
            if end < 0:
                break
            if _toggles_fence(text[self._line_start : end].strip()):
                self._open = not self._open
            self._line_start = end + 1
        partial = _toggles_fence(text[self._line_start : offset].strip())
        return self._open != partial


def is_example_tag(
    text: str, tag_start: int, *, code_examples: bool = True, fence: _FenceScan | None = None
) -> bool:
    """True when the tag at `tag_start` is shown as content: in a quoted line, and with
    `code_examples` also alone in a list bullet or inside a code fence the reply never closed.
    A caller testing many tags of one text passes a shared `fence` to avoid rescanning."""
    prefix = text[text.rfind("\n", 0, tag_start) + 1 : tag_start]
    if prefix.lstrip().startswith(">"):
        return True
    if not code_examples:
        return False
    if _BULLET_ONLY_PREFIX_RE.match(prefix):
        return True
    return (fence or _FenceScan(text)).open_at(tag_start)


TAIL_SEARCH_WINDOW = 2000


def tail_search_start(text: str) -> int:
    """Where to start looking for tail tags: a tag chain longer than the window is no marker block,
    and scanning from every early `[[` of a long run of tags is quadratic."""
    return max(0, len(text) - TAIL_SEARCH_WINDOW)


def search_tail_tag(
    pattern: re.Pattern[str], text: str, *, code_examples: bool = True,
) -> re.Match[str] | None:
    """First match of an end-anchored tag pattern whose tag is not an example.

    A match may begin with blank lines or an indent, so the tag is the first `[[` in it.
    A recipient tag passes `code_examples=False`: skipping a real one that follows an
    unclosed fence would block the whole reply, while a shown example is rare.
    """
    if not text.rstrip().rstrip("*").rstrip().endswith("]]"):
        return None
    pos = tail_search_start(text)
    fence = _FenceScan(text)
    while pos <= len(text):
        m = pattern.search(text, pos)
        if m is None:
            return None
        tag_start = text.index("[[", m.start())
        if not is_example_tag(text, tag_start, code_examples=code_examples, fence=fence):
            return m
        pos = tag_start + 1
    return None


# The default flow's plan block (prompt FLOW_NOTE, guard/pretool/plan_gate):
# # a plan head line and the list lines under it. It belongs in
# the text of a tool-calling response, which never reaches Slack (claude's
# result and codex's last agent_message carry only the final message), but a
# model that puts it in its final message must not post its work notes.
_PLAN_HEAD_RE = re.compile(r"\A[ \t]*\[계획(?: 갱신)?\]")
_PLAN_ITEM_RE = re.compile(r"\A(?:[ \t]*(?:[-*]|\d+[.)])[ \t]|[ \t]+\S)")


def strip_plan_blocks(text: str) -> tuple[str, list[str]]:
    """Drops plan blocks outside fenced code: the head
    line and the list or indented lines right under it, up to the first
    other line. Returns the dropped head lines for the audit log.
    """
    if not text or "[계획" not in text:
        return text, []
    dropped: list[str] = []
    out: list[str] = []
    in_fence = False
    in_block = False
    for line in text.split("\n"):
        stripped = line.strip()
        if _toggles_fence(stripped):
            in_fence = not in_fence
            in_block = False
            out.append(line)
            continue
        if not in_fence and _PLAN_HEAD_RE.match(line):
            dropped.append(stripped[:40])
            in_block = True
            continue
        if in_block and stripped and _PLAN_ITEM_RE.match(line):
            continue
        in_block = False
        out.append(line)
    if not dropped:
        return text, []
    return "\n".join(out).strip("\n"), dropped


def strip_control_tags(text: str) -> tuple[str, list[str]]:
    """Drops every internal marker line before publish and returns what it
    dropped, for the audit log.

    Known markers are reported as-is, undeclared ones with an `unknown:`
    prefix. Reaching this point means the marker's own handler didn't take
    it (a WATCH here was never registered), so the caller records it as a
    leak. Only whole-line markers outside fenced code count: a sentence that
    names a marker, or a code block showing one, is content.
    """
    text, plans = strip_plan_blocks(text)
    if not text or "[[" not in text:
        return text, plans
    dropped: list[str] = list(plans)
    out: list[str] = []
    in_fence = False
    for line in text.split("\n"):
        stripped = line.strip()
        if _toggles_fence(stripped):
            in_fence = not in_fence
            out.append(line)
            continue
        if not in_fence and _CONTROL_TAG_LINE_RE.match(line):
            dropped.append(stripped)
            continue
        if not in_fence and _UNKNOWN_TAG_LINE_RE.match(line):
            dropped.append("unknown:" + stripped)
            continue
        out.append(line)
    rest = "\n".join(out)
    m = _TRAILING_WATCH_RE.search(rest, tail_search_start(rest))
    if m and not is_example_tag(rest, m.start(1)):
        dropped.append(m.group(1))
        rest = rest[: m.start()]
    if not dropped:
        return text, []
    return rest.rstrip(), dropped


def split_leaked_tags(dropped: list[str]) -> tuple[list[str], list[str]]:
    """Splits strip_control_tags()'s report into (known, unknown) so the two
    land under their own audit kinds."""
    known = [t for t in dropped if not t.startswith("unknown:")]
    unknown = [t for t in dropped if t.startswith("unknown:")]
    return known, unknown


__all__ = [
    "ASK_RE",
    "ASK_TAG",
    "CONTINUE_RE",
    "CONTINUE_TAG",
    "ELAPSED_LINE",
    "ELAPSED_MODEL_LINE",
    "NOWATCH_RE",
    "NOWATCH_TAG",
    "RECIPIENT_TAG",
    "RECIPIENT_TAG_ANY",
    "Recipient",
    "RecipientResolution",
    "has_signal_line",
    "is_closing_reply",
    "missing_recipient_prompt",
    "pick_recipient_tag",
    "resolve_recipient",
    "search_tail_tag",
    "split_leaked_tags",
    "strip_control_tags",
    "strip_plan_blocks",
    "strip_unknown_tags",
    "take_ask_tag",
    "take_continue_tag",
    "take_nowatch_tag",
    "take_recipient_tag",
]


# First lines of the prompts the bot itself sends to rewrite a reply of the same request.
# The transcript records them as user rows, so readers tell them from a new request by lead.
LATE_ADDENDUM_LEAD = "방금 답을 만들었고 아직 슬랙에 올리지 않았다."
WATCH_ACTION_LEAD = "방금 낸 답의 [[WATCH: ...]] 에 실행해야 확인되는 항목이 있다."
REWRITE_PROMPT_LEADS = (LATE_ADDENDUM_LEAD, WATCH_ACTION_LEAD)
