"""Addressee guards: turns plain-text mentions into real ones and strips
mentions of the wrong recipient.
"""

from __future__ import annotations

import re
import secrets
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, ClassVar

from slack_cli_agent.core.markers import RECIPIENT_TAG, search_tail_tag
from slack_cli_agent.guard.base import GuardContext, GuardResult, OutputGuard
from slack_cli_agent.slack.message_kind import HUMAN_SUBTYPES

ADDRESSED_AT_HEAD = re.compile(r"^\s*<@([A-Z0-9]+)>\s*(?:님|씨)?[,.!\s]*")

#: An English salutation the model sometimes opens a peer-bot reply with. Once
#: the leading mention is forced it only repeats the addressee, so it is
#: dropped.
LEADING_SALUTATION = re.compile(r"^\s*(?:Dear|Hi|Hello|Hey)\s+[^,.\n]{1,30}[,.]\s*", re.IGNORECASE)

ANY_MENTION = re.compile(r"<@([A-Z0-9]+)(?:\|[^>]*)?>")

#: Collapses the gap a removed mention leaves, without touching line
#: indentation or blank-line structure.
INNER_RUN_OF_SPACES = re.compile(r"(?<=\S)[ \t]{2,}(?=\S)")

#: A code span is a run of backticks closed by a run of the same length, the
#: whole run on both sides -- without that the opening length backtracks and
#: pairs with a shorter closing run, hiding real body text from every guard.
CODE_SPANS = re.compile(r"(?<!`)(`{2,})(?!`)[\s\S]*?\1(?!`)|`[^`\n]*`")

#: Before "@": rules out an e-mail local part and an existing "<@ID>".
MENTION_LEFT_BOUNDARY = r"(?<![A-Za-z0-9_%+\-<])"

#: After the name: rules out a longer name or a domain. Hangul stays allowed
#: because particles attach to the name directly.
MENTION_RIGHT_BOUNDARY = r"(?![.\-]?[A-Za-z0-9_])"


class CodeSpanMask:
    """Hides code spans while a guard rewrites prose, then puts them back.

    An example is not a call: substituting inside one produces a mention
    that really fires. The placeholder carries a random tag because a fixed
    one gets misread as a placeholder when the body already contains that
    shape -- restoring then raises IndexError or swaps in the wrong span.
    """

    def __init__(self, body: str) -> None:
        self._spans: list[str] = []
        tag = secrets.token_hex(4)
        while f"\x00{tag}" in body:
            tag = secrets.token_hex(4)
        self._hole = re.compile(rf"\x00{tag}:(\d+)\x00")
        self._tag = tag
        self.masked = CODE_SPANS.sub(self._stash, body)

    def _stash(self, m: re.Match[str]) -> str:
        self._spans.append(m.group(0))
        return f"\x00{self._tag}:{len(self._spans) - 1}\x00"

    def restore(self, text: str) -> str:
        return self._hole.sub(lambda m: self._spans[int(m.group(1))], text)


class PlainMentionGuard(OutputGuard):
    """Rewrites plain-text @name mentions into real Slack mentions.

    Plain "@name" doesn't link or notify in Slack, so it's enforced in code
    rather than left to the prompt.
    """

    name: ClassVar[str] = "plain_mention"

    @staticmethod
    def _fix_plain_mentions(
        body: str, table: dict[str, str]
    ) -> tuple[str, list[str]]:
        """Longest names first, so a short name doesn't get substituted inside
        a longer one that contains it, leaving a dangling remainder.
        """
        if not body or not table:
            return body, []

        mask = CodeSpanMask(body)
        out = mask.masked

        changed: list[str] = []
        for name in sorted(table, key=len, reverse=True):
            uid = table[name]
            pat = re.compile(
                MENTION_LEFT_BOUNDARY + "@" + re.escape(name) + MENTION_RIGHT_BOUNDARY + r"(?:\s*(?:님|씨))?"
            )
            if pat.search(out):
                out = pat.sub(f"<@{uid}>", out)
                changed.append(name)

        return mask.restore(out), changed

    def apply(self, body: str, ctx: GuardContext) -> GuardResult:
        out, changed = self._fix_plain_mentions(body, dict(ctx.mention_names))
        if not changed:
            return GuardResult(body=body, changed=False)
        return GuardResult(body=out, changed=True, detail={"names": changed})


