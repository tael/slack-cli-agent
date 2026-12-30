"""Process lookups the watch runner does for a read-only check turn.

The check turn gets only read tools, yet a restart watch can only finish once
the old process is gone and the new one is up, which takes a process list.
Without one the turn answered WATCH_STILL on every round until the job aged
out. The runner reads the list itself and hands the values to the prompt.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from .watch_github import NUMBER

log = logging.getLogger(__name__)

# A pid in the condition: a bare 3-7 digit number. Clock times, dates and
# commit hashes fall outside it; a stray number only costs one not-found line.
_PID = re.compile(r"(?<![\w.:/-])(\d{3,7})(?![\w.:/-])")
# A pid file the condition names; its current value is looked up too.
_PID_FILE = re.compile(r"(/[^\s'\"`,()]+\.pid)\b")
_MAX_PIDS = 12

PsRunner = Callable[[list[str]], dict[str, str]]


def _ps(pids: list[str]) -> dict[str, str]:
    """pid -> "start time | command" for the pids still running."""
    try:
        out = subprocess.run(
            ["ps", "-o", "pid=,lstart=,command=", "-p", ",".join(pids)],
            capture_output=True, text=True, timeout=5, check=False,
            # C locale keeps lstart at five fields; a Korean one gives four.
            env={**os.environ, "LC_ALL": "C"},
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("감시 프로세스 조회 실패 : %s", exc)
        return {}
    alive: dict[str, str] = {}
    for line in out.splitlines():
        parts = line.split(None, 6)
        if len(parts) == 7:
            alive[parts[0]] = f"{' '.join(parts[1:6])} | {parts[6][:120]}"
    return alive


# A restart watch that mentions a pid file change without naming a pid file path
# still needs the bot's own pid files; without them the section was empty and the
# turn answered WATCH_STILL every round.
_RESTART_WORDS = re.compile(r"재기동|재시작|restart|pid", re.IGNORECASE)


def _boot_note(pid_file: Path) -> str:
    """The start-time suffix from the boot.json next to a pid file, or ""."""
    boot = pid_file.with_name(pid_file.stem + ".boot.json")
    try:
        started = float(json.loads(boot.read_text())["started_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    return f" (boot.json 시작 {time.strftime('%H:%M:%S', time.localtime(started))})"


def process_snapshot_note(
    condition: str,
    ps: PsRunner = _ps,
    own_pid_files: Sequence[Path] = (),
    registered_at: float | None = None,
) -> str:
    """Prompt section with the live state of every pid the condition names,
    or "" when it names none.

    own_pid_files are added when the condition talks about a restart, so a pid
    file change can be checked against the
    watch's registration time.
    """
    named = list(dict.fromkeys(_PID_FILE.findall(condition)))
    # Added even when the condition names some pid file by path: a condition
    # that writes one file as a full path and the other bare ("worker.pid")
    # would otherwise leave the bare one out of the snapshot.
    if _RESTART_WORDS.search(condition):
        named = list(dict.fromkeys([*named, *(str(p) for p in own_pid_files)]))
    files: dict[str, str] = {}
    for raw in named:
        try:
            files[raw] = Path(raw).read_text().split()[0]
        except (OSError, IndexError):
            files[raw] = ""
    named_pids = _PID.findall(NUMBER.sub(" ", condition))
    pids = list(dict.fromkeys([*named_pids, *(v for v in files.values() if v)]))[:_MAX_PIDS]
    if not pids and not files:
        return ""
    alive = ps(pids) if pids else {}
    lines = ["", "", "프로세스 조회 (감시 실행기가 이 확인 직전에 ps 로 조회한 값)"]
    if registered_at is not None:
        lines.append(f"- 감시 등록 시각 : {time.strftime('%H:%M:%S', time.localtime(registered_at))}. "
                     "이 시각 뒤에 시작한 프로세스가 pid 파일에 있으면 등록 때의 이전 프로세스는 교체된 것이다")
    for path, value in files.items():
        lines.append(f"- {path} 현재 값 : {value or '읽지 못함'}{_boot_note(Path(path))}")
    for pid in pids:
        lines.append(f"- pid {pid} : " + (f"실행 중, 시작 {alive[pid]}" if pid in alive else "없음(종료됨)"))
    return "\n".join(lines)
