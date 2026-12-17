#!/usr/bin/env python3
"""Runs one owner turn through the real pipeline without leaving posts in Slack.

    ~/.<bot>/venv/bin/python tools/owner-turn-probe.py <bot name> <body>
    ~/.<bot>/venv/bin/python tools/owner-turn-probe.py <bot name> <body> --thread /tmp/t.json

With a --thread file, the thread (question and bot answer) is saved to it, and giving
the same file next run continues as the next turn of the same thread. Used for
two-turn tests where an approval-waiting step is answered with an approval.

test-channel-probe.py mentions with another bot's token, so that turn is an ordinary
user turn. Instructions attached only to owner turns (OWNER_NOTE, SelfConfigSection)
and tools are not tested on that path. Some bots have no owner session token, so there
is no way to post as the owner either.

This tool calls RequestPipeline.handle with the same profile, state directory and
engine as the running bot. The channel is the profile's troubleshoot_channel and the
speaker is owner_user_id. Slack write calls (chat.*, reactions.*, files.* uploads)
are only recorded and printed, not sent. Read calls go to the real Slack.

Exit code: 0 when the turn succeeded, 1 when it failed (HandleOutcome.ok is false).

Caution
- The engine turn really runs. Files the turn edits and apply-request markers it
  leaves are real. A marker makes the supervisor restart the running bot
- This turn is left in audit.jsonl and the session record. The ts is not in Slack,
  so thread lookups fail and are recorded as failures
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import re
import sys
import time
from pathlib import Path
from typing import Any, NamedTuple

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from probe_profiles import NAME_PATTERN, profile_dirs  # noqa: E402

from slack_cli_agent.config.profile import Profile  # noqa: E402
from slack_cli_agent.core.application import Application  # noqa: E402
from slack_cli_agent.core.context import RequestContext  # noqa: E402
from slack_cli_agent.slack.app_registry import read_bot_token  # noqa: E402
from slack_cli_agent.slack.credentials import resolver_for  # noqa: E402

#: #: Methods starting with these prefixes leave state in Slack. They are not sent.
WRITE_PREFIXES = ("chat_", "reactions_", "files_upload", "files_complete", "files_delete", "pins_", "bookmarks_")
WRITE_API = re.compile(r"\A(chat|reactions|pins|bookmarks)\.|\Afiles\.(upload|completeUpload|delete)")


class FakeResponse(dict):
    """Returned in place of slack_sdk SlackResponse. Readable as ["ts"], .get and .data."""

    @property
    def data(self) -> dict[str, Any]:
        return dict(self)

    def validate(self) -> FakeResponse:
        return self


class WriteRecordingClient:
    """Reads go to the real client; writes are only recorded."""

    def __init__(self, real: Any) -> None:
        self._real = real
        self.writes: list[tuple[str, dict[str, Any]]] = []
        self.write_times: list[float] = []
        self._seq = 0
        # The probe thread does not exist on Slack. Thread reads for its root
        # return it, or the pre-post check reads the question as deleted and withholds.
        self.thread_ts = ""
        self.messages: list[dict[str, Any]] = []
        self.bot: dict[str, Any] = {}

    def _probe_thread(self, params: dict[str, Any]) -> FakeResponse | None:
        # The pre-post check reads replies by the question's own ts, which on a
        # later turn is a reply, not the root (pipeline origin_alive).
        asked = str(params.get("ts", ""))
        if not self.thread_ts or (asked != self.thread_ts and all(m.get("ts") != asked for m in self.messages)):
            return None
        return FakeResponse(ok=True, messages=list(self.messages), has_more=False)

    def _fake(self, method: str, params: dict[str, Any]) -> FakeResponse:
        self.writes.append((method, params))
        self.write_times.append(time.time())
        self._seq += 1
        ts = f"{time.time():.6f}"
        if method in ("chat_postMessage", "chat.postMessage") and params.get("thread_ts") == self.thread_ts:
            self.messages.append({"ts": ts, "text": params.get("text", ""), "thread_ts": self.thread_ts, **self.bot})
        if method in ("chat_update", "chat.update"):
            for message in self.messages:
                if message.get("ts") == params.get("ts"):
                    message["text"] = params.get("text", message.get("text", ""))
        return FakeResponse(ok=True, ts=ts, channel=params.get("channel", ""), message={"ts": ts})

    def api_call(self, api_method: str, *args: Any, **kwargs: Any) -> Any:
        params = dict(kwargs.get("json") or kwargs.get("params") or kwargs.get("data") or {})
        if WRITE_API.match(api_method):
            return self._fake(api_method, params)
        if api_method == "conversations.replies" and (probe := self._probe_thread(params)) is not None:
            return probe
        return self._real.api_call(api_method, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._real, name)
        if name == "conversations_replies":
            return lambda *_args, **kw: self._probe_thread(kw) or attr(*_args, **kw)
        if callable(attr) and name.startswith(WRITE_PREFIXES):
            return lambda *_args, **kw: self._fake(name, kw)
        return attr


def parse_set_options(items: list[str]) -> dict[str, Any]:
    """`key=value` pairs; the value is JSON-parsed, falling back to the raw string."""
    out: dict[str, Any] = {}
    for item in items:
        key, sep, raw = item.partition("=")
        if not sep or not key:
            raise SystemExit(f"--set 은 key=value 형식이어야 한다 : {item!r}")
        try:
            out[key] = json.loads(raw)
        except json.JSONDecodeError:
            out[key] = raw
    return out


def apply_setting_overrides(profile: Profile, overrides: dict[str, Any]) -> Profile:
    if not overrides:
        return profile
    return dataclasses.replace(profile, settings_override={**profile.settings_override, **overrides})


class TurnResult(NamedTuple):
    outcome: Any
    ts: str
    thread_ts: str
    elapsed: float
    writes: list[tuple[str, dict[str, Any]]]
    write_times: list[float]


def run_owner_turn(profile: Profile, text: str, thread: Path | None = None) -> TurnResult:
    """Runs one owner turn with Slack writes recorded instead of sent."""
    if not profile.owner_user_id or not profile.troubleshoot_channel:
        raise SystemExit("프로필에 owner_user_id 와 troubleshoot_channel 이 있어야 한다")
    resolver = resolver_for(profile)
    from slack_sdk import WebClient

    # run.sh exports the token from the state dir; a bare interpreter has no such env.
    token = read_bot_token(profile.state_dir) or resolver.bot_token()
    client = WriteRecordingClient(WebClient(token=token))
    app = Application.from_profile(profile, client=client, resolver=resolver)
    # Must parse as a float: the pipeline compares thread timestamps numerically.
    ts = f"{time.time():.6f}"
    saved: dict[str, Any] = {}
    if thread is not None and thread.exists():
        saved = json.loads(thread.read_text(encoding="utf-8"))
    client.thread_ts = str(saved.get("thread_ts") or ts)
    client.messages = list(saved.get("messages") or [])
    with contextlib.suppress(Exception):
        auth = client.auth_test()
        client.bot = {"user": auth.get("user_id", ""), "bot_id": auth.get("bot_id", "")}
    question = {"ts": ts, "user": profile.owner_user_id, "text": text}
    if client.thread_ts != ts:
        question["thread_ts"] = client.thread_ts
    client.messages.append(question)
    ctx = RequestContext(
        channel=profile.troubleshoot_channel,
        user=profile.owner_user_id,
        ts=ts,
        thread_ts=client.thread_ts,
        text=text,
    )
    started = time.time()
    try:
        outcome = app.pipeline().handle(ctx)
    finally:
        app.close()
    if thread is not None:
        thread.write_text(
            json.dumps({"thread_ts": client.thread_ts, "messages": client.messages}, ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
    return TurnResult(outcome, ts, client.thread_ts, time.time() - started, client.writes, client.write_times)


def exit_code_for(outcome: Any) -> int:
    """0 when the turn succeeded, 1 otherwise, so a caller can branch on the exit code."""
    return 0 if getattr(outcome, "ok", False) else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("bot")
    ap.add_argument("text")
    ap.add_argument("--set", dest="overrides", action="append", default=[], metavar="KEY=VALUE",
                    help="프로필 settings 키를 이번 실행에만 덮어쓴다. 값은 JSON, 아니면 문자열. 반복 가능")
    ap.add_argument("--thread", type=Path, default=None,
                    help="스레드 기록 파일. 있으면 그 스레드의 다음 턴으로 돌리고, 끝나면 갱신한다")
    a = ap.parse_args()
    if not NAME_PATTERN.match(a.bot):
        raise SystemExit(f"봇 이름이 아니다 : {a.bot!r}")

    profile = apply_setting_overrides(Profile.load(a.bot, profile_dirs()), parse_set_options(a.overrides))
    result = run_owner_turn(profile, a.text, a.thread)
    print(f"결과 : {result.outcome!r}  ({result.elapsed:.0f}초)")
    print(f"질문 ts : {result.ts}  스레드 : {result.thread_ts}")
    for (method, params), at in zip(result.writes, result.write_times, strict=True):
        body = params.get("text") or params.get("name") or ""
        if not body and params.get("blocks"):
            body = json.dumps(params["blocks"], ensure_ascii=False)[:400]
        print(f"--- {method} (+{at - float(result.ts):.1f}초)\n{body}")
    return exit_code_for(result.outcome)


if __name__ == "__main__":
    sys.exit(main())