class AddresseeGuard(OutputGuard):
    """Blocks the reply from addressing someone other than whoever asked.

    Speaker labels and prompting reduce this but both depend on the model
    complying, so this checks it in code.

    Only the leading mention is checked — a mention mid-body could be a
    draft or a quote, so it's left alone. A stripped mention is reported in
    `detail` for the audit log; the body gets no note.

    Two more heads are kept:

    - any bot account, the peer bot included (Application passes a verdict
      that counts controllers as bots even when users_info fails). The
      mistake this prevents is pinging the wrong person; a bot mention is how
      one bot hands work to another, and BotMentionGuard (which runs first
      with the same verdict) already decides per channel whether a bot may
      be mentioned at all;
    - anyone the request text itself mentions outside code spans. "Greet
      <@A> and <@B>" makes calling A and B the instruction; the asker has
      already notified them.
    """

    name: ClassVar[str] = "wrong_addressee"

    def __init__(self, is_bot: Callable[[str], bool] | None = None) -> None:
        self._is_bot = is_bot

    def _bot(self, user_id: str) -> bool:
        if self._is_bot is None:
            return False
        try:
            return bool(self._is_bot(user_id))
        except Exception:  # noqa: BLE001 - an unreadable verdict counts as a person
            return False

    @staticmethod
    def _requested(user_id: str, request_text: str) -> bool:
        if not request_text or "<@" not in request_text:
            return False
        return user_id in ANY_MENTION.findall(CODE_SPANS.sub("", request_text))

    @staticmethod
    def _guard_wrong_addressee(
        body: str, is_owner: bool, asker_id: str, owner_user_id: str
    ) -> tuple[str, str | None]:
        m = ADDRESSED_AT_HEAD.match(body or "")
        if not m:
            return body, None
        target = m.group(1)
        if target == (asker_id or "") or (is_owner and target == owner_user_id):
            return body, None
        fixed = body[m.end() :].lstrip()
        return fixed, target

    def apply(self, body: str, ctx: GuardContext) -> GuardResult:
        fixed, wrong = self._guard_wrong_addressee(
            body, ctx.is_owner, ctx.asker_id, ctx.owner_user_id
        )
        if wrong is None:
            return GuardResult(body=body, changed=False)
        if self._bot(wrong) or self._requested(wrong, ctx.request_text):
            return GuardResult(body=body, changed=False)
        return GuardResult(body=fixed, changed=True, detail={"wrong_target": wrong})


