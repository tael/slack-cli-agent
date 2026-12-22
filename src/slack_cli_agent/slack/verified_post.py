"""A WebClient that checks the conversation before resending a reset post.

A reset can arrive after Slack already took chat.postMessage. Raising loses the
answer when it never arrived and resending doubles it when it did, so the client
reads the target conversation first and resends only when the post is absent.

The post is recognised by an id carried in its message metadata. Text cannot
serve: Slack rewrites it on storage (entities, link markup, emoji names).
"""

from __future__ import annotations

import logging
import time
import uuid
from http.client import RemoteDisconnected
from typing import Any
from urllib.error import URLError

from slack_sdk import WebClient

from .call_errors import SLACK_REPLY_ERRORS
from .connection_retry import provably_unsent

log = logging.getLogger(__name__)

VERIFIED_METHOD = "chat.postMessage"
POST_ID_EVENT = "sca_post"
POST_ID_KEY = "sca_post_id"
# The lookup starts this far before the local start time, so a local clock
# running ahead of Slack does not hide the post.
CLOCK_MARGIN_SECONDS = 60.0
LOOKUP_LIMIT = 100

_RESET_ERRORS = (URLError, ConnectionResetError, RemoteDisconnected)


def _with_post_id(payload: dict[str, Any], post_id: str) -> dict[str, Any]:
    metadata = dict(payload.get("metadata") or {"event_type": POST_ID_EVENT})
    metadata["event_payload"] = {**(metadata.get("event_payload") or {}), POST_ID_KEY: post_id}
    return {**payload, "metadata": metadata}


class VerifyingWebClient(WebClient):
    def api_call(self, api_method: str, **kwargs: Any) -> Any:
        payload = kwargs.get("json")
        if api_method != VERIFIED_METHOD or payload is None:
            return super().api_call(api_method, **kwargs)
        post_id = uuid.uuid4().hex
        kwargs["json"] = payload = _with_post_id(payload, post_id)
        started = time.time()
        try:
            return super().api_call(api_method, **kwargs)
        except _RESET_ERRORS as error:
            if provably_unsent(error):
                raise
            channel = payload.get("channel")
            found = self._find_post(payload, post_id, started)
            if found is not None:
                log.warning("연결 오류 뒤 이미 올라간 글을 확인해 다시 보내지 않는다 : ts=%s", found["ts"])
                return {"ok": True, "channel": channel, "ts": found["ts"], "message": found}
            log.warning("연결 오류 뒤 올라간 글을 확인하지 못해 한 번 다시 보낸다 : channel=%s", channel)
            return super().api_call(api_method, **kwargs)

    def _find_post(self, payload: dict[str, Any], post_id: str, started: float) -> dict[str, Any] | None:
        channel = str(payload.get("channel") or "")
        query: dict[str, Any] = {
            "oldest": f"{started - CLOCK_MARGIN_SECONDS:.6f}",
            "limit": LOOKUP_LIMIT,
            "include_all_metadata": True,
        }
        try:
            thread_ts = payload.get("thread_ts")
            if thread_ts:
                reply = self.conversations_replies(channel=channel, ts=thread_ts, **query)
            else:
                reply = self.conversations_history(channel=channel, **query)
            for message in reply["messages"]:
                metadata = message.get("metadata") or {}
                if (metadata.get("event_payload") or {}).get(POST_ID_KEY) == post_id:
                    return dict(message)
        except SLACK_REPLY_ERRORS as error:
            log.warning("글 게시 확인 조회가 실패해 중복을 감수하고 다시 보낸다 : %s", error)
        return None
