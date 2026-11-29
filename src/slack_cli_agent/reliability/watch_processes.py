"""Process lookups the watch runner does for a read-only check turn.

The check turn gets only read tools, yet a restart watch can only finish once
the old process is gone and the new one is up, which takes a process list.
Without one the turn answered WATCH_STILL on every round until the job aged
out. The runner reads the list itself and hands the values to the prompt.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger(__name__)

# A pid in the condition: a bare 3-7 digit number. Clock times, dates and
# commit hashes fall outside it; a stray number only costs one "없음" line.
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


def process_snapshot_note(condition: str, ps: PsRunner = _ps) -> str:
    """Prompt section with the live state of every pid the condition names,
    or "" when it names none."""
    files: dict[str, str] = {}
    for raw in dict.fromkeys(_PID_FILE.findall(condition)):
        try:
            files[raw] = Path(raw).read_text().split()[0]
        except (OSError, IndexError):
            files[raw] = ""
    pids = list(dict.fromkeys([*_PID.findall(condition), *(v for v in files.values() if v)]))[:_MAX_PIDS]
    if not pids and not files:
        return ""
    alive = ps(pids) if pids else {}
    lines = ["", "", "프로세스 조회 (감시 실행기가 이 확인 직전에 ps 로 조회한 값)"]
    for path, value in files.items():
        lines.append(f"- {path} 현재 값 : {value or '읽지 못함'}")
    for pid in pids:
        lines.append(f"- pid {pid} : " + (f"실행 중, 시작 {alive[pid]}" if pid in alive else "없음(종료됨)"))
    return "\n".join(lines)
