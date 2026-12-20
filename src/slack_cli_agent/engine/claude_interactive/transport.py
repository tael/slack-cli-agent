"""Runs one owner-DM turn as an interactive claude under a pty.

Plugs in as the engine Transport: same call shape as the subprocess runner and a
CompletedProcess-like result whose stdout is shaped like `claude -p --output-format json`.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from slack_cli_agent.core.audit_execution_path import (
    TAIL_COMPLETION_WAIT,
    TAIL_EXIT_WAIT,
    TAIL_KEY,
    TAIL_TERMINATE,
)
from slack_cli_agent.core.secrets import redact
from slack_cli_agent.engine.claude_interactive.argv import (
    InteractiveArgvError,
    finish_hook_timeout_s,
    session_id_of,
    to_interactive_argv,
)
from slack_cli_agent.engine.claude_interactive.completion import (
    NS_PER_S,
    REASON_PROCESS_EXIT,
    REASON_TIMEOUT,
    Completion,
    HookEvent,
    StopWaits,
    decide_completion,
    grace_remaining_s,
    last_stop_ns,
    load_events,
    turn_teammate_count,
)
from slack_cli_agent.engine.claude_interactive.env import interactive_env
from slack_cli_agent.engine.claude_interactive.exit_handoff import (
    COST_BACKFILL,
    PENDING_EXITS,
    CostBackfill,
    ExitRunner,
    ExitScheduler,
    PendingExits,
    TurnOwnership,
    run_in_daemon_thread,
)
from slack_cli_agent.engine.claude_interactive.pty_driver import (
    LIVE_BACKENDS,
    TERMINATE_GRACE,
    Clock,
    PosixPtyBackend,
    PtyBackend,
    StartupStatus,
    SystemClock,
    drive_startup,
)
from slack_cli_agent.engine.claude_interactive.result_json import incomplete_result, render_result
from slack_cli_agent.engine.claude_interactive.transcript_delta import (
    audit_table,
    compute_delta,
    has_cost_state,
    transcript_size,
)
from slack_cli_agent.engine.claude_interactive.tui_dialogs import KEY_ESC, ScreenBuffer
from slack_cli_agent.engine.stream import StreamedProcess, run_streaming
from slack_cli_agent.engine.turn_cancel import register_kill
from slack_cli_agent.storage.stop_outcome import STOP_OUTCOME_ENV

log = logging.getLogger(__name__)

PATH_SLUG = re.compile(r"[^A-Za-z0-9]")
# Measured prompt, whitespace stripped: "Doyouwanttocreatem5-probe.txt?1.Yes2.Yes,and...3.Notabtoamend...esctocancel".
PERMISSION_OPTIONS = re.compile(r"\d\.no")
PERMISSION_YES = "1.yes"
PERMISSION_QUESTION = "doyouwantto"
PERMISSION_FOOTER = "esctocancel"
MIN_TERMINATE_GRACE_S = 0.5
PERMISSION_TAIL = 800
PERMISSION_EXCERPT = 200
STARTUP_TIMEOUT_S = 120.0
POLL_S = 0.5
#: Longest the result waits for the cost row after /exit, and the tick it checks on.
#: The reply waits on this, so a row that comes later is backfilled once the exit ends.
COST_ROW_WAIT_S = 1.0
COST_ROW_POLL_S = 0.02
#: Interactive-block keys: whether the cost row was in the transcript at render, and the seconds waited for it.
COST_ROW_KEY = "cost_row"
COST_WAIT_KEY = "cost_wait_sec"
COST_ROW_AT_RENDER = "render"
COST_ROW_PENDING = "pending"
#: Read tick while a Stop waits for the hook's verdict, so an allow ends the turn within this.
VERDICT_POLL_S = 0.1
#: Seconds added to the finish hook's own timeout before the driver stops waiting for its verdict.
VERDICT_WAIT_MARGIN_S = 5.0
#: Shortest read while waiting for a grace expiry, so a clock that is already
#: past it cannot turn the wait into a busy loop.
MIN_GRACE_READ_S = 0.02
FALLBACK_MARKER = "interactive_fallback="
PATH_INTERACTIVE = "interactive"
PATH_FALLBACK = "interactive_fallback"

BackendFactory = Callable[[list[str], Mapping[str, str], str], PtyBackend]
FallbackRunner = Callable[..., StreamedProcess]


def project_slug(cwd: str) -> str:
    """Directory name Claude Code uses under ~/.claude/projects (every non-alphanumeric becomes -)."""
    return PATH_SLUG.sub("-", cwd)


def transcript_path_for(env: Mapping[str, str], cwd: str, session_id: str) -> Path:
    config = env.get("CLAUDE_CONFIG_DIR") or str(Path(env.get("HOME", str(Path.home()))) / ".claude")
    return Path(config) / "projects" / project_slug(cwd) / f"{session_id}.jsonl"


def tag_fallback(stdout: str) -> str:
    """Adds interactive.execution_path to the result object of a -p run; other output is left alone."""
    try:
        payload = json.loads(stdout or "")
    except json.JSONDecodeError:
        return stdout
    events = payload if isinstance(payload, list) else [payload]
    result = next(
        (e for e in reversed(events) if isinstance(e, dict) and e.get("type") == "result"), None,
    )
    if result is None:
        return stdout
    result["interactive"] = {"execution_path": PATH_FALLBACK}
    return json.dumps(payload, ensure_ascii=False)


def _spawn(argv: list[str], env: Mapping[str, str], cwd: str) -> PtyBackend:
    return PosixPtyBackend.spawn(argv, env, cwd)


@dataclass
class PermissionDenials:
    """Prompts that appeared after the prompt was delivered and were answered with Esc."""

    count: int = 0
    first: str = ""

    def as_block(self) -> dict[str, object]:
        if not self.count:
            return {}
        return {"permission_prompts_denied": self.count, "permission_prompt_first": self.first}


@dataclass
class InteractiveTransport:
    shim_python: str
    clock: Clock = field(default_factory=SystemClock)
    backend_factory: BackendFactory = _spawn
    fallback_runner: FallbackRunner = run_streaming
    startup_timeout: float = STARTUP_TIMEOUT_S
    keep_turn_dir: bool = False
    pending_exits: PendingExits = PENDING_EXITS
    exit_runner: ExitRunner = run_in_daemon_thread
    cost_backfill: CostBackfill = field(default_factory=lambda: COST_BACKFILL)

    def run(
        self, cmd: list[str], cwd: str, timeout: float, env: Mapping[str, str] | None = None,
        on_stdout_line: Callable[[str], None] | None = None,
    ) -> StreamedProcess:
        base_env = dict(env) if env is not None else {}
        turn_dir = Path(tempfile.mkdtemp(prefix="dmi-turn-", dir=base_env.get("CLAUDE_CODE_TMPDIR") or None))
        ownership = TurnOwnership(turn_dir)
        try:
            return self._run_in(ownership, cmd, cwd, timeout, base_env, on_stdout_line)
        finally:
            if not ownership.handed_off:
                self._remove_turn_dir(turn_dir)

    def _remove_turn_dir(self, turn_dir: Path) -> None:
        if not self.keep_turn_dir:
            shutil.rmtree(turn_dir, ignore_errors=True)

    def _fallback(
        self, reason: str, cmd: list[str], cwd: str, timeout: float, env: Mapping[str, str],
        on_stdout_line: Callable[[str], None] | None,
    ) -> StreamedProcess:
        log.warning("대화형 실행을 쓰지 못해 -p 로 돌린다 : %s", reason)
        done = self.fallback_runner(cmd, cwd, timeout, env, on_stdout_line)
        marker = f"{FALLBACK_MARKER}{reason}\n"
        return StreamedProcess(
            list(cmd), done.returncode, tag_fallback(done.stdout), marker + (done.stderr or ""),
            output_truncated=getattr(done, "output_truncated", False),
        )

    def _run_in(
        self, ownership: TurnOwnership, cmd: list[str], cwd: str, timeout: float, env: dict[str, str],
        on_stdout_line: Callable[[str], None] | None,
    ) -> StreamedProcess:
        turn_dir = ownership.turn_dir
        try:
            session_id = session_id_of(cmd)
            argv = to_interactive_argv(cmd, turn_dir, self.shim_python)
        except InteractiveArgvError as error:
            return self._fallback(f"argv:{error}", cmd, cwd, timeout, env, on_stdout_line)
        transcript = transcript_path_for(env, cwd, session_id)
        offset = transcript_size(transcript)
        started = self.clock.now()
        deadline = started + timeout
        backend = self.backend_factory(argv, {**interactive_env(env), STOP_OUTCOME_ENV: str(turn_dir)}, cwd)
        # Registered so a worker exit mid-turn still kills the group.
        LIVE_BACKENDS.add(backend)
        withdraw_kill = register_kill(lambda: backend.terminate(grace=MIN_TERMINATE_GRACE_S))
        try:
            startup = drive_startup(
                backend, self.clock, min(deadline, started + self.startup_timeout),
                lambda: any(turn_dir.glob("UserPromptSubmit-*.json")),
            )
            if startup.status is not StartupStatus.READY:
                log.warning("대화형 기동 화면 끝(%s) : %s", startup.handled, redact(startup.screen_tail)[-400:])
                backend.terminate(grace=self._grace(deadline))
                remaining = deadline - self.clock.now()
                if remaining <= 0:
                    raise self._timeout(cmd, timeout, turn_dir, started)
                return self._fallback(
                    f"startup:{startup.status.value}", cmd, cwd, remaining, env, on_stdout_line,
                )
            return self._finish(
                backend, ownership, transcript, offset, session_id, started, deadline, cmd, timeout,
            )
        finally:
            try:
                if not ownership.handed_off:
                    backend.terminate()
            finally:
                if not ownership.handed_off:
                    LIVE_BACKENDS.discard(backend)
                withdraw_kill()

    def _timeout(
        self, cmd: list[str], timeout: float, turn_dir: Path, started: float,
    ) -> subprocess.TimeoutExpired:
        return subprocess.TimeoutExpired(
            cmd, timeout, output=self._incomplete(REASON_TIMEOUT, turn_dir, started),
            stderr="interactive_timeout\n",
        )

    def _incomplete(self, reason: str, turn_dir: Path, started: float) -> str:
        return incomplete_result(
            reason, teammate_count=turn_teammate_count(load_events(turn_dir)),
            duration_ms=int((self.clock.now() - started) * 1000),
        )

    def _finish(
        self, backend: PtyBackend, ownership: TurnOwnership, transcript: Path, offset: int, session_id: str,
        started: float, deadline: float, cmd: list[str], timeout: float,
    ) -> StreamedProcess:
        turn_dir = ownership.turn_dir
        hook_timeout = finish_hook_timeout_s(cmd)
        verdict_wait_s = None if hook_timeout is None else hook_timeout + VERDICT_WAIT_MARGIN_S
        waits = StopWaits(verdict_wait_s=verdict_wait_s)
        screen = ScreenBuffer()
        denials = PermissionDenials()
        completion: Completion | None = None
        events: list[HookEvent] = []
        while completion is None:
            if self.clock.now() >= deadline:
                backend.terminate(grace=MIN_TERMINATE_GRACE_S)
                raise self._timeout(cmd, timeout, turn_dir, started)
            chunk = backend.read(self._read_timeout(events, verdict_wait_s))
            events = load_events(turn_dir)
            if chunk:
                screen.feed(chunk)
                if not any(event.name == "Stop" for event in events):
                    self._deny_permission_prompt(backend, screen, denials)
            completion = decide_completion(
                events, now_ns=int(self.clock.now() * NS_PER_S), cap_s=deadline - started,
                waits=waits,
            )
            if completion is None and backend.poll() is not None:
                break
        if completion is not None and completion.verdict_timed_out:
            log.warning(
                "Stop 훅 판정이 %.0f초 안에 오지 않아 유예 기준으로 턴을 마친다(session=%s)",
                verdict_wait_s or 0.0, session_id,
            )
        decided = self.clock.now()
        hand_off = completion is not None and backend.poll() is None
        terminate_sec = 0.0 if hand_off else self._reap(backend, deadline)
        if completion is None:
            return StreamedProcess(
                list(cmd), backend.returncode or 1,
                self._incomplete(REASON_PROCESS_EXIT, turn_dir, started),
                "interactive_exited_without_result\n",
                output_truncated=False,
            )
        # The exit wait runs off the request path, so the turn reports none of it.
        tail = self._tail_sec(events, decided, 0.0, terminate_sec)
        extra = {"execution_path": PATH_INTERACTIVE, TAIL_KEY: tail, **denials.as_block()}
        found, exit_sent = False, decided
        if hand_off:
            # The exit starts before the render so the session writes its cost row meanwhile.
            exit_sent = self.clock.now()
            backend.send_exit()
            found = self._await_cost_row(completion, transcript, offset, deadline)
            extra[COST_ROW_KEY] = COST_ROW_AT_RENDER if found else COST_ROW_PENDING
            extra[COST_WAIT_KEY] = round(self.clock.now() - exit_sent, 3)
        result = self._render(completion, transcript, offset, session_id, started, extra)
        if hand_off:
            scheduler = ExitScheduler(self.clock, self.pending_exits, self.exit_runner)
            after_exit = None if found else self._cost_backfill(completion, transcript, offset, session_id, exit_sent)
            ownership.handed_off = scheduler.start(
                backend, session_id, lambda: self._remove_turn_dir(turn_dir), after_exit,
            )
        return result

    def _await_cost_row(self, completion: Completion, transcript: Path, offset: int, deadline: float) -> bool:
        """The session writes its cost row some time after it receives /exit; whether it came within the bound."""
        path = Path(completion.transcript_path) if completion.transcript_path else transcript
        until = min(self.clock.now() + COST_ROW_WAIT_S, deadline)
        while not has_cost_state(path, offset) and self.clock.now() < until:
            self.clock.sleep(COST_ROW_POLL_S)
        return has_cost_state(path, offset)

    def _cost_backfill(
        self, completion: Completion, transcript: Path, offset: int, session_id: str, exit_sent: float,
    ) -> Callable[[], None]:
        """The background exit's step that records the cost table of a turn whose reply went out without it."""
        path = Path(completion.transcript_path) if completion.transcript_path else transcript

        def backfill() -> None:
            found = has_cost_state(path, offset)
            fields: dict[str, Any] = {
                "session_id": session_id, "prompt_id": completion.prompt_id or "", "found": found,
                "latency_sec": round(self.clock.now() - exit_sent, 3),
            }
            if found:
                delta = compute_delta(path, offset)
                fields["model_usage"] = audit_table(delta.model_usage)
                fields["model_usage_session"] = session_id
            self.cost_backfill.record(**fields)

        return backfill

    def _read_timeout(self, events: list[HookEvent], verdict_wait_s: float | None = None) -> float:
        """One poll tick, shortened to land on the Stop grace expiry when that comes sooner."""
        remaining = grace_remaining_s(
            events, now_ns=int(self.clock.now() * NS_PER_S), verdict_wait_s=verdict_wait_s,
        )
        if remaining is None:
            return POLL_S
        return min(VERDICT_POLL_S, max(remaining, MIN_GRACE_READ_S))

    @staticmethod
    def _tail_sec(
        events: list[HookEvent], decided: float, exit_wait_sec: float, terminate_sec: float,
    ) -> dict[str, float]:
        """Where the time after the last Stop went, for the audit time breakdown."""
        stamp = last_stop_ns(events)
        wait = max(0.0, decided - stamp / NS_PER_S) if stamp is not None else 0.0
        return {
            TAIL_COMPLETION_WAIT: round(wait, 3),
            TAIL_EXIT_WAIT: round(exit_wait_sec, 3),
            TAIL_TERMINATE: round(terminate_sec, 3),
        }

    def _grace(self, deadline: float) -> float:
        return min(TERMINATE_GRACE, max(deadline - self.clock.now(), MIN_TERMINATE_GRACE_S))

    def _reap(self, backend: PtyBackend, deadline: float) -> float:
        """Terminates a process that needs no graceful exit; returns the seconds spent."""
        begun = self.clock.now()
        backend.terminate(grace=self._grace(deadline))
        return self.clock.now() - begun

    @staticmethod
    def is_permission_prompt(tail: str) -> bool:
        """Question, a Yes/No option list and the cancel footer, all in the latest screen tail."""
        text = tail.casefold()
        return (
            PERMISSION_QUESTION in text and PERMISSION_YES in text and PERMISSION_FOOTER in text
            and PERMISSION_OPTIONS.search(text) is not None
        )

    @staticmethod
    def _deny_permission_prompt(backend: PtyBackend, screen: ScreenBuffer, denials: PermissionDenials) -> None:
        tail = screen.text[-PERMISSION_TAIL:]
        if not InteractiveTransport.is_permission_prompt(tail):
            return
        backend.write(KEY_ESC)
        denials.count += 1
        if not denials.first:
            denials.first = tail[-PERMISSION_EXCERPT:]
        screen.clear()

    def _render(
        self, completion: Completion, transcript: Path, offset: int, session_id: str, started: float,
        extra: dict[str, object],
    ) -> StreamedProcess:
        path = Path(completion.transcript_path) if completion.transcript_path else transcript
        delta = compute_delta(path, offset)
        stdout = render_result(
            completion, delta, session_id=session_id,
            duration_ms=int((self.clock.now() - started) * 1000), interactive_extra=extra,
        )
        return StreamedProcess(
            [], 1 if completion.is_error else 0, stdout, "", output_truncated=False,
        )
