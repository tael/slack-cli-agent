"""Shows progress as one Slack message while the engine runs.

Four implementations, picked at runtime rather than by config:

- SlackAgentStatusProgressSink turns on Slack's agent status (a "<app> is working"
  line) and off again. Nothing is posted to the thread. This is what
  the bot uses first.
- SlackTaskCardProgressSink posts a task_card block and rewrites it with
  chat.update. The card carries the current step as its title and the
  finished steps as a bulleted list.
- SlackStreamingProgressSink uses chat.startStream / appendStream, which
  appends deltas instead of rewriting the whole message. Slack grants
  these only to apps with the agent feature turned on, and only into a
  thread.
- SlackProgressSink posts once and rewrites with chat.update. It needs
  only the chat:write this bot already has for its answers, so it works
  for every bot, which is why it is the fallback.

FallbackProgressSink runs the first and drops to the next the moment it
raises — a failure on the very first call must not be the difference
between showing progress and showing nothing.

The fallback's placeholder is deleted when the request finishes, so the
thread ends up holding the answer alone. A failed delete leaves the last
step line visible, which is why the lines read as steps
rather than as an answer.
"""

from __future__ import annotations

import contextlib
import json
import logging
import uuid
from collections.abc import Callable, Sequence
from typing import Any

from slack_cli_agent.slack.call_errors import SLACK_CALL_ERRORS

from ..core.channel_kind import is_direct_message_channel
from ..observability.progress import (
    IDLE_TEXT,
    START_TEXT,
    ProgressSink,
    WorkerLine,
    fail_sink,
    set_sink_eta,
)

log = logging.getLogger(__name__)

#: Slack rejects a message over 4000 characters. Long requests can run
#: through more steps than that, so the oldest lines are dropped rather
#: than the update failing and freezing the display at whatever it last
#: showed.
MAX_LINES = 40


class SlackProgressSink:
    """One request's progress message. Not reusable across requests."""

    def __init__(self, client: Any, channel: str, thread_ts: str, bot_display_name: str = "") -> None:
        self._client = client
        self._channel = channel
        # Same rule as MessagePublisher.post: DMs have no thread to reply in.
        self._thread_ts = None if is_direct_message_channel(channel) else (thread_ts or None)
        self._bot_display_name = bot_display_name
        self._ts: str | None = None
        self._lines: list[str] = []

    def open(self, text: str) -> None:
        kwargs: dict[str, Any] = {"channel": self._channel, "text": text}
        if self._thread_ts:
            kwargs["thread_ts"] = self._thread_ts
        response = self._client.chat_postMessage(**kwargs)
        self._ts = response["ts"]
        self._lines = [text]

    def append(self, lines: Sequence[str]) -> None:
        # No message to update means open() failed; retrying the post here
        # would put the display in the middle of the thread.
        if self._ts is None:
            return
        self._lines.extend(lines)
        del self._lines[:-MAX_LINES]
        self._client.chat_update(
            channel=self._channel, ts=self._ts, text="\n".join(self._lines),
        )

    def close(self) -> None:
        if self._ts is None:
            return
        ts, self._ts = self._ts, None
        try:
            self._client.chat_delete(channel=self._channel, ts=ts)
        except SLACK_CALL_ERRORS as exc:  # a leftover progress line is worse reported than raised
            log.debug("진행 표시 삭제 실패 : %s:%s, %s", self._channel, ts, exc)


#: Titles the card ends on. They name the card as the record of the steps,
#: so a card left above the answer does not read as a second answer.
DONE_TITLE = "진행 내역 · 완료"
FAILED_TITLE = "진행 내역 · 오류로 끝남"


#: Workers shown on one card; the oldest are dropped first, like main lines.
MAX_WORKERS = 10


def _rich_item(text: str, *, bold: bool = False) -> dict[str, Any]:
    element: dict[str, Any] = {"type": "text", "text": text}
    if bold:
        element["style"] = {"bold": True}
    return {"type": "rich_text_section", "elements": [element]}


