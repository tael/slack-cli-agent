#!/usr/bin/env python3
"""Post a mention in the test channel and read how the bot replied.

    tools/test-channel-probe.py <bot name> <body>

The bot_id filtering happens in MessageKind.is_human (from_message), but mentions go through from_app_mention, which
does not filter,
so another bot's token can wake the target bot without a human credential.

The channel is the profile's troubleshoot_channel and deliberately not an argument, so a typo cannot post to a
production channel.
"""

from __future__ import annotations

import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from slack_cli_agent.guard.watch import WATCH_MARK_EMOJI  # noqa: E402
from slack_cli_agent.slack.app_registry import read_bot_token  # noqa: E402
from slack_cli_agent.slack.reactions import SILENT_MARK_EMOJI, SILENT_REASON_EMOJI  # noqa: E402

API = "https://slack.com/api/"

DONE = "완료"
SILENT = "답할 것 없음"
FAILED = "실패"
WATCHING = "감시로 넘어감"
RUNNING = "처리 중"
WAITING = "차례 기다리는 중"
NO_REACTION = "반응 없음"

#: #: Mark to state. The earlier entry wins; normally only one final mark remains,
#: #: so seeing both is an anomaly and the worse one is used.
OUTCOMES: tuple[tuple[str, str], ...] = (
    ("x", FAILED),
    ("white_check_mark", DONE),
    (SILENT_MARK_EMOJI, SILENT),
    *((name, SILENT) for name in SILENT_REASON_EMOJI.values()),
    (WATCH_MARK_EMOJI, WATCHING),
    ("hourglass", WAITING),
    ("eyes", RUNNING),
)

#: #: Different causes get different exit codes. Exiting 1 for all would leave automation
#: #: unable to tell a bot failure, a mention that never arrived and a timeout apart.
EXIT_CODES = {DONE: 0, SILENT: 0, FAILED: 1, NO_REACTION: 3}
UNFINISHED_EXIT = 4

#: #: Not reaching Slack is not a bot failure.
TRANSPORT_EXIT = 5

#: #: Only those that change on retry: server errors, rate limit, and the connection
#: #: itself failing. A 4xx is the same on retry and only delays the cause.
RETRY_STATUS = (429, 500, 502, 503, 504)
RETRY_ATTEMPTS = 3
RETRY_DELAY_SEC = 3

#: #: Slack states that on internal_error some operations may already have succeeded.
#: #: Posting again sends the same mention twice and the bot handles both. Send once and,
#: #: if it did not arrive, end as is; measuring again is for a person to do.
WRITE_METHODS = ("chat.postMessage", "chat.update", "chat.delete", "reactions.add")

#: #: Waiting longer can change these states. The rest stay the same however long we wait.
PENDING = (NO_REACTION, RUNNING, WAITING)

NAME_PATTERN = re.compile(r"\A[a-z0-9_-]+\Z")
POLL_SEC = 5
DEFAULT_WAIT_SEC = 600


class TransportFailed(Exception):
    """Could not reach Slack. A different place to fix than the bot failing to answer."""


