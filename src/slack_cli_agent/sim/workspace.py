"""In-memory Slack workspace that stands in for the Web API client.

The bot's code talks to it exactly as it talks to `slack_sdk.WebClient`, so
the request path runs unchanged without a Slack connection. State is saved to
one JSON file so a thread can be continued from a later run.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SIM_TEAM_ID = "T0SIM0000"


class SimResponse(dict[str, Any]):
    """`slack_sdk.SlackResponse` look-alike: dict access plus `.data`."""

    @property
    def data(self) -> dict[str, Any]:
        return dict(self)


@dataclass(frozen=True)
class SimEvent:
    kind: str
    channel: str
    ts: str
    thread_ts: str
    author: str
    text: str


Observer = Callable[[SimEvent], None]


def block_text(blocks: Any) -> str:
    """Visible text of the block kinds the publisher sends."""
    parts: list[str] = []
    for block in blocks or ():
        if not isinstance(block, Mapping):
            continue
        text = block.get("text")
        if isinstance(text, Mapping):
            text = text.get("text")
        if isinstance(text, str) and text:
            parts.append(text)
        for element in block.get("elements") or ():
            if isinstance(element, Mapping) and isinstance(element.get("text"), str):
                parts.append(element["text"])
    return "\n".join(parts)


def visible_text(message: Mapping[str, Any]) -> str:
    """What Slack shows: the blocks when there are any, `text` being only the notification fallback."""
    shown = block_text(message.get("blocks"))
    return shown or str(message.get("text") or "")


class SimWorkspace:
    def __init__(
        self,
        path: Path,
        *,
        bot_name: str,
        bot_user_id: str,
        bot_id: str,
        users: Mapping[str, str],
        channels: Mapping[str, str],
        observer: Observer | None = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._path = path
        self._lock = threading.RLock()
        self._now = now
        self._last_ts = 0.0
        self.bot_name = bot_name
        self.bot_user_id = bot_user_id
        self.bot_id = bot_id
        self._observer = observer
        self.unknown_calls: list[str] = []
        self.uploads: list[dict[str, Any]] = []
        self._state: dict[str, Any] = {"messages": {}, "users": {}, "channels": {}, "last_thread": {}}
        if path.exists():
            self._state.update(json.loads(path.read_text(encoding="utf-8")))
        self._state["users"].update(users)
        self._state["users"][bot_user_id] = bot_name
        self._state["channels"].update(channels)

    def save(self) -> None:
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._state, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self._path)

    def _next_ts(self) -> str:
        with self._lock:
            value = max(self._now(), self._last_ts + 0.000001)
            self._last_ts = value
            return f"{value:.6f}"

    def _messages(self, channel: str) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = self._state["messages"].setdefault(channel, [])
        return messages

    def _find(self, channel: str, ts: str) -> dict[str, Any] | None:
        for message in self._messages(channel):
            if message["ts"] == ts:
                return message
        return None

    def _emit(self, kind: str, message: Mapping[str, Any], text: str | None = None) -> None:
        if self._observer is None:
            return
        author = self._state["users"].get(str(message.get("user") or ""), str(message.get("user") or ""))
        self._observer(SimEvent(
            kind=kind, channel=str(message.get("channel") or ""), ts=str(message["ts"]),
            thread_ts=str(message.get("thread_ts") or message["ts"]), author=author,
            text=visible_text(message) if text is None else text,
        ))

    def name_channels(self, channels: Mapping[str, str]) -> None:
        with self._lock:
            self._state["channels"].update(channels)

    def channel_name(self, channel: str) -> str:
        return str(self._state["channels"].get(channel, ""))

    def channel_by_name(self, name: str) -> str:
        for channel_id, channel_name in self._state["channels"].items():
            if channel_name == name:
                return str(channel_id)
        return ""

    def last_thread(self, channel: str) -> str:
        return str(self._state["last_thread"].get(channel, ""))

    def thread(self, channel: str, thread_ts: str) -> list[dict[str, Any]]:
        with self._lock:
            return [
                dict(m) for m in self._messages(channel)
                if m["ts"] == thread_ts or m.get("thread_ts") == thread_ts
            ]

    def post_user_message(self, channel: str, user: str, text: str, thread_ts: str = "") -> dict[str, Any]:
        """Adds a person's message the way Slack would, before its event goes out."""
        with self._lock:
            ts = self._next_ts()
            message: dict[str, Any] = {"type": "message", "channel": channel, "user": user, "text": text, "ts": ts}
            if thread_ts:
                message["thread_ts"] = thread_ts
            self._messages(channel).append(message)
            self._state["last_thread"][channel] = thread_ts or ts
            return dict(message)

    def _bot_message(self, channel: str, text: str, blocks: Any, thread_ts: str | None) -> dict[str, Any]:
        message: dict[str, Any] = {
            "type": "message", "channel": channel, "user": self.bot_user_id, "bot_id": self.bot_id,
            "text": text or block_text(blocks), "ts": self._next_ts(),
        }
        if blocks:
            message["blocks"] = blocks
        if thread_ts:
            message["thread_ts"] = str(thread_ts)
        return message

    def chat_postMessage(self, *, channel: str, text: str = "", blocks: Any = None,
                         thread_ts: str | None = None, **_: Any) -> SimResponse:
        with self._lock:
            message = self._bot_message(channel, text, blocks, thread_ts)
            self._messages(channel).append(message)
        self._emit("post", message)
        return SimResponse(ok=True, channel=channel, ts=message["ts"], message=dict(message))

    def chat_postEphemeral(self, *, channel: str, user: str, text: str = "", blocks: Any = None,
                           thread_ts: str | None = None, **_: Any) -> SimResponse:
        message = self._bot_message(channel, text, blocks, thread_ts)
        self._emit("ephemeral", message)
        return SimResponse(ok=True, message_ts=message["ts"])

    def chat_update(self, *, channel: str, ts: str, text: str = "", blocks: Any = None, **_: Any) -> SimResponse:
        with self._lock:
            message = self._find(channel, ts)
            if message is None:
                return SimResponse(ok=False, error="message_not_found")
            message["text"] = text or block_text(blocks)
            if blocks is not None:
                message["blocks"] = blocks
        self._emit("update", message)
        return SimResponse(ok=True, channel=channel, ts=ts, text=message["text"])

    def chat_delete(self, *, channel: str, ts: str, **_: Any) -> SimResponse:
        with self._lock:
            message = self._find(channel, ts)
            if message is None:
                return SimResponse(ok=False, error="message_not_found")
            self._messages(channel).remove(message)
        self._emit("delete", message)
        return SimResponse(ok=True, channel=channel, ts=ts)

    def chat_startStream(self, *, channel: str, thread_ts: str | None = None,
                         markdown_text: str = "", **_: Any) -> SimResponse:
        with self._lock:
            message = self._bot_message(channel, markdown_text, None, thread_ts)
            message["streaming"] = True
            self._messages(channel).append(message)
        self._emit("stream", message)
        return SimResponse(ok=True, channel=channel, ts=message["ts"])

    def chat_appendStream(self, *, channel: str, ts: str, markdown_text: str = "", **_: Any) -> SimResponse:
        with self._lock:
            message = self._find(channel, ts)
            if message is None:
                return SimResponse(ok=False, error="message_not_found")
            message["text"] = message.get("text", "") + markdown_text
        self._emit("stream", message, text=markdown_text.lstrip("\n"))
        return SimResponse(ok=True, channel=channel, ts=ts)

    def chat_stopStream(self, *, channel: str, ts: str, markdown_text: str = "", **_: Any) -> SimResponse:
        with self._lock:
            message = self._find(channel, ts)
            if message is None:
                return SimResponse(ok=False, error="message_not_found")
            message["text"] = message.get("text", "") + markdown_text
            message.pop("streaming", None)
        return SimResponse(ok=True, channel=channel, ts=ts)

    def chat_getPermalink(self, *, channel: str, message_ts: str, **_: Any) -> SimResponse:
        compact = message_ts.replace(".", "")
        return SimResponse(ok=True, permalink=f"https://sim.slack.local/archives/{channel}/p{compact}")

    def conversations_replies(self, *, channel: str, ts: str, limit: int | None = None,
                              oldest: str | None = None, latest: str | None = None, **_: Any) -> SimResponse:
        messages = self.thread(channel, ts)
        if oldest:
            messages = [m for m in messages if float(m["ts"]) >= float(oldest)]
        if latest:
            messages = [m for m in messages if float(m["ts"]) <= float(latest)]
        if limit:
            messages = messages[: int(limit)]
        return SimResponse(ok=True, messages=messages, has_more=False, response_metadata={"next_cursor": ""})

    def conversations_history(self, *, channel: str, limit: int | None = None,
                              oldest: str | None = None, latest: str | None = None, **_: Any) -> SimResponse:
        with self._lock:
            top = [dict(m) for m in self._messages(channel) if m.get("thread_ts") in (None, m["ts"])]
            for message in top:
                replies = [
                    m for m in self._messages(channel)
                    if m.get("thread_ts") == message["ts"] and m["ts"] != message["ts"]
                ]
                if replies:
                    message["reply_count"] = len(replies)
                    message["latest_reply"] = replies[-1]["ts"]
        if oldest:
            top = [m for m in top if float(m["ts"]) >= float(oldest)]
        if latest:
            top = [m for m in top if float(m["ts"]) <= float(latest)]
        top.reverse()
        if limit:
            top = top[: int(limit)]
        return SimResponse(ok=True, messages=top, has_more=False, response_metadata={"next_cursor": ""})

    def conversations_info(self, *, channel: str, **_: Any) -> SimResponse:
        is_im = channel.startswith("D")
        return SimResponse(ok=True, channel={
            "id": channel, "name": self.channel_name(channel), "is_im": is_im,
            "is_channel": not is_im, "is_private": False, "is_member": True,
        })

    def conversations_open(self, *, users: Any = None, **_: Any) -> SimResponse:
        user = users[0] if isinstance(users, (list, tuple)) else str(users or "").split(",")[0]
        return SimResponse(ok=True, channel={"id": f"D{user.lstrip('U')}"})

    def conversations_members(self, *, channel: str, **_: Any) -> SimResponse:
        return SimResponse(ok=True, members=list(self._state["users"]), response_metadata={"next_cursor": ""})

    def conversations_join(self, *, channel: str, **_: Any) -> SimResponse:
        return SimResponse(ok=True, channel={"id": channel})

    def reactions_add(self, *, channel: str, timestamp: str, name: str, **_: Any) -> SimResponse:
        return self._react(channel, timestamp, name, add=True)

    def reactions_remove(self, *, channel: str, timestamp: str, name: str, **_: Any) -> SimResponse:
        return self._react(channel, timestamp, name, add=False)

    def _react(self, channel: str, ts: str, name: str, *, add: bool) -> SimResponse:
        with self._lock:
            message = self._find(channel, ts)
            if message is None:
                return SimResponse(ok=False, error="message_not_found")
            names: list[str] = message.setdefault("reactions_sim", [])
            if add and name not in names:
                names.append(name)
            elif not add and name in names:
                names.remove(name)
            else:
                return SimResponse(ok=False, error="already_reacted" if add else "no_reaction")
        self._emit("react" if add else "unreact", message, text=name)
        return SimResponse(ok=True)

    def auth_test(self, **_: Any) -> SimResponse:
        return SimResponse(ok=True, user_id=self.bot_user_id, user=self.bot_name, bot_id=self.bot_id,
                           team_id=SIM_TEAM_ID, team="sim", url="https://sim.slack.local/")

    def users_info(self, *, user: str, **_: Any) -> SimResponse:
        name = self._state["users"].get(user, user)
        is_bot = user == self.bot_user_id
        return SimResponse(ok=True, user={
            "id": user, "name": name, "real_name": name, "is_bot": is_bot, "team_id": SIM_TEAM_ID,
            "profile": {"display_name": name, "real_name": name, **({"bot_id": self.bot_id} if is_bot else {})},
        })

    def users_list(self, **_: Any) -> SimResponse:
        members = [self.users_info(user=u)["user"] for u in self._state["users"]]
        return SimResponse(ok=True, members=members, response_metadata={"next_cursor": ""})

    def bots_info(self, *, bot: str, **_: Any) -> SimResponse:
        if bot != self.bot_id:
            return SimResponse(ok=False, error="bot_not_found")
        return SimResponse(ok=True, bot={"id": bot, "user_id": self.bot_user_id, "name": self.bot_name})

    def files_upload_v2(self, **kwargs: Any) -> SimResponse:
        self.uploads.append({k: v for k, v in kwargs.items() if k != "content"})
        channel = str(kwargs.get("channel") or "")
        title = str(kwargs.get("title") or kwargs.get("filename") or "file")
        message = self._bot_message(channel, f"[파일 {title}]", None, kwargs.get("thread_ts"))
        self._emit("upload", message)
        file_id = f"F{len(self.uploads):08d}"
        return SimResponse(ok=True, file={"id": file_id, "title": title}, files=[{"id": file_id, "title": title}])

    def files_info(self, *, file: str, **_: Any) -> SimResponse:
        return SimResponse(ok=True, file={"id": file, "shares": {}})

    def assistant_threads_setSuggestedPrompts(self, **_: Any) -> SimResponse:
        return SimResponse(ok=True)

    def assistant_threads_setStatus(self, **_: Any) -> SimResponse:
        return SimResponse(ok=True)

    def api_call(self, api_method: str, *, params: Mapping[str, Any] | None = None,
                 json: Mapping[str, Any] | None = None, **_: Any) -> SimResponse:
        name = api_method.replace(".", "_")
        if not callable(getattr(type(self), name, None)):
            self._record_unknown(api_method)
            return SimResponse(ok=True)
        return getattr(self, name)(**dict(params or json or {}))  # type: ignore[no-any-return]

    def agents_sessions_setStatus(self, **_: Any) -> SimResponse:
        return SimResponse(ok=True)

    def _record_unknown(self, name: str) -> None:
        with self._lock:
            if name not in self.unknown_calls:
                self.unknown_calls.append(name)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)

        def call(*_: Any, **__: Any) -> SimResponse:
            self._record_unknown(name)
            return SimResponse(ok=True)

        return call
