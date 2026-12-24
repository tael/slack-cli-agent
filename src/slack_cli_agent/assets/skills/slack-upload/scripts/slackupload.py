#!/usr/bin/env python3
"""Uploads a file to a Slack channel or thread with the bot token.

The token comes from bot_token in `$SCA_STATE_DIR/credentials.json` and is never printed.
When the bot sets `$SCA_UPLOAD_OUTBOX` this process has no access to the token: the file is
copied there and the bot posts it to the requesting thread together with the answer.

    slackupload.py /tmp/shot.png --channel C0123456789 --thread 1700000000.000100 --comment "caption"
    slackupload.py /tmp/shot.png --check     # stops after issuing the upload URL
"""
from __future__ import annotations

import argparse
import filecmp
import json
import os
import shutil
import sys
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://slack.com/api/"
STATE_DIR_ENV = "SCA_STATE_DIR"
OUTBOX_ENV = "SCA_UPLOAD_OUTBOX"
#: The bot skips names with this suffix (slack/upload_outbox.py).
PARTIAL_SUFFIX = ".sca-partial"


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


def queue_file(outbox: Path, path: Path) -> Path:
    """Copies `path` into the outbox; a file already queued with the same content stays one."""
    target = outbox / path.name
    number = 2
    while target.exists():
        if filecmp.cmp(path, target, shallow=False):
            return target
        target = outbox / f"{path.stem}-{number}{path.suffix}"
        number += 1
    partial = outbox / f"{target.name}{PARTIAL_SUFFIX}"
    shutil.copyfile(path, partial)
    partial.rename(target)
    return target


def hand_to_bot(outbox: Path, path: Path, args: argparse.Namespace) -> None:
    turn_channel = os.environ.get("TURN_ID", "").partition(":")[0]
    if args.channel and args.channel != turn_channel:
        sys.exit("이 봇에서는 요청이 온 스레드에만 올릴 수 있다")
    if args.check:
        print("ok 봇이 답변과 함께 올리는 방식이다")
        return
    try:
        queued = queue_file(outbox, path)
    except OSError as exc:
        sys.exit(f"업로드 대기 폴더에 넣지 못함: {type(exc).__name__}")
    print(f"ok 접수됨 name={queued.name}. 아직 게시 전이며, 답변을 게시할 때 봇이 요청 스레드에 함께 올린다")
    if args.comment or args.title:
        print("--comment 와 --title 은 게시되지 않는다. 설명은 답변 본문에 적는다")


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
    outbox = os.environ.get(OUTBOX_ENV, "").strip()
    if outbox:
        hand_to_bot(Path(outbox), path, args)
        return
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
