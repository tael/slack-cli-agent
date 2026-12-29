"""`slack-cli-agent agy-run`: one bounded agy call for the gemini worker.

Wraps the agy binary with a timeout and an output cap. A rate limit, a quota
stop or a timeout ends the run with no retry, one marker line on stdout and
exit code FALLBACK_EXIT; the main then falls back to the lookup worker. The
reason is appended to `<state dir>/gemini_fallback.jsonl`, and so is each
successful run (kind gemini_ok), with the turn id when the env has one.

`--brief` is for a caller with a short wait cap: low effort, few searches and
a time limit that ends before the cap.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, ClassVar, TextIO

from ..cli_base import CliCommand
from ..config.gemini_worker import AGY_BINARY, AGY_BINARY_ENV, BRIEF_EFFORT, BRIEF_TIMEOUT_SEC
from ..core.jsonl import jsonl_lines
from ..core.jsonsafe import dump_json
from ..reliability.restart import TURN_ID_ENV

DEFAULT_TIMEOUT_SEC = 120
DEFAULT_MAX_CHARS = 20_000
TIMEOUT_ENV = "SCA_AGY_TIMEOUT_SEC"
MAX_CHARS_ENV = "SCA_AGY_MAX_CHARS"
BINARY_ENV = AGY_BINARY_ENV
STATE_DIR_ENV = "SCA_STATE_DIR"

FALLBACK_EXIT = 75
FAILURE_EXIT = 1
FALLBACK_LOG = "gemini_fallback.jsonl"
MARKER_PREFIX = "GEMINI_FALLBACK reason="
TRUNCATION_MARK = "[GEMINI_TRUNCATED]"

BRIEF_NOTE = (
    "\n\n검색과 페이지 열람은 합쳐 4회 안에 끝내고, 50초 안에 답을 낸다. "
    "확인하지 못한 항목은 미확인이라고 적는다."
)

RATE_LIMIT = "rate_limit"
QUOTA = "quota"
TIMEOUT = "timeout"

# Quota is checked before rate limit: a "quota exceeded" body often carries 429 too.
_QUOTA_RE = re.compile(r"quota (?:exceeded|reached)|exceeded your (?:current )?quota|usage limit", re.IGNORECASE)
_RATE_LIMIT_RE = re.compile(r"\b429\b|rate[ _-]?limit|too many requests|RESOURCE_EXHAUSTED", re.IGNORECASE)


TimeoutExpired = subprocess.TimeoutExpired


def classify_failure(stderr: str, stdout: str = "", *, timed_out: bool = False) -> str | None:
    """The fallback reason, or None when the failure is not a limit or timeout."""
    if timed_out:
        return TIMEOUT
    text = f"{stderr}\n{stdout}"
    if _QUOTA_RE.search(text):
        return QUOTA
    if _RATE_LIMIT_RE.search(text):
        return RATE_LIMIT
    return None


def cap_output(text: str, limit: int) -> str:
    """`text` cut to `limit` characters with a mark; unchanged when it fits."""
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit] + f"\n{TRUNCATION_MARK} {len(text) - limit}자 생략"


def fallback_marker(reason: str) -> str:
    return MARKER_PREFIX + reason


def _positive(env: Mapping[str, str], key: str, default: int) -> int:
    try:
        value = int(str(env.get(key, "")).strip())
    except ValueError:
        return default
    return value if value > 0 else default


def build_command(binary: str, prompt: str, timeout_sec: int, *, brief: bool = False) -> list[str]:
    """Same flags as engine/gemini.py: one-shot, stream-json, print timeout under the process limit."""
    return [
        binary, "--output-format", "stream-json", "--dangerously-skip-permissions",
        *(("--effort", BRIEF_EFFORT) if brief else ()),
        "--print-timeout", f"{max(1, timeout_sec - 5)}s", "-p", prompt + BRIEF_NOTE if brief else prompt,
    ]


def extract_answer(stdout: str) -> str:
    """The `response` of the last result event; raw stdout when none is readable."""
    answer = ""
    for line in jsonl_lines(stdout):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        result = event.get("result") if isinstance(event, dict) and event.get("event") == "result" else None
        if isinstance(result, dict):
            answer = str(result.get("response") or "")
    return answer.strip() or stdout.strip()


def _record(env: Mapping[str, str], line: dict[str, Any]) -> None:
    state_dir = str(env.get(STATE_DIR_ENV, "")).strip()
    if not state_dir:
        return
    turn_id = str(env.get(TURN_ID_ENV, "")).strip()
    row = {**line, "turn_id": turn_id} if turn_id else line
    try:
        path = Path(state_dir) / FALLBACK_LOG
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(dump_json(row) + "\n")
    except OSError:
        pass


def _record_fallback(env: Mapping[str, str], reason: str, elapsed_sec: float) -> None:
    _record(env, {"kind": "gemini_fallback", "reason": reason, "elapsed_sec": round(elapsed_sec, 1), "at": time.time()})


def _record_ok(env: Mapping[str, str], elapsed_sec: float) -> None:
    _record(env, {"kind": "gemini_ok", "elapsed_sec": round(elapsed_sec, 1), "at": time.time()})


def run(prompt: str, env: Mapping[str, str], stdout: TextIO, *, brief: bool = False) -> int:
    timeout_sec = _positive(env, TIMEOUT_ENV, DEFAULT_TIMEOUT_SEC)
    if brief:
        timeout_sec = min(timeout_sec, BRIEF_TIMEOUT_SEC)
    max_chars = _positive(env, MAX_CHARS_ENV, DEFAULT_MAX_CHARS)
    command = build_command(str(env.get(BINARY_ENV) or AGY_BINARY), prompt, timeout_sec, brief=brief)
    started = time.monotonic()
    out, err, timed_out, code = "", "", False, 0
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, timeout=timeout_sec, check=False,
        )
        out, err, code = done.stdout or "", done.stderr or "", done.returncode
    except TimeoutExpired:
        timed_out = True
    except OSError as exc:
        print(f"agy 를 실행하지 못했다 : {exc}", file=stdout)
        return FAILURE_EXIT
    reason = classify_failure(err, out, timed_out=timed_out) if (timed_out or code != 0 or not out.strip()) else None
    if reason is not None:
        _record_fallback(env, reason, time.monotonic() - started)
        print(fallback_marker(reason), file=stdout)
        return FALLBACK_EXIT
    if code != 0:
        print(f"agy 실행이 실패했다 (종료 코드 {code})", file=stdout)
        return FAILURE_EXIT
    _record_ok(env, time.monotonic() - started)
    print(cap_output(extract_answer(out), max_chars), file=stdout)
    return 0


class AgyRunCommand(CliCommand):
    name: ClassVar[str] = "agy-run"
    help: ClassVar[str] = "gemini 작업자용 agy 호출. 타임아웃과 출력 상한을 걸고, 한도·타임아웃이면 폴백 표식을 낸다"

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("prompt", help="agy 에 넘길 지시문")
        parser.add_argument(
            "--brief", action="store_true",
            help=f"대기 상한이 짧은 조회 작업자용. 검색 횟수를 줄이고 {BRIEF_TIMEOUT_SEC}초 안에 끝낸다",
        )

    def execute(self, args: argparse.Namespace, stdout: TextIO) -> int:
        return run(args.prompt, os.environ, stdout, brief=args.brief)
