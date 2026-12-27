"""Tool-start hook: appends the name of the tool about to run to a log file.

Runs inside the engine's own subprocess, once per tool call, not in the
bot process. The bot only reads the file it writes (ProgressLogReader),
so the two sides share nothing but the path and the one-line format:

    {"tool": "Read"}

A call whose input says more than the tool name also carries "label", a line
built here from a closed vocabulary (action_label).

Standalone and import-free beyond the standard library on purpose — it is
invoked as ``<python> <this file> <log path>``, so anything it imported
from the package would have to be importable from the engine's own
environment, which is a deliberately minimal allowlist (engine/environment.py).

Never fails the tool call. A hook returning nonzero is reported to the
engine as a hook error and shows up in the answer, so every failure path
here ends in exit 0 — progress display is cosmetic and must not change
what the engine does.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

#: Absolute path to this file, for the engine adapter that builds the
#: hook command. Taken from __file__ rather than assembled from the
#: package layout so moving the module can't leave a stale path behind.
HOOK_SCRIPT = Path(__file__).resolve()


#: Program and subcommand of a shell command to its label; the longest match wins. The label is
#: all that is shown, so no argument, path or secret of the command reaches the thread.
COMMAND_LABELS = {
    "git": "git 작업 중", "git status": "git 상태 확인 중",
    "git show": "커밋 내용 확인 중", "git commit": "변경 커밋 중", "git push": "브랜치 푸시 중",
    "git fetch": "원격 저장소 받아오는 중", "git diff": "코드 변경분 확인 중", "git log": "커밋 이력 확인 중",
    "git worktree": "작업 폴더 준비 중",
    "gh": "GitHub 작업 중", "gh pr": "GitHub PR 작업 중", "gh pr view": "GitHub PR 확인 중",
    "gh pr list": "GitHub PR 목록 확인 중", "gh pr diff": "GitHub PR 변경분 확인 중",
    "gh pr create": "GitHub PR 올리는 중",
    "gh pr merge": "GitHub PR 머지 요청 중", "gh pr checks": "PR 검사 결과 확인 중",
    "gh issue": "GitHub 이슈 작업 중", "gh issue view": "GitHub 이슈 확인 중",
    "gh issue list": "GitHub 이슈 목록 확인 중", "gh issue create": "GitHub 이슈 등록 중",
    "gh run": "CI 실행 기록 확인 중",
    "pytest": "테스트 실행 중", "ruff": "코드 규칙 검사 중", "mypy": "타입 검사 중",
    "npm": "npm 작업 실행 중", "npm test": "테스트 실행 중", "npm run build": "빌드 실행 중",
    "grep": "내용 검색 중", "rg": "내용 검색 중", "find": "파일 찾는 중", "ls": "파일 목록 확인 중",
    "cat": "파일 읽는 중", "sed": "파일 내용 처리 중", "head": "파일 읽는 중", "tail": "파일 읽는 중",
    "jq": "데이터 확인 중", "sqlite3": "DB 조회 중", "curl": "웹 요청 보내는 중",
    "python": "스크립트 실행 중", "python3": "스크립트 실행 중", "node": "스크립트 실행 중",
}
_PYTHON_MODULE_RE = re.compile(r"^(?:\S*/)?python[\d.]*\s+-m\s+(?=\S)")
_WRAPPER_RE = re.compile(r"^(?:[A-Za-z_]\w*=[^\s\"'$`]*\s+|(?:uv run|nohup|time|command)\s+(?:--?[\w-]+\s+)*)")
_SETUP_RE = re.compile(r"^(?:cd|export|set|source|mkdir|echo|sleep)\b")
_NUMBER_RE = re.compile(r"^(?:view|checks|merge|diff|comment|close|edit)\s+(\d{1,7})(?=\s|$)")
#: File types whose bare name is shown. Notes, data and settings files are left out because their
#: names can tell what a private record is about.
_SHOWN_FILE_RE = re.compile(r"^[A-Za-z0-9][\w.-]{0,59}\.(?:py|ts|tsx|js|jsx|css|html|sh|go|rs|java|kt|sql)$")
_FILE_ACTIONS = {"Read": "읽는 중", "Edit": "고치는 중", "Write": "쓰는 중"}


def _command_label(command: str) -> str:
    """The label of the first command that is not mere setup, or ""."""
    for part in re.split(r"&&|\|\||[;\n|]", command[:2000]):
        words = part.strip()
        while (match := _WRAPPER_RE.match(words)) is not None:
            words = words[match.end():]
        words = _PYTHON_MODULE_RE.sub("", words)
        if not words or _SETUP_RE.match(words):
            continue
        tokens = words.split()
        tokens[0] = tokens[0].rsplit("/", 1)[-1]
        for size in (3, 2, 1):
            label = COMMAND_LABELS.get(" ".join(tokens[:size]))
            if label is None:
                continue
            number = _NUMBER_RE.match(" ".join(tokens[2:])) if tokens[0] == "gh" else None
            if number is not None and tokens[1] in ("pr", "issue"):
                kind = "PR" if tokens[1] == "pr" else "이슈"
                return label.replace(kind, f"{kind} #{number[1]}", 1)
            return label
        return ""
    return ""


def action_label(tool_name: str, tool_input: object) -> str:
    """What the call acts on and does, or "" when the tool name says as much."""
    if not isinstance(tool_input, dict):
        return ""
    if tool_name == "Bash":
        return _command_label(str(tool_input.get("command") or ""))
    if tool_name in _FILE_ACTIONS:
        name = str(tool_input.get("file_path") or "").rsplit("/", 1)[-1]
        return f"{name} {_FILE_ACTIONS[tool_name]}" if _SHOWN_FILE_RE.match(name) else ""
    return ""


def append_tool(log_path: Path, tool_name: str) -> None:
    """Appends one tool name in the format ProgressLogReader expects.

    Also called in-process by EngineRunner for engines that stream their own
    events (engine/stream.py), so the two writers share one format definition.
    Silent on any write failure -- progress display is cosmetic.
    """
    if not tool_name:
        return
    try:
        # Append mode with one write call per line: several tool calls can
        # overlap when the engine runs them in parallel, and a read-modify-write
        # would lose lines.
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"tool": tool_name}, ensure_ascii=False) + "\n")
    except OSError:
        return


def step_label(transcript_path: str) -> str:
    """Label like "2/5 <step title>" for the step ledger's running step (guard/plan_steps
    ``<transcript>.plan.steps.json``), else "".
    """
    if not transcript_path:
        return ""
    try:
        ledger = json.loads(Path(transcript_path + ".plan.steps.json").read_text(encoding="utf-8"))
        steps = [s for s in ledger.get("steps") or [] if isinstance(s, dict)]
    except (OSError, ValueError, AttributeError):
        return ""
    if ledger.get("status") != "active":
        return ""
    for step in steps:
        if step.get("status") == "running":
            return f"{step.get('n')}/{len(steps)} {step.get('do', '')}"[:120]
    return ""


def worker_fields(data: dict[str, Any]) -> dict[str, str]:
    """agent_id, agent_type and description of the subagent that made the call.

    Empty for a main-session call, which carries no agent_id. The description
    comes from the subagent's meta.json beside the session transcript.
    """
    agent_id = str(data.get("agent_id") or "")
    if not agent_id:
        return {}
    fields = {"agent_id": agent_id}
    agent_type = str(data.get("agent_type") or "")
    description = ""
    transcript = str(data.get("transcript_path") or "")
    if transcript.endswith(".jsonl"):
        name = f"agent-{agent_id.removeprefix('agent-')}.meta.json"
        meta_path = Path(transcript[: -len(".jsonl")]) / "subagents" / name
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            agent_type = agent_type or str(meta.get("agentType") or "")
            description = str(meta.get("description") or "")
        except (OSError, ValueError, AttributeError):
            pass
    if agent_type:
        fields["agent_type"] = agent_type
    if description:
        fields["description"] = description
    return fields


def record(log_path: Path, payload: str) -> None:
    """Appends one tool name from a hook payload, with the running step's
    label when a step ledger has one, the call's own label, and the worker
    fields when a subagent made the call. Silent on anything unreadable."""
    try:
        data = json.loads(payload or "{}")
        tool_name = data.get("tool_name") or ""
        step = step_label(str(data.get("transcript_path") or ""))
        worker = worker_fields(data)
        label = action_label(str(tool_name), data.get("tool_input"))
    except (json.JSONDecodeError, AttributeError, TypeError):
        return
    if not tool_name:
        return
    if not step and not worker and not label:
        append_tool(log_path, tool_name)
        return
    entry = {"tool": tool_name, **({"step": step} if step else {}), **({"label": label} if label else {}), **worker}
    try:
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        return


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        return 0
    try:
        record(Path(argv[1]), sys.stdin.read())
    except Exception:  # noqa: BLE001 - see module docstring: never fail the tool call
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
