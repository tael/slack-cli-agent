"""One post-deploy request, judged from outside the bot.

After the supervisor restarts the bot onto a commit it has not checked yet, it runs
one short request through the real request path against a fake Slack workspace
(sim). A failure adds a warning line to the restart report. The check never stops
or restarts the bot: every failure to run it ends as "unknown" and no warning.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ..core.errors import ConfigError
from ..core.failure_notice import failure_notice
from ..storage.atomic_file import write_text_atomic

PASSED = "passed"
FAILED = "failed"
TIMEOUT = "timeout"
UNKNOWN = "unknown"
STARTED = "started"

BOT_EXCEPTION = "bot_exception"
ENGINE_FAILURE = "engine_failure"
DEGRADED = "degraded"
NO_REPLY = "no_reply"

#: The sim turn is an owner request in the admin channel, so it takes the same planning
#: path as an owner turn. Read-only: the sim runs tools in the bot's real work area.
CANARY_PROMPT = (
    "서로 독립인 두 가지를 확인해서 한 줄로 합쳐 답해라. "
    "(1) 작업 디렉터리 최상위의 파일과 폴더 개수 (2) 지금 UTC 시각. "
    "읽기만 하고 아무것도 수정·설치·재기동하지 마라."
)


def _notice_head(exc: BaseException) -> str:
    return failure_notice(exc, ts="", source_changed=False).splitlines()[0]


_BOT_FAILURE_NOTICES = (_notice_head(ConfigError("")), _notice_head(RuntimeError("")))


@dataclass(frozen=True)
class CanaryResult:
    status: str
    kind: str = ""
    elapsed: float = 0.0
    model: str = ""
    detail: str = ""


@dataclass(frozen=True)
class CanaryRecord:
    head: str
    status: str
    at: float


def classify_canary(
    *,
    timed_out: bool,
    reply_texts: Sequence[str],
    audit_row: Mapping[str, Any] | None,
    elapsed: float,
) -> CanaryResult:
    """Verdict of one sim turn. A row with no model was written by the bot's own
    exception handler; an engine that answered with a failure leaves its model."""
    if timed_out:
        return CanaryResult(TIMEOUT, elapsed=elapsed)
    model = str((audit_row or {}).get("model") or "")
    if any(text.startswith(notice) for text in reply_texts for notice in _BOT_FAILURE_NOTICES):
        return CanaryResult(FAILED, BOT_EXCEPTION, elapsed, model)
    if audit_row is None:
        if not reply_texts:
            return CanaryResult(FAILED, NO_REPLY, elapsed)
        return CanaryResult(UNKNOWN, elapsed=elapsed, detail="요청 기록 행을 찾지 못했다")
    if not audit_row.get("ok"):
        return CanaryResult(FAILED, ENGINE_FAILURE if model else BOT_EXCEPTION, elapsed, model)
    if audit_row.get("plan_prestart_status") == "error":
        return CanaryResult(FAILED, DEGRADED, elapsed, model, "plan_prestart")
    if not reply_texts:
        return CanaryResult(FAILED, NO_REPLY, elapsed, model)
    return CanaryResult(PASSED, elapsed=elapsed, model=model)


def canary_warning(result: CanaryResult, head: str) -> str:
    """One report line, or "" for a pass and for a run that could not be judged."""
    where = f"({head[:7]})"
    if result.status == TIMEOUT:
        return f"경고 : 배포 뒤 시험 요청이 {result.elapsed:.0f}초 안에 끝나지 않았습니다 {where}"
    if result.status != FAILED:
        return ""
    text = {
        BOT_EXCEPTION: "이 봇 코드 안에서 실패했습니다. 요청 처리 경로를 확인하세요",
        ENGINE_FAILURE: "에서 엔진이 실패를 돌려줬습니다. 엔진 장애일 수 있어 코드 결함으로 단정할 수 없습니다",
        DEGRADED: f"은 통과했지만 선택 단계가 실패했습니다 : {result.detail}",
        NO_REPLY: "이 답을 게시하지 않았습니다",
    }.get(result.kind, "이 실패했습니다")
    return f"경고 : 배포 뒤 시험 요청{text} {where}"


def result_line(result: CanaryResult) -> str:
    return json.dumps(asdict(result), ensure_ascii=False)


def parse_result_line(output: str) -> CanaryResult:
    """The last line of `output` that holds a result object; unknown when there is none."""
    for line in reversed((output or "").splitlines()):
        try:
            data = json.loads(line)
            if isinstance(data, dict) and "status" in data:
                return CanaryResult(
                    status=str(data["status"]),
                    kind=str(data.get("kind", "")),
                    elapsed=float(data.get("elapsed", 0.0)),
                    model=str(data.get("model", "")),
                    detail=str(data.get("detail", "")),
                )
        except (ValueError, TypeError):
            continue
    return CanaryResult(UNKNOWN, detail="시험 요청 출력을 해석하지 못했다")


def read_canary_record(path: Path) -> CanaryRecord | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return CanaryRecord(head=str(data["head"]), status=str(data["status"]), at=float(data["at"]))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def write_canary_record(path: Path, record: CanaryRecord) -> None:
    write_text_atomic(path, json.dumps(asdict(record)), parents=False)


def canary_due(record: CanaryRecord | None, head: str) -> bool:
    """Once per commit, whatever the earlier run's outcome."""
    return bool(head) and (record is None or record.head != head)


def run_canary_process(
    argv: Sequence[str],
    *,
    timeout_sec: float,
    popen: Callable[..., Any] = subprocess.Popen,
    killpg: Callable[[int, int], None] = os.killpg,
) -> CanaryResult:
    """Runs the child in its own session so a timeout also ends the engine CLI it spawned."""
    try:
        proc = popen(
            list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, start_new_session=True,
        )
    except OSError as exc:
        return CanaryResult(UNKNOWN, detail=f"시험 요청을 실행하지 못했다 : {exc}")
    try:
        out, _ = proc.communicate(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.communicate(timeout=5)
        return CanaryResult(TIMEOUT, elapsed=timeout_sec)
    return parse_result_line(out)