class BotMentionGuard(OutputGuard):
    """Replaces mentions of other bots with their plain display name.

    app_mention carries no bot_id filter, so a mention another bot
    posts wakes this one. That is deliberate — it is how the test probe drives
    the whole mention-to-answer path. The loop it allows is stopped here
    instead: if this bot's answer names another bot, that bot answers, and if
    its answer names this one back they keep waking each other.

    Human mentions are left alone. Calling a person is a feature of this bot,
    and PlainMentionGuard exists to create exactly those mentions.

    A channel with `bot_mentions` on keeps the mentions of every bot except
    the one that asked. Handing work to another bot needs a real mention --
    a plain name neither links nor wakes it -- and the loop this guard exists
    to stop needs the answer to name the asker back, so only that leg is cut.

    A chat channel (`requested_only_in`) keeps a bot's mention only when the
    request being answered names that bot, by `<@ID>` or by display name.
    Keeping every bot mention instead let bots call each other round until
    the peer limit.
    """

    name: ClassVar[str] = "bot_mention"

    def __init__(
        self,
        is_bot: Callable[[str], bool],
        display_name: Callable[[str], str],
        allowed_in: Callable[[str], bool] | None = None,
        requested_only_in: Callable[[str], bool] | None = None,
    ) -> None:
        self._is_bot = is_bot
        self._display_name = display_name
        self._allowed_in = allowed_in
        self._requested_only_in = requested_only_in

    @staticmethod
    def _flag(check: Callable[[str], bool] | None, channel: str) -> bool:
        if check is None:
            return False
        try:
            return bool(check(channel))
        except Exception:  # noqa: BLE001 - an unreadable setting falls back to stripping
            return False

    def _allowed(self, channel: str) -> bool:
        return self._flag(self._allowed_in, channel)

    def _requested(self, user_id: str, request_text: str) -> bool:
        """Same reading as AddresseeGuard._requested, plus the display name:
        a request naming the bot in plain text, without its markup, counts too."""
        if not request_text:
            return False
        text = CODE_SPANS.sub("", request_text)
        if user_id in ANY_MENTION.findall(text):
            return True
        try:
            name = (self._display_name(user_id) or "").strip()
        except Exception:  # noqa: BLE001 - an unknown name is not a request
            return False
        return bool(name) and name in text

    def apply(self, body: str, ctx: GuardContext) -> GuardResult:
        if not body or "<@" not in body:
            return GuardResult(body=body, changed=False)

        # Only the asker's own mention closes the loop; the rest are calls
        # this channel is configured to allow.
        keep_others = self._allowed(ctx.channel)
        requested_only = not keep_others and self._flag(self._requested_only_in, ctx.channel)
        asker = ctx.asker_id or ""

        mask = CodeSpanMask(body)
        out = mask.masked

        targets: list[str] = []
        verdicts: dict[str, bool] = {}

        head = ADDRESSED_AT_HEAD.match(out)
        head_at = head.start(1) if head else -1

        def swap(m: re.Match[str]) -> str:
            user_id = m.group(1)
            if (
                ctx.recipient_bot_id
                and user_id == ctx.recipient_bot_id
                and m.start(1) == head_at
            ):
                return m.group(0)
            if user_id not in verdicts:
                verdicts[user_id] = self._is_bot(user_id)
            if not verdicts[user_id]:
                return m.group(0)
            if keep_others and user_id != asker:
                return m.group(0)
            if requested_only and user_id != asker and self._requested(user_id, ctx.request_text):
                return m.group(0)
            if user_id not in targets:
                targets.append(user_id)
            return self._display_name(user_id)

        out = mask.restore(ANY_MENTION.sub(swap, out))

        if not targets:
            return GuardResult(body=body, changed=False)
        return GuardResult(
            body=INNER_RUN_OF_SPACES.sub(" ", out), changed=True, detail={"targets": targets}
        )


class HumanMentionGuard(OutputGuard):
    """Replaces mentions of people with their plain display name.

    The owner asked for replies that never notify a person, in every channel.
    The prompt says so, but the transcript shows speakers as `name <@ID>` and
    the model copies that form, so the rule is enforced here in code. Bots are
    left to BotMentionGuard: handing work to a peer bot needs a real mention.
    Code spans stay untouched, as in the other guards.
    """

    name: ClassVar[str] = "human_mention"

    def __init__(
        self,
        is_bot: Callable[[str], bool],
        display_name: Callable[[str], str],
    ) -> None:
        self._is_bot = is_bot
        self._display_name = display_name

    def _bot(self, user_id: str) -> bool:
        try:
            return bool(self._is_bot(user_id))
        except Exception:  # noqa: BLE001 - an unreadable verdict counts as a person
            return False

    def apply(self, body: str, ctx: GuardContext) -> GuardResult:
        if not body or "<@" not in body:
            return GuardResult(body=body, changed=False)

        mask = CodeSpanMask(body)
        targets: list[str] = []
        verdicts: dict[str, bool] = {}

        def swap(m: re.Match[str]) -> str:
            user_id = m.group(1)
            if user_id == ctx.recipient_bot_id:
                return m.group(0)
            if user_id not in verdicts:
                verdicts[user_id] = self._bot(user_id)
            if verdicts[user_id]:
                return m.group(0)
            try:
                name = (self._display_name(user_id) or "").strip()
            except Exception:  # noqa: BLE001 - an unknown name still must not notify
                name = ""
            if user_id not in targets:
                targets.append(user_id)
            return name or "담당자"

        out = mask.restore(ANY_MENTION.sub(swap, mask.masked))
        if not targets:
            return GuardResult(body=body, changed=False)
        return GuardResult(
            body=INNER_RUN_OF_SPACES.sub(" ", out), changed=True, detail={"targets": targets}
        )


