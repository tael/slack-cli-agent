"""A WebClient that checks the conversation before resending a reset post.

A reset can arrive after Slack already took chat.postMessage. Raising loses the
answer when it never arrived and resending doubles it when it did, so the client
reads the target conversation first and resends only when the post is absent.
"""

from __future__ import annotations

import logging
import time
from http.client import RemoteDisconnected
from typing import Any
from urllib.error import URLError

from slack_sdk import WebClient

from .call_errors import SLACK_REPLY_ERRORS
from .connection_retry import provably_unsent

log = logging.getLogger(__name__)

VERIFIED_METHOD = "chat.postMessage"
LOOKUP_LIMIT = 20

_RESET_ERRORS = (URLError, ConnectionResetError, RemoteDisconnected)


class VerifyingWebClient(WebClient):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._own_ids: set[str] | None = None

    def api_call(self, api_method: str, **kwargs: Any) -> Any:
        if api_method != VERIFIED_METHOD:
            return super().api_call(api_method, **kwargs)
        started = time.time()
        try:
            return super().api_call(api_method, **kwargs)
        except _RESET_ERRORS as error:
            if provably_unsent(error):
                raise
            payload = kwargs.get("json") or {}
            found = self._find_own_post(payload, started)
            if found is not None:
                log.warning("연결 오류 뒤 이미 올라간 글을 확인해 다시 보내지 않는다 : ts=%s", found["ts"])
                return {"ok": True, "channel": payload.get("channel"), "ts": found["ts"], "message": found}
            log.warning("연결 오류 뒤 올라간 글을 찾지 못해 한 번 다시 보낸다 : channel=%s", payload.get("channel"))
            return super().api_call(api_method, **kwargs)

    def _find_own_post(self, payload: dict[str, Any], started: float) -> dict[str, Any] | None:
        text = payload.get("text")
        channel = payload.get("channel")
        if not text or not channel:
            return None
        try:
            ids = self._bot_ids()
            oldest = f"{started:.6f}"
            thread_ts = payload.get("thread_ts")
            if thread_ts:
                reply = self.conversations_replies(channel=channel, ts=thread_ts, oldest=oldest, limit=LOOKUP_LIMIT)
            else:
                reply = self.conversations_history(channel=channel, oldest=oldest, limit=LOOKUP_LIMIT)
            for message in reply["messages"]:
                if message.get("text") == text and (message.get("user") in ids or message.get("bot_id") in ids):
                    return dict(message)
        except SLACK_REPLY_ERRORS as error:
            log.warning("글 게시 확인 조회가 실패해 중복을 감수하고 다시 보낸다 : %s", error)
        return None

    def _bot_ids(self) -> set[str]:
        if self._own_ids is None:
            who = self.auth_test()
            self._own_ids = {v for v in (who.get("user_id"), who.get("bot_id")) if v}
        return self._own_ids
