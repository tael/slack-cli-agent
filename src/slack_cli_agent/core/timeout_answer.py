"""The answer a turn gives when the engine's time limit cut it off."""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..engine.turn_progress import LAST_TEXT_MAX_CHARS, TurnProgress
from .fast_ack import strip_mentions
from .markers import strip_control_tags

TIMEOUT_HEAD = "{limit}초 상한에 걸려 끊김."
TIMEOUT_HEAD_NO_LIMIT = "시간 상한에 걸려 끊김."
PROGRESS_NONE = "끊기기 전 진행 내역은 확인되지 않음."
LAST_TEXT_LABEL = "끊기기 전 마지막 말 :"
TOOLS_LABEL = "끝낸 도구 호출 : {counts}"
TOOLS_ERRORS = " (오류 {errors}건)"
RETRY_TIMEOUT_HEADER = "새 세션 재시도도 상한에 걸려 끊김 (합계 {total}초: 첫 시도 {first}초, 재시도 {retry}초)."
FIRST_ATTEMPT_LAST_TEXT_LABEL = "첫 시도 마지막 말 :"
FIRST_ATTEMPT_TOOLS_LABEL = "첫 시도 도구 호출 : {counts}"
RETRY_LAST_TEXT_LABEL = "재시도 마지막 말 :"
RETRY_TOOLS_LABEL = "재시도 도구 호출 : {counts}"
FIRST_ATTEMPT_NO_PROGRESS = "첫 시도 진행 내역은 확인되지 않음."


@dataclass(frozen=True)
class FirstAttempt:
    """What the attempt before a new-session retry cost the asker and had done."""

    seconds: int
    progress: TurnProgress | None


FENCE = "```"
_FENCE_LINE_RE = re.compile(r"^\s*```", re.MULTILINE)


def _quotable(text: str) -> str:
    """The model's last words without internal tag lines or mentions that would ping someone.

    Cleaned before it is cut: a cut inside a mention or a tag would leave a piece the cleaning
    no longer recognizes. A cut inside a code fence closes the fence, or the lines after the
    quote would render as code.
    """
    kept, _dropped = strip_control_tags(text)
    cleaned = "\n".join(line for line in (strip_mentions(line) for line in kept.splitlines()) if line.strip())
    if len(cleaned) <= LAST_TEXT_MAX_CHARS:
        return cleaned
    cut = cleaned[: LAST_TEXT_MAX_CHARS - 1] + "…"
    return cut + "\n" + FENCE if len(_FENCE_LINE_RE.findall(cut)) % 2 else cut


def _progress_lines(progress: TurnProgress, last_label: str, tools_label: str) -> list[str]:
    lines: list[str] = []
    quoted = _quotable(progress.last_text).splitlines()
    if quoted:
        lines.append(last_label)
        lines.extend(f"> {line}" for line in quoted)
    if progress.tool_counts:
        counts = ", ".join(f"{name} {count}" for name, count in progress.tool_counts)
        lines.append(tools_label.format(counts=counts) + (
            TOOLS_ERRORS.format(errors=progress.tool_errors) if progress.tool_errors else ""
        ))
    return lines


def timeout_answer(
    limit_sec: int | None, progress: TurnProgress | None, note: str, first: FirstAttempt | None = None,
) -> str:
    """Why the turn stopped, how far it got and, when queued, that it goes on.

    `first` is set when a new-session retry ran: the header then gives the whole wait and the
    first attempt's progress stays in the answer next to the retry's.
    """
    if first is not None and limit_sec:
        lines = [RETRY_TIMEOUT_HEADER.format(total=first.seconds + limit_sec, first=first.seconds, retry=limit_sec)]
        earlier = first.progress and _progress_lines(
            first.progress, FIRST_ATTEMPT_LAST_TEXT_LABEL, FIRST_ATTEMPT_TOOLS_LABEL,
        )
        lines.extend(earlier or [FIRST_ATTEMPT_NO_PROGRESS])
        retry_labels = (RETRY_LAST_TEXT_LABEL, RETRY_TOOLS_LABEL)
    else:
        lines = [TIMEOUT_HEAD.format(limit=limit_sec) if limit_sec else TIMEOUT_HEAD_NO_LIMIT]
        retry_labels = (LAST_TEXT_LABEL, TOOLS_LABEL)
    lines.extend((progress and _progress_lines(progress, *retry_labels)) or [PROGRESS_NONE])
    if note:
        lines.append(note)
    return "\n".join(lines)