def _task_card_details(
    lines: Sequence[str], workers: Sequence[tuple[str, str]] = (), eta: str = "",
) -> dict[str, Any]:
    items = [_rich_item(eta, bold=True)] if eta else []
    items.extend(_rich_item(line) for line in lines)
    for header, label in workers:
        items.append(_rich_item(header, bold=True))
        items.append(_rich_item(f"└ {label}"))
    return {
        "type": "rich_text",
        "elements": [{"type": "rich_text_list", "style": "bullet", "elements": items}],
    }


class SlackTaskCardProgressSink:
    """One request's progress card. Not reusable across requests.

    Posts a task_card block and rewrites it with chat.update, same calls as
    SlackProgressSink. The card's title holds the step running now and its
    details hold the steps already done, so the last state stays readable
    without the lines having to read as a sentence.

    Slack takes status only as in_progress / complete / error; completed,
    failed and cancelled come back as invalid_blocks.

    keep_on_close leaves the finished card in the thread above the answer,
    with its steps still expanded: status complete, or error after fail().
    Set it False to get SlackProgressSink's behaviour, where the display is
    deleted and the thread holds the answer alone.
    """

    def __init__(
        self,
        client: Any,
        channel: str,
        thread_ts: str,
        bot_display_name: str = "",
        *,
        keep_on_close: bool = True,
    ) -> None:
        self._client = client
        # Same rule as MessagePublisher.post: DMs have no thread to reply in.
        self._thread_ts = None if is_direct_message_channel(channel) else (thread_ts or None)
        self._channel = channel
        self._bot_display_name = bot_display_name
        self._keep_on_close = keep_on_close
        # Kept for the life of the request: Slack treats an update that
        # changes task_id as a different task.
        self._task_id = str(uuid.uuid4())
        self._ts: str | None = None
        self._lines: list[str] = []
        # One entry per subagent, keyed by agent_id: header and its latest tool label.
        self._workers: dict[str, tuple[str, str]] = {}
        self._title = ""
        self._shown: tuple[str, str, str] | None = None
        self._failed = False
        # First line of the card's details: expected duration, then the elapsed time.
        self._eta = ""

    def set_eta(self, text: str, *, final: bool = False) -> None:
        """Sets the ETA line. Redraws a posted card unless close() is about to."""
        self._eta = text
        if final or self._ts is None or self._fingerprint(self._title, "in_progress") == self._shown:
            return
        self._update(self._title, "in_progress")

    def fail(self) -> None:
        """Marks the request as ended by an error; close() then leaves status error."""
        self._failed = True

    def open(self, text: str) -> None:
        # FallbackProgressSink replays what was shown so far as one string,
        # so the first text can already hold several lines.
        if isinstance(text, WorkerLine):
            self._lines = []
            self._workers[text.agent_id] = (text.header, text.label)
            title = self._title = text.label
        else:
            self._lines = [line for line in text.splitlines() if line.strip()] or [text]
            title = self._title = self._lines[-1]
        card = self._card(title, "in_progress")
        kwargs: dict[str, Any] = {"channel": self._channel, "text": title, "blocks": [card]}
        if self._thread_ts:
            kwargs["thread_ts"] = self._thread_ts
        response = self._client.chat_postMessage(**kwargs)
        self._ts = response["ts"]
        self._shown = self._fingerprint(title, "in_progress")

    def append(self, lines: Sequence[str]) -> None:
        # No message to update means open() failed; see SlackProgressSink.
        if self._ts is None:
            return
        title = self._title
        for line in lines:
            if isinstance(line, WorkerLine):
                # Re-insert so the most recently active worker sorts last.
                self._workers.pop(line.agent_id, None)
                self._workers[line.agent_id] = (line.header, line.label)
                title = line.label
            else:
                self._lines.append(line)
                title = line
        self._title = title
        del self._lines[:-MAX_LINES]
        while len(self._workers) > MAX_WORKERS:
            del self._workers[next(iter(self._workers))]
        # Slack rate-limits chat.update, and a tick that changed nothing the card shows is not worth one.
        if self._fingerprint(title, "in_progress") == self._shown:
            return
        self._update(title, "in_progress")

    def close(self) -> None:
        if self._ts is None:
            return
        ts, self._ts = self._ts, None
        try:
            if self._keep_on_close:
                if self._failed:
                    self._update(FAILED_TITLE, "error", ts=ts)
                else:
                    self._update(DONE_TITLE, "complete", ts=ts)
            else:
                self._client.chat_delete(channel=self._channel, ts=ts)
        except SLACK_CALL_ERRORS as exc:  # a leftover card is worse reported than raised
            log.debug("진행 카드 정리 실패 : %s:%s, %s", self._channel, ts, exc)

    def _update(self, title: str, status: str, ts: str | None = None) -> None:
        self._client.chat_update(
            channel=self._channel,
            ts=ts or self._ts,
            text=title,
            blocks=[self._card(title, status)],
        )
        self._shown = self._fingerprint(title, status)

    def _fingerprint(self, title: str, status: str) -> tuple[str, str, str]:
        return (title, status, json.dumps(self._card(title, status)["details"], sort_keys=True))

    def _card(self, title: str, status: str) -> dict[str, Any]:
        return {
            "type": "task_card",
            "task_id": self._task_id,
            "title": title,
            "status": status,
            "details": _task_card_details(self._lines, list(self._workers.values()), self._eta),
        }


