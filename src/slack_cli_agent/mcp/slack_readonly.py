"""Read-only Slack MCP server.

Org-specific values come only from the profile's mcp_servers env, SLACK_BOT_TOKEN/SLACK_USER_TOKEN, or the credentials
file. Pure reconstruction logic is kept apart from network I/O so tests can run it on fake payloads without a network.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from ..slack.attachments import attachment_body_texts, file_metadata, unfurled_messages
from ..slack.channel_context import cut, is_thread_reply
from ..slack.credentials import CredentialResolver
from ..slack.transcript import blocks_to_text

API = "https://slack.com/api/"
TIMEOUT = 20

# An MCP server runs as a separate process and cannot receive a Profile object; the path arrives only through env.
CREDENTIALS_FILE_ENV = "SLACK_CLI_AGENT_MCP_CREDENTIALS_FILE"
_DEFAULT_CREDENTIALS_PATH = Path.home() / ".slack-cli-agent" / "credentials.json"
# Wire it as {"SLACK_CLI_AGENT_MCP_OWNER_TURN": "is_owner"} in the profile's mcp_servers.<id>.turn_env so only owner
# turns carry "1". Absent means a non-owner turn.
OWNER_TURN_ENV = "SLACK_CLI_AGENT_MCP_OWNER_TURN"

# Errors meaning the bot cannot see the channel; only these try the user-token fallback. Other errors (rate limit,
# expired auth) give the same result with the user token or a pointless retry.
_NOT_VISIBLE_ERRORS = frozenset({"not_in_channel", "channel_not_found", "missing_scope"})


def reconstruct_message(msg: Mapping[str, Any]) -> dict[str, Any]:
    """Expand one message beyond text: attachments, blocks, files and thread_ts.

    blocks_text is filled only when text is empty (alert bots leave text blank); adding block text to ordinary
    messages is noise.
    """
    out: dict[str, Any] = {"ts": msg.get("ts"), "text": msg.get("text") or ""}
    if msg.get("subtype"):
        out["subtype"] = msg["subtype"]
    # A thread reply also sent to the channel (thread_broadcast) shows up in channel history like a top-level post;
    # include thread_ts only when it differs from ts.
    if msg.get("thread_ts") and msg.get("thread_ts") != msg.get("ts"):
        out["thread_ts"] = msg["thread_ts"]
    files = file_metadata(msg.get("files"))
    if files:
        out["files"] = list(files)
    unfurls = unfurled_messages(msg.get("attachments"))
    if unfurls:
        out["unfurled_messages"] = unfurls
    alerts = attachment_body_texts(msg.get("attachments"))
    if alerts:
        out["attachments_text"] = list(alerts)
    if not out["text"]:
        blocks_body = blocks_to_text(msg.get("blocks"))
        if blocks_body:
            out["blocks_text"] = blocks_body
    return out


#: (method, params, token) -> Slack API response. Tests pass a function returning a fake dict.
Caller = Callable[[str, Mapping[str, str], str], Mapping[str, Any]]


@dataclass(frozen=True)
class LookupResult:
    ok: bool
    message: Mapping[str, Any] | None = None
    used_user_token: bool = False
    reason: str = ""


def _find(resp: Mapping[str, Any], ts: str) -> Mapping[str, Any] | None:
    for m in resp.get("messages") or ():
        if m.get("ts") == ts:
            return cast("Mapping[str, Any]", m)
    return None


def owner_turn_from(env: Mapping[str, str]) -> bool:
    return env.get(OWNER_TURN_ENV, "") == "1"


def _user_token_refusal(
    call: Caller, channel: str, user_token: str, owner_turn: bool
) -> str:
    """Empty string if the user token may read this channel, else the reason.

    Public channels open on any turn; private ones only on owner turns; DMs never. An unknown channel kind stays
    closed.
    """
    resp = call("conversations.info", {"channel": channel}, user_token)
    if not resp.get("ok"):
        return f"채널 종류를 확인하지 못해 사용자 토큰으로 읽지 않았다 : {resp.get('error') or '알 수 없는 오류'}"
    info = resp.get("channel") or {}
    if info.get("is_im") or info.get("is_mpim"):
        return "개인 대화는 조회하지 않는다."
    if info.get("is_private") and not owner_turn:
        return "봇이 초대되지 않은 비공개 채널은 소유자 턴에서만 사용자 세션으로 읽는다."
    return ""


def lookup_message(
    call: Caller,
    channel: str,
    ts: str,
    thread_ts: str | None = None,
    bot_token: str = "",
    user_token: str = "",
    owner_turn: bool = False,
) -> LookupResult:
    """Find one message by channel+ts (optional thread_ts).

    Try the bot token first; only when blocked because the bot is not in the channel, retry with the configured user
    token, subject to the channel-kind rules in _user_token_refusal. Without a user token, record the reason and back
    off.
    """
    params = {
        "channel": channel,
        # For a reply, anchor conversations.replies on the thread parent ts; a top-level message anchors on its own
        # ts, since Slack treats a message without replies as its own thread.
        "ts": thread_ts or ts,
        "latest": ts,
        "oldest": ts,
        "inclusive": "true",
        "limit": "1",
    }

    def _try(token: str) -> tuple[Mapping[str, Any] | None, str]:
        resp = call("conversations.replies", params, token)
        if not resp.get("ok"):
            return None, str(resp.get("error") or "알 수 없는 오류")
        msg = _find(resp, ts)
        if msg is None:
            return None, "그 ts 의 메시지를 찾지 못했다. 답글이면 thread_ts 를 함께 준다."
        return msg, ""

    if bot_token:
        msg, bot_err = _try(bot_token)
        if msg is not None:
            return LookupResult(ok=True, message=msg)
        if bot_err not in _NOT_VISIBLE_ERRORS:
            return LookupResult(ok=False, reason=bot_err)
    else:
        bot_err = "봇 토큰이 설정되지 않았다."

    if not user_token:
        return LookupResult(ok=False, reason=f"{bot_err} 사용자 토큰 폴백이 설정되지 않았다.")

    refusal = _user_token_refusal(call, channel, user_token, owner_turn)
    if refusal:
        return LookupResult(ok=False, reason=f"봇 토큰 조회 실패({bot_err}). {refusal}")

    msg, user_err = _try(user_token)
    if msg is not None:
        return LookupResult(ok=True, message=msg, used_user_token=True)
    return LookupResult(
        ok=False,
        used_user_token=True,
        reason=f"봇 토큰 조회 실패({bot_err}) 후 사용자 토큰으로도 실패했다 : {user_err}",
    )


TOOLS: list[dict[str, Any]] = [
    {
        "name": "slack_message_lookup",
        "description": (
            "채널의 메시지 한 건을 channel+ts 로 조회한다. 최상위 text 뿐 아니라 "
            "attachments 본문, blocks 본문, 첨부 파일 메타데이터, 링크 미리보기 본문, "
            "thread_broadcast 의 부모 스레드 ts 까지 함께 돌려준다. 봇이 초대되지 "
            "않은 공개 채널은 사용자 토큰이 설정돼 있으면 그걸로 재조회한다. "
            "비공개 채널은 소유자 턴에서만 재조회하고 개인 대화는 조회하지 않는다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "description": "채널 ID"},
                "ts": {"type": "string", "description": "조회할 메시지의 ts"},
                "thread_ts": {"type": "string", "description": "답글이면 스레드 부모 ts"},
            },
            "required": ["channel", "ts"],
        },
    },
    {
        "name": "slack_channel_history",
        "description": (
            "같은 채널의 앞선 맥락이 필요할 때 쓴다. 채널의 최상위 글을 최신부터 limit 건(기본 20, 최대 40) "
            "읽어 시간 순으로 돌려준다. 줄마다 ts, 화자, 본문(600자까지), 답글 수가 있고 스레드 답글 "
            "본문은 없다. 더 앞선 글은 결과의 next_before_ts 를 before_ts 로 넣어 읽는다. 봇이 초대되지 "
            "않은 공개 채널은 사용자 토큰으로 재조회하고 비공개 채널은 소유자 턴에서만, 개인 대화는 읽지 않는다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "description": "채널 ID"},
                "before_ts": {"type": "string", "description": "이 ts 보다 앞선 글만 읽는다"},
                "limit": {"type": "integer", "description": "읽을 글 수, 기본 20, 최대 40"},
            },
            "required": ["channel"],
        },
    },
]


def handle_lookup(
    arguments: Mapping[str, Any],
    *,
    call: Caller,
    bot_token: str,
    user_token: str,
    owner_turn: bool = False,
) -> dict[str, Any]:
    channel = str(arguments["channel"])
    ts = str(arguments["ts"])
    thread_ts = arguments.get("thread_ts")
    result = lookup_message(
        call, channel, ts,
        thread_ts=str(thread_ts) if thread_ts else None,
        bot_token=bot_token, user_token=user_token, owner_turn=owner_turn,
    )
    if not result.ok or result.message is None:
        return {"error": result.reason}
    out = reconstruct_message(result.message)
    out["channel"] = channel
    return out


HISTORY_DEFAULT_LIMIT = 20
HISTORY_MAX_LIMIT = 40
HISTORY_MSG_CHARS = 600
HISTORY_GUIDE = "글 한 건의 전체 본문은 slack_message_lookup, 스레드 답글은 slack-read 스킬의 thread 명령으로 읽는다"


def _history_speaker(msg: Mapping[str, Any]) -> str:
    profile = msg.get("bot_profile") or {}
    return str(profile.get("name") or msg.get("username") or msg.get("user") or "알 수 없음")


def handle_channel_history(
    arguments: Mapping[str, Any],
    *,
    call: Caller,
    bot_token: str,
    user_token: str,
    owner_turn: bool = False,
) -> dict[str, Any]:
    channel = str(arguments["channel"])
    try:
        limit = int(arguments.get("limit") or HISTORY_DEFAULT_LIMIT)
    except (TypeError, ValueError):
        limit = HISTORY_DEFAULT_LIMIT
    limit = max(1, min(limit, HISTORY_MAX_LIMIT))
    params: dict[str, str] = {"channel": channel, "limit": str(limit)}
    before_ts = arguments.get("before_ts")
    if before_ts:
        params["latest"] = str(before_ts)

    resp: Mapping[str, Any] = {"ok": False, "error": "봇 토큰이 설정되지 않았다."}
    if bot_token:
        resp = call("conversations.history", params, bot_token)
    if not resp.get("ok"):
        bot_err = str(resp.get("error") or "알 수 없는 오류")
        if bot_token and bot_err not in _NOT_VISIBLE_ERRORS:
            return {"error": bot_err}
        if not user_token:
            return {"error": f"{bot_err} 사용자 토큰 폴백이 설정되지 않았다."}
        refusal = _user_token_refusal(call, channel, user_token, owner_turn)
        if refusal:
            return {"error": f"봇 토큰 조회 실패({bot_err}). {refusal}"}
        resp = call("conversations.history", params, user_token)
        if not resp.get("ok"):
            return {"error": f"봇 토큰 조회 실패({bot_err}) 후 사용자 토큰으로도 실패했다 : {resp.get('error')}"}

    roots = [m for m in resp.get("messages") or () if not is_thread_reply(m)]
    roots.sort(key=lambda m: float(m.get("ts") or 0))
    lines = []
    for m in roots:
        text = str(m.get("text") or "") or blocks_to_text(m.get("blocks"))
        body = cut(text, HISTORY_MSG_CHARS)
        lines.append(f"ts={m.get('ts')} {_history_speaker(m)} 답글 {int(m.get('reply_count') or 0)} | {body}")
    out: dict[str, Any] = {"channel": channel, "count": len(lines), "lines": lines}
    if roots:
        out["next_before_ts"] = roots[0].get("ts")
    out["guide"] = HISTORY_GUIDE
    return out


HANDLERS: dict[str, Callable[..., dict[str, Any]]] = {
    "slack_message_lookup": handle_lookup,
    "slack_channel_history": handle_channel_history,
}


def _credentials() -> CredentialResolver:
    configured = os.environ.get(CREDENTIALS_FILE_ENV, "")
    return CredentialResolver(
        default_path=_DEFAULT_CREDENTIALS_PATH,
        configured_path=Path(configured).expanduser() if configured else None,
        env=os.environ,
    )


def _default_caller(
    timeout: int = TIMEOUT, *, user_token: str = "", user_cookie: str = ""
) -> Caller:
    """Attach the d cookie to user-token calls only: a browser session token (xoxc) gives invalid_auth without it. A bot
    token has no use for it.
    """

    def _call(method: str, params: Mapping[str, str], token: str) -> Mapping[str, Any]:
        headers = {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
        }
        if user_cookie and user_token and token == user_token:
            headers["Cookie"] = "d=" + user_cookie
        req = urllib.request.Request(
            API + method, data=urllib.parse.urlencode(params).encode(), headers=headers
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return cast("Mapping[str, Any]", json.load(r))

    return _call


def _reply(msg_id: Any, result: Any = None, error: Any = None) -> None:
    out: dict[str, Any] = {"jsonrpc": "2.0", "id": msg_id}
    if error:
        out["error"] = error
    else:
        out["result"] = result
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> None:
    credentials = _credentials()
    bot_token = credentials.bot_token()
    user_token = credentials.user_token()
    owner_turn = owner_turn_from(os.environ)
    call = _default_caller(user_token=user_token, user_cookie=credentials.user_cookie())

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        method, msg_id = msg.get("method"), msg.get("id")

        if method == "initialize":
            _reply(msg_id, {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "slack-readonly", "version": "1.0.0"},
            })
        elif method == "tools/list":
            _reply(msg_id, {"tools": TOOLS})
        elif method == "tools/call":
            p = msg.get("params") or {}
            tool_name = p.get("name")
            handler = HANDLERS.get(tool_name) if isinstance(tool_name, str) else None
            if not handler:
                _reply(msg_id, error={"code": -32601, "message": "알 수 없는 도구"})
                continue
            try:
                result = handler(
                    p.get("arguments") or {}, call=call, bot_token=bot_token,
                    user_token=user_token, owner_turn=owner_turn,
                )
                text = json.dumps(result, ensure_ascii=False, indent=2)
            except Exception as e:  # noqa: BLE001 - a swallowed cause repeats the same failure
                text = f"슬랙 조회에 실패했다. {type(e).__name__}: {e}"
            _reply(msg_id, {"content": [{"type": "text", "text": text}]})
        elif msg_id is not None:
            _reply(msg_id, error={"code": -32601, "message": "지원하지 않는 메서드"})


if __name__ == "__main__":
    main()
