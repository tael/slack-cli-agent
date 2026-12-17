"""The answer a turn gives when the engine's time limit cut it off."""

from __future__ import annotations

from ..engine.turn_progress import TurnProgress
from .fast_ack import strip_mentions
from .markers import strip_control_tags

TIMEOUT_HEAD = "{limit}초 상한에 걸려 끊김."
TIMEOUT_HEAD_NO_LIMIT = "시간 상한에 걸려 끊김."
PROGRESS_NONE = "끊기기 전 진행은 기록에서 읽지 못함."
LAST_TEXT_LABEL = "끊기기 전 마지막 말 :"
TOOLS_LABEL = "끝낸 도구 호출 : {counts}"
TOOLS_ERRORS = " (오류 {errors}건)"


def _quotable(text: str) -> str:
    """The model's last words without internal tag lines or mentions that would ping someone."""
    kept, _dropped = strip_control_tags(text)
    return "\n".join(strip_mentions(line) for line in kept.splitlines())


def timeout_answer(limit_sec: int | None, progress: TurnProgress | None, note: str) -> str:
    """Why the turn stopped, how far it got and, when queued, that it goes on."""
    lines = [TIMEOUT_HEAD.format(limit=limit_sec) if limit_sec else TIMEOUT_HEAD_NO_LIMIT]
    if progress is None:
        lines.append(PROGRESS_NONE)
    else:
        quoted = [line for line in _quotable(progress.last_text).splitlines() if line.strip()]
        if quoted:
            lines.append(LAST_TEXT_LABEL)
            lines.extend(f"> {line}" for line in quoted)
        if progress.tool_counts:
            counts = ", ".join(f"{name} {count}" for name, count in progress.tool_counts)
            lines.append(TOOLS_LABEL.format(counts=counts) + (
                TOOLS_ERRORS.format(errors=progress.tool_errors) if progress.tool_errors else ""
            ))
    if note:
        lines.append(note)
    return "\n".join(lines)
