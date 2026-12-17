"""Runs one request through the real ingress, worker and pipeline against SimWorkspace.

The bot's operating state directory is never written: the run uses its own
state directory, refreshed from the operating one on every run so prompt,
persona and channel edits show up without a restart.
"""

from __future__ import annotations

import dataclasses
import logging
import shutil
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar, TextIO

from ..config.channel import ChannelRegistry
from ..config.profile import Profile
from ..core.timezones import KST
from ..slack.transcript import RECENT_POOL_THREAD_PREFIX
from .workspace import SIM_TEAM_ID, SimEvent, SimWorkspace, visible_text

log = logging.getLogger(__name__)

SIM_BOT_USER_ID = "U0SIMBOT0"
SIM_BOT_ID = "B0SIMBOT0"
OWNER_DISPLAY_NAME = "소유자"

COPIED_FILES = ("channels.json",)
COPIED_DIRS = ("prompts", "persona", "skills", "memory", "private", "data")
LINKED_ENTRIES = ("bin",)
WORKSPACE_FILE = "workspace.json"


def default_sim_dir(profile: Profile) -> Path:
    return profile.state_dir.parent / f"{profile.state_dir.name}-sim"


def refresh_sim_state(source: Path, target: Path) -> None:
    """Copies what the bot reads from its operating state into the sim state.

    Copies rather than links, so a memory or learned-note write made during a
    sim turn stays in the sim directory.
    """
    if source.resolve() == target.resolve():
        raise ValueError(f"시뮬레이션 디렉터리가 운영 상태 디렉터리와 같다 : {target}")
    target.mkdir(parents=True, exist_ok=True)
    for name in COPIED_FILES:
        if (source / name).is_file():
            shutil.copy2(source / name, target / name)
    for name in COPIED_DIRS:
        if (target / name).is_symlink() or (target / name).is_file():
            (target / name).unlink()
        elif (target / name).exists():
            shutil.rmtree(target / name)
        if (source / name).is_dir():
            shutil.copytree(source / name, target / name, symlinks=True)
    engine_source, engine_target = source / "engine", target / "engine"
    if engine_source.is_dir():
        engine_target.mkdir(exist_ok=True)
        for entry in engine_source.iterdir():
            if entry.is_file() and entry.suffix in (".json", ".env"):
                shutil.copy2(entry, engine_target / entry.name)
    for name in LINKED_ENTRIES:
        link = target / name
        if (source / name).exists() and not link.exists() and not link.is_symlink():
            link.symlink_to(source / name)


def sim_profile(profile: Profile, sim_dir: Path) -> Profile:
    """Same profile with every per-bot state path moved under sim_dir.

    work_root stays: it is the bot's working area, not its state, and a
    channel's files are what a turn is about.
    """
    def moved(path: Path) -> Path:
        try:
            return sim_dir / path.relative_to(profile.state_dir)
        except ValueError:
            return path

    return dataclasses.replace(
        profile,
        state_dir=sim_dir,
        data_dir=moved(profile.data_dir),
        attach_dir=moved(profile.attach_dir),
    )


@dataclass(frozen=True)
class SimRequest:
    text: str
    channel: str = ""
    thread_ts: str = ""
    continue_last: bool = False
    user: str = ""
    mention: bool = True


@dataclass(frozen=True)
class SimResult:
    channel: str
    thread_ts: str
    replies: tuple[dict[str, Any], ...]
    unknown_calls: tuple[str, ...]
    timed_out: bool


class EventPrinter:
    _LABELS: ClassVar[dict[str, str]] = {
        "post": "게시", "update": "수정", "delete": "삭제", "ephemeral": "본인에게만",
        "stream": "진행", "react": "리액션+", "unreact": "리액션-", "upload": "파일",
    }

    def __init__(self, out: TextIO, *, quiet: bool = False) -> None:
        self._out = out
        self._quiet = quiet
        self._lock = threading.Lock()

    def __call__(self, event: SimEvent) -> None:
        if self._quiet:
            return
        stamp = datetime.now(KST).strftime("%H:%M:%S")
        label = self._LABELS.get(event.kind, event.kind)
        body = event.text
        with self._lock:
            if event.kind in ("react", "unreact", "delete"):
                print(f"[{stamp}] {label} {event.text if event.kind != 'delete' else event.ts}", file=self._out)
            else:
                print(f"[{stamp}] {event.author} {label} ({event.ts})\n{_indent(body)}", file=self._out)
            self._out.flush()


def _indent(text: str) -> str:
    return "\n".join(f"    {line}" for line in (text or "").splitlines()) or "    (빈 본문)"


def resolve_channel(registry: ChannelRegistry, workspace: SimWorkspace, given: str) -> str:
    ids = registry.channel_ids()
    if not given:
        if not ids:
            raise ValueError("channels.json 에 등록된 채널이 없다. --channel 로 채널 ID 를 준다")
        return ids[0]
    if given in ids or (given.startswith(("C", "D", "G")) and given.isupper()):
        return given
    found = workspace.channel_by_name(given.lstrip("#"))
    if not found:
        names = ", ".join(f"{workspace.channel_name(c)}({c})" for c in ids)
        raise ValueError(f"채널을 찾지 못했다 : {given}. 등록 채널 : {names}")
    return found


