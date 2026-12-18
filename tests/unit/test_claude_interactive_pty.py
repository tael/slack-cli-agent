from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

from slack_cli_agent.engine.claude_interactive.pty_driver import (
    EXIT_COMMAND,
    LIVE_BACKENDS,
    FakeClock,
    FakePtyBackend,
    LiveBackends,
    PosixPtyBackend,
    ScriptedChunk,
    StartupStatus,
    drive_startup,
)
from slack_cli_agent.engine.claude_interactive.tui_dialogs import (
    ADD_DIR_DIALOG,
    CHROME_EXTENSION_DIALOG,
    DEFAULT_DIALOGS,
    FOLDER_TRUST_DIALOG,
    KEY_DOWN,
    KEY_ENTER,
    KEY_ESC,
    DialogKind,
    KeyTiming,
    ScreenBuffer,
    detect_dialog,
    strip_screen,
)

ADD_DIR_SCREEN = "\x1b[2K\x1b[1mAdding a new directory\x1b[0m\r\n 1. No\r\n 2. Yes, add it\r\n"
TRUST_SCREEN = "\x1b[?25l Yes, I trust this folder\r\n Enter to confirm \xb7 Esc to cancel"
CHROME_SCREEN = "Claude in Chrome extension detected\r\n"
UNKNOWN_SCREEN = "Some new prompt\r\n Press Enter to confirm \xb7 Esc to cancel"


def run(script, delivered=lambda: False, deadline=100.0, **kwargs):
    clock = FakeClock()
    backend = FakePtyBackend(script, clock=clock, **kwargs.pop("backend_kwargs", {}))
    result = drive_startup(backend, clock, deadline, delivered, **kwargs)
    return result, backend, clock


def test_strip_screen_removes_ansi_osc_and_whitespace():
    raw = "\x1b]0;title\x07\x1b[1;32mYes,\x1b[0m  add\r\n it\x1b(B"
    assert strip_screen(raw) == "Yes,addit"
    assert strip_screen("\x1b]8;;http://x\x1b\\link\x1b]8;;\x1b\\") == "link"


def test_screen_buffer_rolls_and_clears():
    buf = ScreenBuffer(limit=10)
    buf.feed(b"abcdef")
    buf.feed("ghijkl mn")
    assert buf.text == "efghijklmn"
    buf.clear()
    assert buf.text == ""


def test_detect_known_dialogs():
    assert detect_dialog(strip_screen(ADD_DIR_SCREEN)).spec is ADD_DIR_DIALOG
    assert detect_dialog(strip_screen(TRUST_SCREEN)).spec is FOLDER_TRUST_DIALOG
    assert detect_dialog(strip_screen(CHROME_SCREEN)).spec is CHROME_EXTENSION_DIALOG


def test_once_dialog_not_repeated_and_not_unknown():
    screen = strip_screen(TRUST_SCREEN)
    match = detect_dialog(screen, DEFAULT_DIALOGS, frozenset({FOLDER_TRUST_DIALOG.label}))
    assert match.kind is DialogKind.NONE


def test_repeatable_dialog_matches_again():
    screen = strip_screen(ADD_DIR_SCREEN)
    match = detect_dialog(screen, DEFAULT_DIALOGS, frozenset({ADD_DIR_DIALOG.label}))
    assert match.spec is ADD_DIR_DIALOG


@pytest.mark.parametrize("footer", ["Enter to confirm", "Esc to cancel", "Esc to exit"])
def test_unknown_dialog_by_footer(footer):
    match = detect_dialog(strip_screen(f"Strange question\r\n {footer}"))
    assert match.kind is DialogKind.UNKNOWN
    assert match.tail.lower().endswith(strip_screen(footer).lower())


def test_plain_output_is_no_dialog():
    assert detect_dialog(strip_screen("Welcome back\r\n> ")).kind is DialogKind.NONE


def test_drive_answers_add_dir_five_times_with_measured_timing():
    script = [ScriptedChunk(ADD_DIR_SCREEN, after_writes=2 * i) for i in range(5)]
    done = {"v": False}
    backend_script = [*script, ScriptedChunk("ready", after_writes=10)]
    clock = FakeClock()
    backend = FakePtyBackend(backend_script, clock=clock)

    def delivered() -> bool:
        done["v"] = len(backend.written) >= 10 and not backend._script
        return done["v"]

    result = drive_startup(backend, clock, 1000.0, delivered)
    assert result.status is StartupStatus.READY
    assert result.handled == ("add_dir",) * 5
    assert backend.written == [KEY_DOWN, KEY_ENTER] * 5
    assert clock.sleeps.count(1.2) == 5
    assert clock.sleeps.count(1.0) == 10


def test_drive_trust_then_chrome_in_order():
    script: list[ScriptedChunk | str] = [TRUST_SCREEN, ScriptedChunk(CHROME_SCREEN, after_writes=2)]
    clock = FakeClock()
    backend = FakePtyBackend(script, clock=clock)
    result = drive_startup(backend, clock, 1000.0, lambda: backend.written == [KEY_DOWN, KEY_ENTER, KEY_ESC])
    assert result.status is StartupStatus.READY
    assert result.handled == ("folder_trust", "chrome_extension")


def test_drive_trust_answered_once_even_if_screen_redraws():
    script: list[ScriptedChunk | str] = [
        TRUST_SCREEN, ScriptedChunk(TRUST_SCREEN, after_writes=2), ScriptedChunk("x", after_writes=2),
    ]
    clock = FakeClock()
    backend = FakePtyBackend(script, clock=clock)
    result = drive_startup(backend, clock, 50.0, lambda: False)
    assert result.handled == ("folder_trust",)
    assert backend.written == [KEY_DOWN, KEY_ENTER]
    assert result.status is StartupStatus.TIMEOUT