class SlackAgentStatusProgressSink:
    """One request's progress shown as Slack's agent status.

    Puts nothing in the thread: agents.sessions.setStatus turns on the
    status line Slack draws under the thread and turns it off again, so
    the thread ends up holding the answer alone without a delete.

    The status takes only Slack's own values (active, processing,
    suspended, closed); a free-text step label comes back as
    invalid_arguments, so append() is a no-op and the step lines are not
    shown. Needs the app's agent feature;
    a workspace without it raises on open() and FallbackProgressSink drops
    to the task card.
    """

    def __init__(self, client: Any, channel: str, thread_ts: str) -> None:
        if not thread_ts:
            raise ProgressStreamUnavailable(f"상태를 걸 스레드가 없다 : {channel}")
        self._client = client
        self._channel = channel
        self._thread_ts = thread_ts
        self._on = False

    def open(self, text: str) -> None:
        self._set("processing")
        self._on = True

    def append(self, lines: Sequence[str]) -> None:
        return None

    def close(self) -> None:
        if not self._on:
            return
        self._on = False
        # A status left on is worse reported than raised; _set already logged it.
        with contextlib.suppress(Exception):
            self._set("active")

    def _set(self, status: str) -> None:
        try:
            self._client.api_call("agents.sessions.setStatus", json={
                "channel_id": self._channel,
                "thread_ts": self._thread_ts,
                "status": status,
            })
        except SLACK_CALL_ERRORS as exc:
            log.warning(
                "에이전트 상태 설정 실패 : status=%s %s:%s %s",
                status, self._channel, self._thread_ts, exc,
            )
            raise
        log.info("에이전트 상태 설정 : status=%s %s:%s", status, self._channel, self._thread_ts)


class ProgressStreamUnavailable(RuntimeError):
    """Raised when this request has nowhere to stream into.

    Separate from an API failure: it is decided before any call goes out,
    so FallbackProgressSink switches without spending a request.
    """


_SINK_ERRORS = (ProgressStreamUnavailable, *SLACK_CALL_ERRORS)


