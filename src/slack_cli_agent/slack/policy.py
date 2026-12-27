"""Decides whether a thread reply that didn't name the bot gets answered.

`considers` is split out from `answers` on purpose: it only reads channel
config, so the caller can skip the `conversations_replies` lookup (a Slack
API call) for channels that never answer unaddressed messages.

"Didn't name the bot" is not the same as "named nobody". A thread here
holds several bots, and a message naming one of the others is that one's
to answer — see `addresses_someone_else`.
"""

from __future__ import annotations

import random
import re
from collections.abc import Callable
from dataclasses import dataclass

from slack_cli_agent.config.channel import CHAT_DEFAULT, ChannelConfig
from slack_cli_agent.slack.gate import ResponseGate

# A message that opens by naming someone is addressed to that someone.
# Every caller rules out this bot's own mention before asking, so a leading
# mention reaching here always names a third party — another bot or another
# person in the thread.
# Only the leading position counts. A mention inside a sentence refers to a person rather than addressing them,
# and treating that as someone else's request would drop real work.
# Channel-wide calls (`<!here>`, `<!channel>`) use a different form and are
# not matched: those do include this bot.
_ADDRESSEE = re.compile(r"^\s*(?:<@[UW][^|>]*(?:\|[^>]*)?>[\s,:]*)+")


def addresses_someone_else(text: str) -> bool:
    """Whether this message names a third party as its addressee.

    Asking only "was anyone named?" makes this bot take a request
    addressed to another participant as its own.
    """
    return bool(_ADDRESSEE.match(text or ""))


@dataclass(frozen=True)
class ThreadState:
    """What the thread looks like at decision time."""

    joined: bool
    """Whether the bot has already spoken in this thread."""
    bot_asked: bool
    """Whether the bot's last message in the thread was left awaiting a reply."""


class ResponsePolicy:
    def __init__(self, gate: ResponseGate, draw: Callable[[], float] = random.random) -> None:
        self._gate = gate
        self._draw = draw

    def sampled(self, config: ChannelConfig | None, *, exempt: bool) -> bool:
        """Whether an unaddressed message survives the channel's `reply_ratio`.

        Applied last, after every other check said yes, so the ratio cuts
        the messages the bot would have answered rather than ones it skips
        anyway. `exempt` covers what must not be dropped by chance: the
        owner's post, a reply to the bot's own question, an attachment.
        """
        ratio = 1.0 if config is None else config.reply_ratio
        if exempt or ratio >= 1.0:
            return True
        return self._draw() < ratio

    def considers(self, config: ChannelConfig | None) -> bool:
        """Whether this channel answers at all without being named.

        An unregistered channel (config is None) takes the default, on. Who
        may be answered there is the access check's call, not this one's.
        """
        return config is None or config.answer_unaddressed

    def answers_top_level(self, config: ChannelConfig | None) -> bool:
        """Whether this channel answers a mention-less *top-level* message
        (not a thread reply). A separate key from `answer_unaddressed`: that
        one releases thread replies, this one the top-level feed, so a team
        channel can open one without the other. An
        unregistered channel (config is None) takes the default, on. The caller still
        rules out a self-mention (app_mention owns those) and a message
        naming another bot before acting on this.
        """
        return config is None or config.answer_top_level

    def answers(
        self,
        config: ChannelConfig | None,
        text: str,
        thread: ThreadState,
        *,
        has_files: bool = False,
    ) -> bool:
        """Whether to answer this particular message.

        The `chat` level moves the bar. `normal` is the default and the
        behaviour every channel had before this setting was read here, so
        a channel that never set `chat` sees no change.

            quiet   only a reply to the bot's own question (or has_files)
            normal  a thread the bot is already in, if the message wants an answer
            active  any thread in the channel, same message filter

        `has_files` is forwarded to the gate so an
        attachment can override the vocabulary filter, but it doesn't
        bypass `addresses_someone_else` or the `joined` requirement below —
        an attachment posted to a message naming someone else, or dropped
        into a thread this bot never joined, is still not this bot's to
        answer.
        """
        if not self.considers(config):
            return False
        # Checked ahead of the chat level, and ahead of `bot_asked`. Even
        # right after this bot asked something, a reply that names another
        # participant is that participant's to answer.
        if addresses_someone_else(text):
            return False
        level = config.chat if config else CHAT_DEFAULT
        if level == "quiet":
            return thread.bot_asked or has_files
        if level != "active" and not thread.joined:
            return False
        return self._gate.worth_answering(text, thread.bot_asked, has_files=has_files)
