#!/usr/bin/env python3
"""Reads the Slack message a permalink points to, with its thread and unfurl bodies.

Usage: python3 -I slack_read_link.py '<https://<ws>.slack.com/archives/<channel>/p<ts>[?thread_ts=...]>'

Read-only. The bot token comes from the bot's credentials.json (two directories
above this file, i.e. <state_dir>/credentials.json) and is never printed. Prints
the channel name and topic, the linked message (a top-level message or a thread
reply), the attachment bodies Slack unfurled into it, the thread replies, and each
author's display name.
"""

from __future__ import annotations

import json
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

CRED = Path(__file__).resolve().parents[2] / "credentials.json"
LINK_RE = re.compile(r"/archives/([CDG][A-Z0-9]+)/p(\d{10})(\d{6})(?:\?[^\s>|]*thread_ts=(\d+\.\d+))?")


def api(token: str, method: str, **params: str) -> dict:
    req = urllib.request.Request(
        f"https://slack.com/api/{method}?{urllib.parse.urlencode(params)}",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.load(resp)


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    match = LINK_RE.search(sys.argv[1])
    if not match:
        print("슬랙 메시지 링크 형식이 아니다 (/archives/<채널>/p<ts>)")
        return 2
    channel, sec, micro, thread_ts = match.groups()
    ts = f"{sec}.{micro}"
    token = json.loads(CRED.read_text())["bot_token"]
    names: dict[str, str] = {}

    def who(user: str) -> str:
        if not user:
            return "(봇)"
        if user not in names:
            info = api(token, "users.info", user=user)
            prof = (info.get("user") or {}).get("profile") or {}
            names[user] = prof.get("display_name") or prof.get("real_name") or user
        return names[user]

    info = api(token, "conversations.info", channel=channel)
    if info.get("ok"):
        ch = info["channel"]
        topic = ch["topic"]["value"] or "-"
        purpose = ch["purpose"]["value"] or "-"
        print(f"채널 : #{ch.get('name')} ({channel}) 주제 : {topic} 목적 : {purpose}")
    else:
        print(f"채널 정보 조회 실패 : {info.get('error')}")

    root = thread_ts or ts
    hist = api(token, "conversations.history", channel=channel, latest=ts, oldest=ts, inclusive="true", limit="1")
    msgs = hist.get("messages") or []
    if not msgs or msgs[0].get("ts") != ts:
        rep = api(
            token, "conversations.replies",
            channel=channel, ts=root, latest=ts, oldest=ts, inclusive="true", limit="50",
        )
        msgs = [m for m in rep.get("messages") or [] if m.get("ts") == ts]
        if not rep.get("ok"):
            print(f"메시지 조회 실패 : {hist.get('error') or rep.get('error')}")
            return 1
    if not msgs:
        print("메시지를 찾지 못했다 (지워졌거나 봇이 그 채널에 없다)")
        return 1
    msg = msgs[0]
    root = msg.get("thread_ts") or root
    kind = "최상위 메시지" if root == ts else f"스레드 답글 (스레드 {root})"
    print(f"\n== 링크된 메시지 [{kind}] ts={ts} 작성자 : {who(msg.get('user', ''))}")
    print(msg.get("text") or "")
    for att in msg.get("attachments") or []:
        body = att.get("text") or att.get("fallback") or ""
        if body:
            author = att.get("author_name") or "-"
            print(f"\n-- 첨부(링크 미리보기) 본문 · 작성자 {author} · {att.get('from_url') or ''}")
            print(body)

    if msg.get("reply_count") or root != ts:
        rep = api(token, "conversations.replies", channel=channel, ts=root, limit="200")
        print(f"\n== 스레드 {root} ({len(rep.get('messages') or [])}개)")
        for m in rep.get("messages") or []:
            print(f"[{m.get('ts')}] {who(m.get('user', ''))} : {m.get('text') or ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