def calls_other_bot(is_bot: Callable[[str], bool], self_id: str, text: str) -> bool:
    """Whether a message names only other bots, not this one.

    More than one bot can sit in the same thread and answer the same prompt;
    a message that names one of them by mention is that bot's to answer, not
    every bot that happens to read it. A message naming nobody, or naming
    this bot among others, isn't filtered here.
    """
    called = ANY_MENTION.findall(text or "")
    if self_id and self_id in called:
        return False
    return any(is_bot(uid) for uid in called)


def talking_to_peer(
    messages: Iterable[Mapping[str, Any]],
    *,
    is_bot: Callable[[str], bool],
    self_id: str,
    upto_ts: str | None = None,
) -> bool:
    """Whether the thread's last human turn (before `upto_ts`) named a
    different bot, not this one.

    A person doesn't re-name a bot on every follow-up once a conversation
    with it has started -- they name it once and then just talk. An
    unaddressed reply right after that belongs to whichever bot was last
    named, not to whichever bot happens to be scanning the thread. Scans
    backward from the newest message so the
    *last* address wins over an older one further back; bot-authored
    messages (this bot's own included) are skipped while searching --
    only a human turn settles who was being addressed.
    """
    for m in reversed(list(messages)):
        ts = m.get("ts")
        if upto_ts and ts and float(ts) >= float(upto_ts):
            continue
        subtype = m.get("subtype")
        if m.get("bot_id") or (subtype and subtype not in HUMAN_SUBTYPES):
            continue
        called = ANY_MENTION.findall(m.get("text") or "")
        if self_id and self_id in called:
            return False
        if any(is_bot(uid) for uid in called):
            return True
    return False


class PeerExchangeLimiter:
    """Caps a bot-to-bot back-and-forth in one thread, reset the moment a
    human speaks.

    The cap alone is a trap: once a thread's count ever reaches the limit,
    every later message in it -- including one from a human who just walked
    back in -- would go unanswered forever with nothing to bring the count
    back down. That is why the reset has to ship with the cap, not after it.
    """

    def __init__(
        self, limit: int = 12, limit_for: Callable[[str], int | None] | None = None,
        trusted: Callable[[str, str, str], bool] | None = None,
    ) -> None:
        self._limit = limit
        #: (channel, user, bot_id) -> trusted delegate bot; those turns are never counted.
        self._trusted = trusted
        #: Per-channel override (channels.json peer_turn_limit). None keeps
        #: `limit`, 0 switches the cap off for that channel.
        self._limit_for = limit_for
        self._counts: dict[str, int] = {}
        self._lock = threading.Lock()

    def allowed(self, thread_ts: str, channel: str = "", *, user: str = "", bot_id: str = "") -> bool:
        """One more bot turn arrived in this thread; say whether it may run.

        Counts this call before comparing, so the call that pushes the count
        past the limit is itself the one denied.
        A channel whose peer_turn_limit is 0 is never capped.
        """
        if self._trusted is not None and self._trusted(channel, user, bot_id):
            return True
        limit = self._limit
        if channel and self._limit_for is not None:
            try:
                override = self._limit_for(channel)
            except Exception:  # noqa: BLE001 - a broken override falls back to the default limit
                override = None
            if override is not None:
                limit = override
        with self._lock:
            count = self._counts.get(thread_ts, 0) + 1
            self._counts[thread_ts] = count
            return limit == 0 or count <= limit

    @property
    def limit(self) -> int:
        return self._limit

    def count(self, thread_ts: str) -> int:
        """Bot turns counted in this thread since a human last spoke."""
        with self._lock:
            return self._counts.get(thread_ts, 0)

    def reset(self, thread_ts: str) -> None:
        """A human spoke in this thread; its bot-exchange count starts over."""
        with self._lock:
            self._counts.pop(thread_ts, None)
            if len(self._counts) > 200:
                # Don't let counts for long-dead threads accumulate forever.
                self._counts.clear()


