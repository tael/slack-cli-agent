"""Plain-language patch notes for the commits an install update brings in.

The rule-based pass always runs first and is the result whenever the optional
model summary is off, slow, or fails validation. Nothing here may block or fail
a restart report: the caller treats every failure as "no notes".
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass

from ..guard.process_group import run_in_group
from .gitcheckout import GitRunner

log = logging.getLogger(__name__)

MAX_LINES = 5
MAX_SUBJECTS = 50
MODEL_TIMEOUT_SEC = 15.0
MODEL_NAME = "haiku"
#: Set to 0, false, off or no to skip the model summary.
MODEL_ENV = "SCA_PATCH_NOTES_MODEL"
MAX_LINE_CHARS = 60
INTERNAL_LINE = "내부 안정성을 다듬었어요"

_PREFIX = re.compile(r"^(?P<type>[A-Za-z]+)(?:\([^)]*\))?!?\s*:\s*")
_BRACKET_SCOPE = re.compile(r"^\[[^\]]*\]\s*")
_ISSUE_REF = re.compile(r"\s*\(?#\d+\)?")
_HANGUL = re.compile(r"[가-힣]")
_INTERNAL_TYPES = frozenset({"test", "tests", "chore", "ci", "docs", "doc", "refactor", "style", "build", "revert"})
# Identifiers, paths, hashes and call syntax that mean nothing to a reader.
_TECH_TOKEN = re.compile(r"`|\b[0-9a-f]{7,40}\b|\w/\w|\.[a-z]{1,4}\b|\w_\w|::|\w\(\)|\bsca-[a-z0-9]{2,4}\b")
_ENDINGS = (
    ("추가", "추가했어요"),
    ("수정", "고쳤어요"),
    ("개선", "개선했어요"),
    ("지원", "지원해요"),
    ("표시", "표시해요"),
    ("제거", "없앴어요"),
    ("방지", "막아요"),
    ("적용", "적용했어요"),
    ("보강", "보강했어요"),
    ("변경", "바꿨어요"),
)
_PROMPT = (
    "아래는 소프트웨어 업데이트에 포함된 커밋 제목입니다. 사용자가 체감하는 변화만 골라 "
    "쉬운 한국어 해요체 불릿 1~5줄로 요약하세요. 함수명, 파일 경로, 커밋 해시, 내부 "
    "리팩터링 용어는 쓰지 말고 무엇이 좋아졌는지만 쓰세요. 한 줄은 60자 이내, 각 줄은 "
    "'• ' 로 시작하고 다른 설명은 붙이지 마세요.\n\n"
)


@dataclass(frozen=True)
class _Item:
    text: str
    commits: int


def _is_off(value: str | None) -> bool:
    return (value or "").strip().lower() in {"0", "false", "off", "no"}


def _polish(text: str) -> str:
    text = text.rstrip(" .")
    for stem, ending in _ENDINGS:
        if text.endswith(stem):
            return text[: -len(stem)] + ending
    return text


def _classify(subject: str) -> str | None:
    """The user-facing line for a commit subject, or None for an internal change."""
    text = subject.strip()
    kind = ""
    match = _PREFIX.match(text)
    if match:
        kind = match.group("type").lower()
        text = text[match.end() :]
    text = _BRACKET_SCOPE.sub("", text)
    text = _ISSUE_REF.sub("", text).strip()
    if kind in _INTERNAL_TYPES or not text:
        return None
    if not _HANGUL.search(text) or _TECH_TOKEN.search(text):
        return None
    return _polish(text)


def rule_notes(subjects: list[str]) -> list[str]:
    """Up to MAX_LINES bullet lines from commit subjects, newest first."""
    items: list[_Item] = []
    seen: set[str] = set()
    internal = 0
    for subject in subjects:
        line = _classify(subject)
        if line is None:
            internal += 1
        elif line not in seen:
            seen.add(line)
            items.append(_Item(line, 1))
    if internal:
        items.append(_Item(INTERNAL_LINE, internal))
    if len(items) > MAX_LINES:
        hidden = sum(item.commits for item in items[MAX_LINES - 1 :])
        items = [*items[: MAX_LINES - 1], _Item(f"외 {hidden}건의 개선이 더 있어요", hidden)]
    return [item.text for item in items]


def _validated(output: str) -> list[str] | None:
    lines = [re.sub(r"^[\s•\-*·]+", "", raw).strip() for raw in output.splitlines()]
    lines = [line for line in lines if line]
    if not 1 <= len(lines) <= MAX_LINES:
        return None
    for line in lines:
        if len(line) > MAX_LINE_CHARS or not _HANGUL.search(line) or _TECH_TOKEN.search(line):
            return None
    return lines


def run_model(prompt: str, timeout: float) -> str:
    """Asks the light model; raises on a bad exit or a timeout."""
    exe = shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
    cmd = [
        exe,
        "-p",
        "--model",
        MODEL_NAME,
        "--tools",
        "",
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers":{}}',
        "--setting-sources",
        "",
    ]
    env = {**os.environ, "DISABLE_PROMPT_CACHING": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
    done = run_in_group(cmd, input_text=prompt, timeout=timeout, env=env)
    if done.returncode != 0:
        raise subprocess.SubprocessError(f"모델 호출 종료 코드 {done.returncode}")
    return done.stdout


def model_notes(subjects: list[str], call: Callable[[str, float], str] = run_model) -> list[str] | None:
    """The model's summary when it passes validation, else None."""
    prompt = _PROMPT + "\n".join(f"- {s}" for s in subjects)
    try:
        return _validated(call(prompt, MODEL_TIMEOUT_SEC))
    except Exception:  # any model failure falls back to the rule result
        log.exception("패치노트 모델 요약 실패, 규칙 결과를 쓴다")
        return None


def build_patch_notes(
    git: GitRunner,
    old: str,
    new: str,
    *,
    call: Callable[[str, float], str] = run_model,
    use_model: bool | None = None,
) -> list[str]:
    """Patch note lines for old..new; empty when git can't list the commits."""
    out = git(["log", "--no-merges", "--format=%s", "-n", str(MAX_SUBJECTS), f"{old}..{new}"])
    subjects = [line.strip() for line in (out or "").splitlines() if line.strip()]
    if not subjects:
        return []
    notes = rule_notes(subjects)
    if use_model is None:
        use_model = not _is_off(os.environ.get(MODEL_ENV))
    if use_model:
        summary = model_notes(subjects, call)
        if summary:
            return summary
    return notes
