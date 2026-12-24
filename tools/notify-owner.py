#!/usr/bin/env python3
"""Send one line to the admin channel (troubleshoot_channel), else the owner DM, with that bot's token.

Used outside the bot process. Same rule as the worker and supervisor: the admin channel first, the owner
DM when it is unset or the post fails.

    tools/notify-owner.py [--dm] <bot-name> <text>
    tools/notify-owner.py --channel <channel-name> <bot-name> <text>

--dm skips the admin channel and sends to the owner DM.
--channel posts to that channel of the bot's channels.json only, with no DM fallback.

Unlike the bot's own owner-notification path there is no retry and no pending store. A send failure is
reported only by exit code; the caller logs it.
"""

from __future__ import annotations

import json
import sys
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from owner_report import channel_id

from slack_cli_agent.config.paths import default_profile_write_dir
from slack_cli_agent.slack.app_registry import read_bot_token

API = "https://slack.com/api/"


def call(method: str, data: dict[str, str], token: str) -> dict:
    req = urllib.request.Request(API + method, data=urllib.parse.urlencode(data).encode())
    req.add_header("Content-type", "application/x-www-form-urlencoded")
    req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=30) as res:
        return json.loads(res.read().decode())


def post_to_channel(channel_name: str, bot: str, text: str) -> None:
    try:
        channel = channel_id(channel_name, bot)
        token = read_bot_token(Path.home() / f".{bot}")
        if not token:
            raise SystemExit(f"{bot} 의 봇 토큰을 찾지 못했다")
        sent = call("chat.postMessage", {"channel": channel, "text": text, "unfurl_links": "false"}, token)
    except (OSError, ValueError) as exc:
        raise SystemExit(f"채널 {channel_name} 발송 실패: {exc}") from exc
    if not sent.get("ok"):
        raise SystemExit(f"채널 {channel_name} 발송 실패: {sent.get('error')}")
    print("보냈다")


def main(argv: list[str]) -> None:
    if argv[1:2] == ["--channel"]:
        if len(argv) < 5:
            print(__doc__)
            raise SystemExit(2)
        post_to_channel(argv[2], argv[3], argv[4])
        return
    dm_only = argv[1:2] == ["--dm"]
    if dm_only:
        argv = [argv[0], *argv[2:]]
    if len(argv) < 3:
        print(__doc__)
        raise SystemExit(2)
    name, text = argv[1], argv[2]
    profile = json.loads((default_profile_write_dir() / f"{name}.json").read_text(encoding="utf-8"))
    owner = profile.get("owner_user_id")
    admin = "" if dm_only else str(profile.get("troubleshoot_channel") or "")
    if not owner and not admin:
        raise SystemExit(f"{name} 프로필에 troubleshoot_channel 도 owner_user_id 도 없다")
    token = read_bot_token(Path.home() / f".{name}")
    if not token:
        raise SystemExit(f"{name} 의 봇 토큰을 찾지 못했다")
    if admin:
        try:
            posted = bool(call("chat.postMessage", {"channel": admin, "text": text}, token).get("ok"))
        except Exception as exc:  # noqa: BLE001 — any network failure falls back to the owner DM
            print(f"admin 채널 발송 예외 : {exc}", file=sys.stderr)
            posted = False
        if posted:
            print("보냈다")
            return
        print("admin 채널 발송 실패, 소유자 DM 으로 보낸다", file=sys.stderr)
    if not owner:
        raise SystemExit(f"{name} 프로필에 owner_user_id 가 없다")
    opened = call("conversations.open", {"users": owner}, token)
    if not opened.get("ok"):
        raise SystemExit(f"DM 방 열기 실패: {opened.get('error')}")
    channel = str((opened.get("channel") or {}).get("id", ""))
    sent = call("chat.postMessage", {"channel": channel, "text": text}, token)
    if not sent.get("ok"):
        raise SystemExit(f"발송 실패: {sent.get('error')}")
    print("보냈다")


if __name__ == "__main__":
    main(sys.argv)
