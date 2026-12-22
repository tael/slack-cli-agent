"""Narrows the lookup-failure re-query to the items the question asked about.

The `gave_up` phrase also matches side remarks the model added on its own, and a
rewrite that chases those costs another worker round. Whether a line reports an
asked item is a matter of meaning, so a small model call decides it. Any failure
keeps the finding as it was.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace

from slack_cli_agent.guard import review_rules as rules
from slack_cli_agent.guard.finish_checks import _QUOTED, _TAG_LINE, Turn, _current_request
from slack_cli_agent.guard.finish_review import (
    JUDGE_TIMEOUT,
    VERIFY_NESTED_ENV,
    Finding,
    _run_killable,
    guidance_for,
)
from slack_cli_agent.guard.plan_start import ONE_SHOT_JUDGE_ENV

RULE = "gave_up"
ASKED_DEFAULT_MODEL = "haiku"
_LINE_CHARS = 200
_PROMPT = (
    "[질문] 은 사용자가 봇에게 보낸 요청이고, [문장] 은 봇의 답에서 어떤 값을 확인하지 못했다고 쓴 문장이다.\n"
    "문장마다 확인하지 못했다는 그 값이 [질문] 이 알려 달라고 한 항목인지 본다. 질문의 낱말이 문장에 있다는 "
    "것만으로는 항목이 아니다. 봇이 스스로 덧붙인 주변 정보(질문하지 않은 효과 측정, 후속 동작 기록, 원인, "
    "교차 확인)는 항목이 아니다. 질문만으로 가릴 수 없으면 항목으로 본다.\n"
    'JSON 한 개만 답한다. 형식 {"asked": [항목인 문장의 번호]}. 없으면 빈 배열.\n\n'
)


def unverified_lines(turn: Turn) -> list[str]:
    """Answer lines carrying the lookup-failure phrase, quotes and tag lines left out."""
    return [
        line.strip()
        for line in turn.answer.splitlines()
        if not _TAG_LINE.match(line) and rules.GAVE_UP_RE.search(_QUOTED.sub("", line))
    ]


class AskedJudge:
    """Which of the lines report an item the request asked for, from a nested
    tool-less claude call. None on any failure, with the reason in `status`."""

    def __init__(
        self,
        *,
        model: str = ASKED_DEFAULT_MODEL,
        timeout: float = JUDGE_TIMEOUT,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        executable: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.model = model
        self.timeout = timeout
        self._runner = runner or _run_killable
        self._executable = executable
        self._env = dict(os.environ if env is None else env)
        self.status = "not_run"
        self.elapsed: float | None = None

    def __call__(self, request: str, lines: Sequence[str]) -> list[str] | None:
        if self._env.get(VERIFY_NESTED_ENV):
            self.status = "skip_nested"
            return None
        exe = self._executable or shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
        listed = "\n".join(f"{n}. {line[:_LINE_CHARS]}" for n, line in enumerate(lines, 1))
        started = time.monotonic()
        try:
            proc = self._runner(
                [exe, "-p", "--model", self.model, "--tools", "", "--strict-mcp-config",
                 "--mcp-config", '{"mcpServers":{}}', "--setting-sources", ""],
                input=f"{_PROMPT}[질문]\n{request}\n\n[문장]\n{listed}",
                capture_output=True, text=True, timeout=self.timeout,
                env={**self._env, **ONE_SHOT_JUDGE_ENV, VERIFY_NESTED_ENV: "1"},
            )
        except (OSError, subprocess.SubprocessError) as exc:
            self.status = "error:" + type(exc).__name__
            return None
        finally:
            self.elapsed = round(time.monotonic() - started, 1)
        out = proc.stdout or ""
        try:
            numbers = json.loads(out[out.find("{") : out.rfind("}") + 1])["asked"]
            if not isinstance(numbers, list) or not all(isinstance(n, int) for n in numbers):
                raise TypeError("asked")
        except (ValueError, KeyError, TypeError):
            self.status = "error:bad_json"
            return None
        self.status = "ok"
        return [line for n, line in enumerate(lines, 1) if n in numbers]


def narrow(findings: Sequence[Finding], asked: Sequence[str] | None) -> list[Finding]:
    """The findings with the re-query limited to the `asked` lines: dropped when
    none was asked, unchanged when the judge gave no verdict (None)."""
    if asked is None:
        return list(findings)
    hit = " | ".join(line[:_LINE_CHARS] for line in asked)
    return [
        f if f.name != RULE else replace(f, detail=hit, guidance=guidance_for(RULE, hit))
        for f in findings
        if f.name != RULE or asked
    ]


def judge_turn(judge: Callable[[str, Sequence[str]], list[str] | None], turn: Turn) -> list[str] | None:
    lines = unverified_lines(turn)
    return judge(_current_request(turn.user_prompt), lines) if lines else None
