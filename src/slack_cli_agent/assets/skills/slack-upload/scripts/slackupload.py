#!/usr/bin/env python3
"""Uploads a file to a Slack channel or thread with the bot token.

The token comes from bot_token in `$SCA_STATE_DIR/credentials.json` and is never printed.

    slackupload.py /tmp/shot.png --channel C0123456789 --thread 1700000000.000100 --comment "caption"
    slackupload.py /tmp/shot.png --check     # stops after issuing the upload URL
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://slack.com/api/"
STATE_DIR_ENV = "SCA_STATE_DIR"


def credentials_file() -> Path:
    state_dir = os.environ.get(STATE_DIR_ENV, "").strip()
    if not state_dir:
        sys.exit(f"{STATE_DIR_ENV} 가 없어 credentials.json 위치를 알 수 없음")
    return Path(state_dir) / "credentials.json"


def token() -> str:
    path = credentials_file()
    try:
        tok = json.loads(path.read_text("utf-8")).get("bot_token", "")
    except (OSError, ValueError) as exc:
        sys.exit(f"{path} 를 읽지 못함: {type(exc).__name__}")
    if not tok:
        sys.exit(f"{path} 에 bot_token 이 없음")
    return tok


def call(method: str, tok: str, params: dict[str, str]) -> dict:
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(
        API + method, data=data,
        headers={"Authorization": f"Bearer {tok}",
                 "Content-Type": "application/x-www-form-urlencoded; charset=utf-8"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = json.load(resp)
    if not body.get("ok"):
        sys.exit(f"{method} 실패: {body.get('error')}")
    return body


def put_file(url: str, path: Path) -> None:
    body = path.read_bytes()
    boundary = "----slackupload"
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode()
    tail = f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        url, data=head + body + tail,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        resp.read()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--channel")
    ap.add_argument("--thread")
    ap.add_argument("--comment", default="")
    ap.add_argument("--title", default="")
    ap.add_argument("--check", action="store_true",
                    help="업로드 URL 발급까지만 하고 게시하지 않는다")
    args = ap.parse_args()

    path = Path(args.path)
    if not path.is_file():
        sys.exit(f"파일 없음: {path}")
    tok = token()

    got = call("files.getUploadURLExternal", tok,
               {"filename": path.name, "length": str(path.stat().st_size)})
    if args.check:
        print("ok 업로드 URL 발급됨 file_id=" + got["file_id"])
        return
    if not args.channel:
        sys.exit("--channel 이 필요하다 (--check 는 예외)")

    put_file(got["upload_url"], path)
    params = {
        "files": json.dumps([{"id": got["file_id"], "title": args.title or path.name}]),
        "channel_id": args.channel,
    }
    if args.thread:
        params["thread_ts"] = args.thread
    if args.comment:
        params["initial_comment"] = args.comment
    done = call("files.completeUploadExternal", tok, params)
    f = done["files"][0]
    print(f"ok 게시됨 file_id={f['id']} name={f['name']} channel={args.channel} thread={args.thread or '-'}")


if __name__ == "__main__":
    main()