def test_drive_unknown_dialog_aborts_without_keys():
    result, backend, _ = run([UNKNOWN_SCREEN])
    assert result.status is StartupStatus.UNKNOWN_DIALOG
    assert backend.written == []
    assert "entertoconfirm" in result.screen_tail.lower()


def test_drive_unknown_after_known_reports_handled():
    result, _, _ = run([ADD_DIR_SCREEN, ScriptedChunk(UNKNOWN_SCREEN, after_writes=2)])
    assert result.status is StartupStatus.UNKNOWN_DIALOG
    assert result.handled == ("add_dir",)


def test_drive_delivered_before_any_screen_is_ready():
    result, backend, clock = run([], delivered=lambda: True)
    assert result.status is StartupStatus.READY
    assert backend.written == []
    assert clock.sleeps == []


def test_unknown_dialog_after_delivery_is_ignored():
    result, _, _ = run([UNKNOWN_SCREEN], delivered=lambda: True)
    assert result.status is StartupStatus.READY


def test_drive_exited_before_delivery():
    result, _, _ = run(["booting"], backend_kwargs={"exit_code_when_drained": 1})
    assert result.status is StartupStatus.EXITED
    assert result.returncode == 1


def test_drive_timeout():
    result, _, clock = run([], deadline=5.0)
    assert result.status is StartupStatus.TIMEOUT
    assert clock.time >= 5.0


def test_custom_key_timing():
    clock = FakeClock()
    backend = FakePtyBackend([CHROME_SCREEN], clock=clock)
    drive_startup(backend, clock, 100.0, lambda: bool(backend.written), timing=KeyTiming(before=0.1, between=0.2))
    assert clock.sleeps[:2] == [0.1, 0.2]


def test_fake_backend_exit_and_terminate():
    backend = FakePtyBackend([])
    backend.send_exit()
    assert backend.written == [EXIT_COMMAND]
    assert backend.poll() == 0
    other = FakePtyBackend([])
    other.terminate()
    assert other.terminated and other.poll() is not None


@pytest.mark.skipif(os.environ.get("SCA_PTY_INTEGRATION") != "1", reason="set SCA_PTY_INTEGRATION=1")
def test_posix_backend_killpg_leaves_no_group_member(tmp_path):
    backend = PosixPtyBackend.spawn(
        ["/bin/sh", "-c", "printf 'Yes, add it\\n'; sleep 5 & sleep 5"],
        {"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        str(tmp_path),
    )
    pgid = backend.process_group
    collected = b""
    deadline = time.monotonic() + 3
    while b"add it" not in collected and time.monotonic() < deadline:
        collected += backend.read(0.2)
    assert b"add it" in collected
    backend.terminate(grace=2.0)
    assert backend.returncode is not None
    ps = subprocess.run(["ps", "-A", "-o", "pgid="], capture_output=True, text=True, check=True).stdout
    assert str(pgid) not in ps.split()
    assert sys.platform != "win32"


def test_screen_buffer_joins_escape_split_across_reads() -> None:
    buffer = ScreenBuffer()
    buffer.feed(b"No, exit Yes, add\x1b")
    buffer.feed(b"[13Git enter to confirm")
    assert "Yes,addit" in buffer.text


def test_screen_buffer_joins_utf8_split_across_reads() -> None:
    encoded = "\u276f No".encode()
    buffer = ScreenBuffer()
    buffer.feed(encoded[:2])
    buffer.feed(encoded[2:])
    assert buffer.text == "\u276fNo"


class _Stub:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.terminated = 0

    def terminate(self, grace: float = 0.0) -> None:
        self.terminated += 1
        if self.fail:
            raise OSError("gone")


def test_live_registry_terminates_all_even_when_one_fails() -> None:
    registry = LiveBackends()
    first, broken, last = _Stub(), _Stub(fail=True), _Stub()
    for item in (first, broken, last):
        registry.add(item)
    registry.discard(first)
    registry.terminate_all()
    assert (first.terminated, broken.terminated, last.terminated) == (0, 1, 1)
    registry.terminate_all()
    assert broken.terminated == 1 and registry.snapshot() == []


def _group_members(pgid: int) -> list[str]:
    ps = subprocess.run(["ps", "-A", "-o", "pgid=,pid="], capture_output=True, text=True, check=True).stdout
    return [line for line in ps.splitlines() if line.split()[:1] == [str(pgid)]]


@pytest.mark.skipif(os.environ.get("SCA_PTY_INTEGRATION") != "1", reason="set SCA_PTY_INTEGRATION=1")
def test_terminate_all_live_reaps_grandchildren(tmp_path):
    backend = PosixPtyBackend.spawn(
        ["/bin/sh", "-c", "sleep 100 & sleep 100"], {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}, str(tmp_path),
    )
    pgid = backend.process_group
    assert backend in LIVE_BACKENDS.snapshot()
    time.sleep(0.3)
    assert len(_group_members(pgid)) >= 3
    LIVE_BACKENDS.terminate_all()
    assert _group_members(pgid) == []
    assert backend not in LIVE_BACKENDS.snapshot()


@pytest.mark.skipif(os.environ.get("SCA_PTY_INTEGRATION") != "1", reason="set SCA_PTY_INTEGRATION=1")
def test_terminate_removes_backend_from_registry(tmp_path):
    backend = PosixPtyBackend.spawn(
        ["/bin/sh", "-c", "sleep 100 & sleep 100"], {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}, str(tmp_path),
    )
    pgid = backend.process_group
    backend.terminate(grace=1.0)
    assert _group_members(pgid) == []
    assert backend not in LIVE_BACKENDS.snapshot()