def is_transient(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in RETRY_STATUS
    return isinstance(exc, urllib.error.URLError)


def wait_sec(exc: Exception, default: float) -> float:
    """On a 429 Slack says how long to wait. Ignoring that value keeps getting 429s."""
    headers = getattr(exc, "headers", None)
    raw = headers.get("Retry-After") if headers else None
    try:
        return float(raw) if raw else default
    except (TypeError, ValueError):
        return default


def call_with_retry(
    call: Any,
    attempts: int = RETRY_ATTEMPTS,
    delay: float = RETRY_DELAY_SEC,
    sleep: Any = time.sleep,
) -> Any:
    """Retries on a transient error; past the limit, raises with the last error."""
    last: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return call()
        except Exception as exc:
            if not is_transient(exc):
                raise
            last = exc
            print(f"슬랙 호출 실패 {attempt}/{attempts} : {exc}", file=sys.stderr)
            if attempt < attempts:
                sleep(wait_sec(exc, delay))
    raise TransportFailed(f"슬랙에 {attempts}번 못 닿았다 : {last}")


def check_name(name: str) -> str:
    """The bot name is attached to the profile path as is. Without validation a JSON outside
    the profile could be read and sent to any channel, and the safeguard of not taking the
    channel as an argument would mean nothing.
    """
    if not NAME_PATTERN.match(name):
        raise SystemExit(f"봇 이름이 아니다 : {name!r}")
    return name


def target_channel(profile: Mapping[str, Any]) -> str:
    channel = str(profile.get("troubleshoot_channel") or "")
    if not channel:
        raise SystemExit("프로필에 troubleshoot_channel 이 없다. 어디로 보낼지 정할 수 없다")
    return channel


def mention_text(bot_user_id: str, text: str) -> str:
    return f"<@{bot_user_id}> {text}"


def outcome_of(reactions: list[str]) -> str:
    for name, state in OUTCOMES:
        if name in reactions:
            return state
    return NO_REACTION


def exit_code(outcome: str) -> int:
    return EXIT_CODES.get(outcome, UNFINISHED_EXIT)


def _post(method: str, payload: dict[str, Any], token: str) -> dict[str, Any]:
    body = urllib.parse.urlencode({k: str(v) for k, v in payload.items()}).encode()
    req = urllib.request.Request(API + method, data=body)
    req.add_header("Content-type", "application/x-www-form-urlencoded; charset=utf-8")
    req.add_header("Authorization", f"Bearer {token}")

    def once() -> dict[str, Any]:
        with urllib.request.urlopen(req, timeout=30) as res:
            loaded: dict[str, Any] = json.loads(res.read().decode())
        return loaded

    # # Writes happen once. Retrying could send the same mention twice.
    attempts = 1 if method in WRITE_METHODS else RETRY_ATTEMPTS
    result: dict[str, Any] = call_with_retry(once, attempts=attempts)
    if not result.get("ok"):
        raise SystemExit(f"{method} 실패 : {result.get('error')}")
    return result


def _get(url: str, token: str, cookie: str = "") -> dict[str, Any]:
    req = urllib.request.Request(url)
    req.add_header("Authorization", f"Bearer {token}")
    if cookie:
        req.add_header("Cookie", f"d={cookie}")

    def once() -> dict[str, Any]:
        with urllib.request.urlopen(req, timeout=30) as res:
            loaded: dict[str, Any] = json.loads(res.read().decode())
        return loaded

    data: dict[str, Any] = call_with_retry(once)
    return data


def thread_state(channel: str, ts: str, token: str, cookie: str = "") -> tuple[str, list[str]]:
    """The mark on the mention and the bot's reply. Stops if the lookup fails: reading a
    permission or rate limit error as no mark would leave the cause unrecorded and wait
    until the timeout.
    """
    query = urllib.parse.urlencode({"channel": channel, "ts": ts, "limit": 50})
    data = _get(f"{API}conversations.replies?{query}", token, cookie)
    if not data.get("ok"):
        raise SystemExit(f"conversations.replies 실패 : {data.get('error')}")
    messages = data.get("messages") or [{}]
    reactions = [str(r.get("name")) for r in messages[0].get("reactions") or []]
    replies = [
        (str(m.get("ts") or ""), str(m.get("text") or ""))
        for m in messages[1:] if m.get("bot_id")
    ]
    return outcome_of(reactions), replies


#: #: Results that may be cleaned up and finished. Others are kept for a person to see the cause.
CLEARABLE = (DONE, SILENT)


def clear_probe(
    channel: str, ts: str, reply_ts: list[str], outcome: str, poster: str, target: str,
) -> None:
    """Delete the probe's mention and replies.

    A bot token can only delete its own posts, so replies and the mention use different tokens.
    Replies go first: deleting the mention first breaks the thread and leaves the replies in the channel.
    """
    if outcome not in CLEARABLE:
        return
    for reply in reply_ts:
        _clear_one(channel, reply, target)
    _clear_one(channel, ts, poster)


def _clear_one(channel: str, ts: str, token: str) -> None:
    """Cleanup is incidental. A failure to delete must not flip the check verdict."""
    try:
        _post("chat.delete", {"channel": channel, "ts": ts}, token)
    # # _post raises Slack errors as SystemExit. Catching only Exception would let it
    # # propagate and override the check's exit code.
    except (SystemExit, Exception) as exc:  # noqa: BLE001 - the check is already finished
        print(f"점검 흔적을 못 지웠다 : {channel} {ts} : {exc}", file=sys.stderr)


def _profile(name: str) -> dict[str, Any]:
    path = REPO / "profiles" / f"{name}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _state_dir_of(name: str) -> Path:
    """Bot state dir: the profile's state_dir wins; ~/.<name> is only the fallback, since bots may set a custom
    state_dir.
    """
    raw = str(_profile(name).get("state_dir") or "")
    return Path(raw).expanduser() if raw else Path.home() / f".{name}"


def _token_of(name: str) -> str:
    token = read_bot_token(_state_dir_of(name))
    if not token:
        raise SystemExit(f"{name} 의 봇 토큰을 찾지 못했다 ({_state_dir_of(name)})")
    return token


def _poster_dirs(target: str) -> list[Path]:
    """Candidate state directories to post the mention from. First the target profile's
    probe_poster_state_dirs, then other profiles' state_dir in the same repo. Names are
    not hard-coded.
    """
    dirs: list[Path] = []
    for raw in _profile(target).get("probe_poster_state_dirs") or ():
        dirs.append(Path(str(raw)).expanduser())
    for path in sorted((REPO / "profiles").glob("*.json")):
        other = path.stem
        if other == target or other.startswith("example") or not NAME_PATTERN.match(other):
            continue
        dirs.append(_state_dir_of(other))
    seen: set[Path] = set()
    out: list[Path] = []
    target_dir = _state_dir_of(target)
    for d in dirs:
        if d in seen or d == target_dir:
            continue
        seen.add(d)
        out.append(d)
    return out


def _poster_token(target: str) -> str:
    """Token of a bot other than the target. Mentioning itself would be talking to itself."""
    for state_dir in _poster_dirs(target):
        token = read_bot_token(state_dir)
        if token:
            return token
    raise SystemExit(f"{target} 말고 멘션을 넣어 줄 봇이 없다")


def main(argv: list[str]) -> None:
    if len(argv) < 3:
        print(__doc__)
        raise SystemExit(2)
    name, text = check_name(argv[1]), argv[2]
    profile = _profile(name)
    channel = target_channel(profile)

    bot_user_id = str(_post("auth.test", {}, _token_of(name))["user_id"])
    poster = _poster_token(name)
    ts = str(_post("chat.postMessage", {"channel": channel, "text": mention_text(bot_user_id, text)}, poster)["ts"])
    print(f"게시 : {channel} {ts}")

    deadline = time.monotonic() + DEFAULT_WAIT_SEC
    outcome, replies = thread_state(channel, ts, poster)
    while outcome in PENDING and time.monotonic() < deadline:
        time.sleep(POLL_SEC)
        outcome, replies = thread_state(channel, ts, poster)

    print(f"결과 : {outcome}")
    for _reply_ts, text in replies:
        print(f"--- {text}")
    clear_probe(channel, ts, [t for t, _ in replies], outcome, poster, _token_of(name))
    raise SystemExit(exit_code(outcome))


def run(argv: list[str]) -> None:
    """Where not reaching Slack is told apart from a bot failure. Calling main directly would
    let TransportFailed propagate as exit code 1.
    """
    try:
        main(argv)
    except TransportFailed as exc:
        print(f"점검 도구가 슬랙에 못 닿았다 : {exc}", file=sys.stderr)
        raise SystemExit(TRANSPORT_EXIT) from exc


if __name__ == "__main__":
    run(sys.argv)