class SlackStreamingProgressSink:
    """One request's progress stream. Not reusable across requests.

    chat.appendStream sends only the new lines, so there is no MAX_LINES
    equivalent here — the rewrite sink needs one because it resends the
    whole text every tick and Slack rejects a message over 4000
    characters.
    """

    def __init__(
        self,
        client: Any,
        channel: str,
        thread_ts: str,
        *,
        team_id: str,
        user_id: str,
        bot_display_name: str = "",
    ) -> None:
        # chat.startStream takes thread_ts as required, and MessagePublisher.post's
        # rule is that a DM has no thread to reply in. Streaming into one would
        # put the progress display somewhere the answer never goes.
        if is_direct_message_channel(channel) or not thread_ts:
            raise ProgressStreamUnavailable(f"스트리밍할 스레드가 없다 : {channel}")
        # Both recipient ids are required by the API, not optional as the SDK
        # signature suggests — a missing one comes back as
        # missing_recipient_team_id / missing_recipient_user_id. Checked here so
        # an identity lookup that hasn't resolved yet costs a switch rather than
        # a rejected request every tick.
        if not team_id or not user_id:
            raise ProgressStreamUnavailable(
                f"스트리밍 수신자를 모른다 : team={team_id!r} user={user_id!r}"
            )
        self._client = client
        self._channel = channel
        self._thread_ts = thread_ts
        self._team_id = team_id
        self._user_id = user_id
        self._bot_display_name = bot_display_name
        self._ts: str | None = None

    def open(self, text: str) -> None:
        kwargs: dict[str, Any] = {
            "channel": self._channel,
            "thread_ts": self._thread_ts,
            "markdown_text": text,
            "recipient_team_id": self._team_id,
            "recipient_user_id": self._user_id,
        }
        response = self._client.chat_startStream(**kwargs)
        self._ts = response["ts"]

    def append(self, lines: Sequence[str]) -> None:
        # Same reason as the rewrite sink: no ts means open() failed.
        if self._ts is None:
            return
        self._client.chat_appendStream(
            channel=self._channel, ts=self._ts, markdown_text="\n" + "\n".join(lines),
        )

    def close(self) -> None:
        if self._ts is None:
            return
        ts, self._ts = self._ts, None
        # Stop first: deleting a live stream leaves Slack holding an open
        # one, and the delete is what the thread's final shape depends on.
        for call, what in ((self._client.chat_stopStream, "종료"),
                           (self._client.chat_delete, "삭제")):
            try:
                call(channel=self._channel, ts=ts)
            except SLACK_CALL_ERRORS as exc:  # a leftover line is worse reported than raised
                log.debug("진행 스트림 %s 실패 : %s:%s, %s", what, self._channel, ts, exc)


class FallbackProgressSink:
    """Streams progress, and switches to the rewrite sink once streaming fails.

    The switch is remembered for the rest of the request: streaming is
    granted per app, so a failure on the first call is a failure on every
    call after, and retrying each tick would cost one rejected request per
    tick. Lines shown so far are replayed into the new sink, so the switch
    doesn't lose what the person was already reading.
    """

    def __init__(
        self,
        primary_factory: Callable[[], ProgressSink],
        fallback_factory: Callable[[], ProgressSink],
    ) -> None:
        self._fallback_factory = fallback_factory
        self._lines: list[str] = []
        self._eta = ""
        self._streaming = True
        try:
            self._sink: ProgressSink = primary_factory()
        except _SINK_ERRORS as exc:  # see ProgressSink
            log.debug("진행 스트리밍을 쓸 수 없다, 고쳐 쓰기로 연다 : %s", exc)
            self._sink = fallback_factory()
            self._streaming = False

    def open(self, text: str) -> None:
        self._lines = [text]
        self._attempt(lambda sink: sink.open(text))

    def append(self, lines: Sequence[str]) -> None:
        self._lines.extend(lines)
        self._attempt(lambda sink: sink.append(list(lines)))

    def fail(self) -> None:
        fail_sink(self._sink)

    def set_eta(self, text: str, *, final: bool = False) -> None:
        self._eta = text
        set_sink_eta(self._sink, text, final=final)

    def close(self) -> None:
        # No fallback at close: there is nothing left to show, and a failed
        # teardown is already tolerated by ProgressSession.
        self._sink.close()

    def _attempt(self, action: Callable[[ProgressSink], None]) -> None:
        try:
            action(self._sink)
            return
        except _SINK_ERRORS as exc:
            # A failure to rewrite is a Slack-side problem, not a display one. ProgressSession swallows it, so the
            # request still answers.
            if not self._streaming:
                raise
            log.info("진행 스트리밍 실패, 고쳐 쓰기로 전환 : %s", exc)
        self._switch()

    def _switch(self) -> None:
        self._streaming = False
        failed, self._sink = self._sink, self._fallback_factory()
        try:
            failed.close()
        except SLACK_CALL_ERRORS as exc:  # see ProgressSink
            log.debug("스트리밍 표시 정리 실패 : %s", exc)
        # Replayed before open() so the new card's first post carries it.
        set_sink_eta(self._sink, self._eta)
        self._sink.open("\n".join(self._lines))


