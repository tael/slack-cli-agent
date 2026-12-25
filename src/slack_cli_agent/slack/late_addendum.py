"""Re-checks a thread right before posting a reply that's already been composed.

Composing a reply takes time, and a human can post to the thread in
the meantime. Posting without checking would answer a question that's
already moot.

Slack reads go through the injected reliability.ports.HistoryReader
port rather than directly — this module only turns the result into a
transcript string.

When messages land in a thread in quick succession, two code paths
could consume the same one. ThreadConsumption records the messages
already absorbed so both paths see the same set.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from datetime import datetime

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.markers import LATE_ADDENDUM_LEAD
from slack_cli_agent.observability.notices import NoticeCatalog
from slack_cli_agent.reliability.ports import HistoryReader
from slack_cli_agent.slack.identity import BotIdentity
from slack_cli_agent.slack.mentions import CalledNames
from slack_cli_agent.slack.message_kind import MessageKind
from slack_cli_agent.slack.speaker import SpeakerNamer

from ..core.timezones import KST


class ThreadConsumption:
    """The messages already folded into a reply, by channel and timestamp.

    Exact messages rather than the latest timestamp: a message the recheck did
    not fold in (a file without text) can be older than one it did. Not per
    thread either, since every DM message is its own thread.
    Guarded by a lock since multiple runs can touch the same channel
    concurrently.
    """

    def __init__(self) -> None:
        self._consumed: set[tuple[str, str]] = set()
        self._lock = threading.Lock()

    def mark(self, channel: str, stamps: Iterable[str]) -> None:
        """Records the messages at these timestamps as absorbed."""
        with self._lock:
            self._consumed.update((channel, ts) for ts in stamps if ts)

    def covers(self, channel: str, ts: str | None) -> bool:
        """Whether a reply already folded in the message at ts."""
        with self._lock:
            return (channel, ts) in self._consumed


class LateAddendumChecker:
    def __init__(
        self,
        history: HistoryReader,
        notices: NoticeCatalog,
        name_resolver: Callable[[str], str],
        settings: RuntimeSettings,
        identity: BotIdentity,
        bot_display_name: str,
        owner_user_id: str = "",
        owner_display_name: str = "",
        group_resolver: Callable[[str], str] | None = None,
    ) -> None:
        self._history = history
        self._notices = notices
        self._settings = settings
        # MessageKind.is_human already filters out bot messages before they
        # reach here, but we don't lean on that — if it ever changes, this
        # bot's own messages would show up as "unknown bot".
        self._speaker = SpeakerNamer(
            name_resolver=name_resolver,
            is_self=identity.is_self,
            bot_display_name=bot_display_name,
            owner_user_id=owner_user_id,
            owner_display_name=owner_display_name,
        )
        self._kind = MessageKind()
        # Same shape as the transcript: body raw, direction in the head.
        # Two different shapes would read as two different people.
        self._called = CalledNames(name_resolver, group_resolver)

    def check(
        self,
        channel: str,
        thread_ts: str,
        ts: str | float,
        scope: str = "thread",
    ) -> tuple[str, tuple[str, ...]]:
        """Reads messages that landed after `ts` and formats them as a transcript.

        Returns (transcript, timestamps it answers in full), or ("", ()) if
        there's nothing new — including when the read itself is
        inconclusive. "Don't know" is treated the same as "nothing new".
        A message with files is in the transcript but not in the timestamps:
        only its text is read here, so its own turn still has to read the files.
        """
        base_ts = float(ts)
        limit = self._settings.history_max_msgs
        if scope == "channel":
            msgs = self._history.read_history(channel, base_ts, limit)
            if msgs is None:
                return "", ()
        else:
            msgs = self._history.read_thread(channel, thread_ts, limit, oldest=base_ts)

        lines: list[str] = []
        absorbed: list[str] = []
        # Channel history comes newest first, a thread oldest first.
        for m in sorted(msgs, key=lambda m: float(m.get("ts", 0) or 0)):
            if not self._kind.is_human(m):
                continue
            mts = float(m.get("ts", 0) or 0)
            if mts <= base_ts:
                continue
            text = (m.get("text") or "").strip()
            if not text or self._notices.is_notice(text):
                continue
            when = datetime.fromtimestamp(mts, KST).strftime("%H:%M:%S")
            who = self._speaker.speaker_of(m)
            called = self._called.called_in(text)
            head = f"{who} -> {', '.join(called)}" if called else who
            lines.append(f"[{when} {head}]\n{text}")
            if not m.get("files"):
                absorbed.append(str(m.get("ts")))
        return "\n\n".join(lines), tuple(absorbed)


def late_addendum_prompt(addendum: str) -> str:
    """Wraps late-arriving thread messages into a prompt asking the
    model to fold them into the not-yet-posted reply.

    States up front, explicitly, that the earlier reply hasn't been
    posted and nobody has seen it. Told otherwise, the model points to
    content that isn't on Slack yet.
    """
    return (
        f"{LATE_ADDENDUM_LEAD}\n"
        "그 답은 사람이 본 적이 없다. 이 대화 어디에도 없다.\n"
        "올리기 직전에 이 스레드 아래로 말이 새로 달린 것을 발견했다.\n"
        "대괄호 안이 시각과 그 말을 한 사람이다.\n\n"
        "===== 새로 달린 말 =====\n\n"
        f"{addendum}\n\n"
        "===== 여기까지다 =====\n\n"
        "지금 낼 답 하나가 이 스레드에 올라가는 전부다.\n"
        "방금 만든 답의 내용을 빠짐없이 담고, 새로 달린 말에 대한 답을 더한다.\n"
        "앞 답이 이미 있다고 보고 그리로 가리키지 않는다. 가리킬 곳이 없다.\n"
        "목록, 표, 링크, 티켓 번호를 줄이거나 생략하지 않는다.\n"
        "방금 낸 답이 새로 달린 말과 어긋나는 부분만 그에 맞게 고친다.\n"
        "달라질 것이 없으면 방금 만든 답을 그대로 다시 낸다."
    )