# Pool workers stay alive between jobs, so waiting for them to finish never ends.
IDLE_POOL_THREAD_PREFIXES = (RECENT_POOL_THREAD_PREFIX,)


class SimRunner:
    def __init__(
        self,
        profile: Profile,
        *,
        sim_dir: Path | None = None,
        out: TextIO,
        quiet: bool = False,
        application_factory: Callable[[Profile, Any], Any] | None = None,
        wait_timeout_sec: float = 1800.0,
    ) -> None:
        self._source = profile
        self._sim_dir = sim_dir or default_sim_dir(profile)
        self._out = out
        self._quiet = quiet
        self._factory = application_factory or _default_application
        self._wait_timeout_sec = wait_timeout_sec

    @property
    def sim_dir(self) -> Path:
        return self._sim_dir

    def run(self, request: SimRequest) -> SimResult:
        refresh_sim_state(self._source.state_dir, self._sim_dir)
        profile = sim_profile(self._source, self._sim_dir)
        owner = self._source.owner_user_id or "U0SIMOWNER"
        workspace = SimWorkspace(
            self._sim_dir / WORKSPACE_FILE,
            bot_name=self._source.display_name, bot_user_id=SIM_BOT_USER_ID, bot_id=SIM_BOT_ID,
            users={owner: OWNER_DISPLAY_NAME},
            channels={},
            observer=EventPrinter(self._out, quiet=self._quiet),
        )
        app = self._factory(profile, workspace)
        baseline = set(threading.enumerate())
        try:
            registry = app.channels
            workspace.name_channels({c: config.name for c, config in registry.all().items()})
            channel = resolve_channel(registry, workspace, request.channel)
            thread_ts = request.thread_ts or (workspace.last_thread(channel) if request.continue_last else "")
            worker = app.worker(worker_id="sim")
            worker.reclaim()
            message = self._deliver(app, workspace, channel, request, thread_ts or "", owner)
            thread = thread_ts or message["ts"]
            timed_out = self._drain(worker, baseline)
            worker.shutdown()
        finally:
            app.close()
            workspace.save()
        replies = tuple(m for m in workspace.thread(channel, thread) if m.get("bot_id") == SIM_BOT_ID)
        return SimResult(
            channel=channel, thread_ts=thread, replies=replies,
            unknown_calls=tuple(workspace.unknown_calls), timed_out=timed_out,
        )

    def _deliver(self, app: Any, workspace: SimWorkspace, channel: str, request: SimRequest,
                 thread_ts: str, owner: str) -> dict[str, Any]:
        user = request.user or owner
        text = f"<@{SIM_BOT_USER_ID}> {request.text}" if request.mention else request.text
        message = workspace.post_user_message(channel, user, text, thread_ts)
        if not self._quiet:
            print(f"[{datetime.now(KST):%H:%M:%S}] {OWNER_DISPLAY_NAME if user == owner else user} 질문 "
                  f"({message['ts']}) #{workspace.channel_name(channel) or channel}\n{_indent(text)}",
                  file=self._out, flush=True)
        event = {
            **message,
            "type": "app_mention" if request.mention else "message",
            "event_ts": message["ts"],
            "channel_type": "im" if channel.startswith("D") else "channel",
            "team": SIM_TEAM_ID,
            "client_msg_id": str(uuid.uuid4()),
        }
        ingress = app.ingress()
        if request.mention:
            ingress.handle_app_mention(event)
        else:
            ingress.handle_message(event)
        return message

    def _drain(self, worker: Any, baseline: set[threading.Thread]) -> bool:
        """Runs queued jobs and waits for the threads they started, until both are done."""
        deadline = time.monotonic() + self._wait_timeout_sec
        while time.monotonic() < deadline:
            ran = worker.run_once()
            pending = [
                t for t in threading.enumerate()
                if t not in baseline and t.is_alive() and not t.name.startswith(IDLE_POOL_THREAD_PREFIXES)
            ]
            if not ran and not pending:
                return False
            for thread in pending:
                thread.join(timeout=max(0.0, min(1.0, deadline - time.monotonic())))
        return True


def _default_application(profile: Profile, workspace: SimWorkspace) -> Any:
    from ..core.application import Application

    return Application(profile, workspace, token_provider=lambda: "xoxb-sim", owner_client=None)


def write_result(result: SimResult, out: TextIO, sim_dir: Path) -> None:
    print("\n=== 봇 최종 답 ===", file=out)
    if not result.replies:
        print("(이 스레드에 봇 글이 없다)", file=out)
    for reply in result.replies:
        print(f"--- {reply['ts']} ---\n{visible_text(reply)}", file=out)
    print(f"\n스레드 {result.channel} {result.thread_ts}  (이어 묻기 : --continue 또는 --thread {result.thread_ts})",
          file=out)
    if result.unknown_calls:
        print(f"시뮬레이션에 없는 슬랙 메서드 호출 : {', '.join(result.unknown_calls)}", file=out)
    if result.timed_out:
        print("대기 시간이 끝나 마무리 전에 멈췄다", file=out)
    print(f"로그 {sim_dir / 'logs' / 'sim.log'}", file=out)
    out.flush()