class DeferredCardSink:
    """Holds the card back until there is a real step line.

    The start and idle lines only say the bot is working, which the agent
    status already shows, so they never reach the card.
    """

    def __init__(self, card: ProgressSink) -> None:
        self._card = card
        self._opened = False

    def open(self, text: str) -> None:
        self.append(text.splitlines() if text != START_TEXT else [])

    def append(self, lines: Sequence[str]) -> None:
        steps = [line for line in lines if line not in (START_TEXT, IDLE_TEXT)]
        if not steps:
            return
        if not self._opened:
            # Set first: a failed post must not be retried further down the thread.
            self._opened = True
            self._card.open(steps.pop(0))
        if steps:
            self._card.append(steps)

    def fail(self) -> None:
        if self._opened:
            fail_sink(self._card)

    def set_eta(self, text: str, *, final: bool = False) -> None:
        # An unposted card only stores the line, so it is in the first post.
        set_sink_eta(self._card, text, final=final)

    def close(self) -> None:
        if self._opened:
            self._card.close()


class StatusWithCardProgressSink:
    """Agent status and the step card shown together.

    The status line says the bot is working; the card, built by card_factory,
    carries the step lines. A None card_factory means no card: the status
    alone shows the request is running. A status that cannot be set is dropped for the
    rest of the request and the card carries on alone, so losing the agent
    feature costs the status line and nothing else. card_factory's own
    fallback (card to plain lines) is left to the sink it returns.
    """

    def __init__(
        self,
        status_factory: Callable[[], ProgressSink],
        card_factory: Callable[[], ProgressSink] | None,
    ) -> None:
        self._status: ProgressSink | None
        try:
            self._status = status_factory()
        except _SINK_ERRORS as exc:  # see ProgressSink
            log.debug("에이전트 상태를 쓸 수 없다, 카드만 연다 : %s", exc)
            self._status = None
        self._card: ProgressSink | None = card_factory() if card_factory is not None else None

    def open(self, text: str) -> None:
        if self._status is not None:
            try:
                self._status.open(text)
            except _SINK_ERRORS as exc:
                log.info("에이전트 상태 실패, 카드만 쓴다 : %s", exc)
                self._status = None
        if self._card is not None:
            self._card.open(text)

    def append(self, lines: Sequence[str]) -> None:
        if self._card is not None:
            self._card.append(lines)

    def fail(self) -> None:
        if self._card is not None:
            fail_sink(self._card)

    def set_eta(self, text: str, *, final: bool = False) -> None:
        if self._card is not None:
            set_sink_eta(self._card, text, final=final)

    def close(self) -> None:
        # Both are closed even if the first raises: a status left on or a card
        # left standing is worse than a swallowed error.
        try:
            if self._status is not None:
                self._status.close()
        finally:
            if self._card is not None:
                self._card.close()