@dataclass(frozen=True)
class Recipient:
    """Who a reply is actually going to, resolved from the trailing
    `[[RECIPIENT:...]]` marker."""

    kind: str  # "owner" | "asker" | "bot"
    bot_id: str = ""




def _mentions(body: str | None, user_id: str) -> bool:
    return any(m.group(1) == user_id for m in ANY_MENTION.finditer(body or ""))


def leading_recipient_bot(
    body: str, asker_id: str, is_bot: Callable[[str], bool]
) -> str:
    """Bot a trailing RECIPIENT tag resolves to, read before guards run."""
    m = search_tail_tag(RECIPIENT_TAG, body or "", code_examples=False)
    if not m:
        return ""
    kind, bot_id = m.group(2), m.group(3)
    if kind == "ASKER" and asker_id and is_bot(asker_id):
        return asker_id
    if kind.startswith("BOT:") and bot_id and is_bot(bot_id):
        return bot_id
    return ""


class RecipientResolver:
    """Parses the trailing `[[RECIPIENT:...]]` marker and forces a leading
    mention when the recipient turns out to be a bot.

    An `ASKER` tag folds into `BOT` when the asker turns out to be a bot --
    the model always writes ASKER for "whoever just spoke to me", and a bot
    asker still needs the leading mention to actually get notified (Slack
    mentions, unlike plain names, are what wakes a bot up). A `BOT:` tag
    naming an ID that isn't actually a bot is treated as unresolved (`None`)
    rather than posted with a stray mention -- the caller's job is to block
    posting on `None`, not this class's.
    """

    def __init__(self, is_bot: Callable[[str], bool]) -> None:
        self._is_bot = is_bot

    def resolve(self, body: str, asker_id: str = "") -> tuple[str, Recipient | None]:
        m = search_tail_tag(RECIPIENT_TAG, body or "", code_examples=False)
        if not m:
            # A bot asker still has to be woken up when the model forgot the
            # tag. Enforced here, at publish time, where the session cannot
            # drift.
            if asker_id and self._is_bot(asker_id) and not _mentions(body, asker_id):
                head = ADDRESSED_AT_HEAD.match(body or "")
                rest = (body or "")[head.end() :].lstrip() if head else (body or "").lstrip()
                rest = LEADING_SALUTATION.sub("", rest, count=1)
                return f"<@{asker_id}> {rest}".rstrip(), Recipient("bot", asker_id)
            if asker_id and self._is_bot(asker_id):
                return body, Recipient("bot", asker_id)
            return body, None
        kind, bot_id = m.group(2), m.group(3)
        # Whatever followed the tag (another trailer, like [[NOWATCH]]) is
        # kept; only the RECIPIENT tag itself is removed.
        clean = (body or "")[: m.start()].rstrip() + (m.group("trailing") or "").rstrip()
        if kind == "ASKER" and asker_id and self._is_bot(asker_id):
            kind, bot_id = "BOT", asker_id
        if kind in ("OWNER", "ASKER"):
            return clean, Recipient(kind.lower())
        if not bot_id or not self._is_bot(bot_id):
            return clean, None
        head = ADDRESSED_AT_HEAD.match(clean)
        if head:
            clean = clean[head.end() :].lstrip()
        clean = LEADING_SALUTATION.sub("", clean, count=1)
        return f"<@{bot_id}> {clean}".rstrip(), Recipient("bot", bot_id)
