"""Signals for tools/improvement_rank.py beyond the guard log and slow turns.

    skill_unused     a skill's script run in a session that had not opened the skill
    tool_error       tool calls in session transcripts that failed without doing anything
    user_correction  owner messages that correct the bot, labelled by tools/criteria-eval.py
    missing_eta_on_start, eta_missed, stale_start, activity_report, unverified_handover, handed_over
                     working rules a turn broke (turn_conduct.py)
    answer_caveat    unfounded cautions in posted answers (answer_caveats.py) and failed answer_eval.py runs

Events carry cause codes and times only; no transcript or message text leaves this module.
"""

from __future__ import annotations

import importlib
import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from answer_caveats import posted_findings
from guard_fire_tally import parse_time, read_jsonl
from turn_conduct import turns

from slack_cli_agent.guard.hookkit import strip_heredocs

LABELS = Path("criteria_eval") / "correction-labels.jsonl"
ANSWER_EVAL = Path("answer_eval") / "results.jsonl"
CORRECTION_MODEL = "sonnet"
_KIND_CODES = {"멈춤·넘김": "stopped", "지시 오해": "misunderstood", "검증 없는 보고": "unverified", "기타": "other"}

_SKILL_DIR = r"skills/(?:plugin/skills|installed)/"
#: The script has to be what runs: at the start of a command, after an interpreter or in an assignment.
_SKILL_RUN = re.compile(
    r"(?:^|[;&|(]\s*|\b(?:python3?(?:\s+-\w+)*|bash|sh|zsh|node)\s+|\b\w+=)[\"']?[^\s\"';|&]*?"
    + _SKILL_DIR + r"([^/\s\"']+)/([^\s\"';|&]+\.(?:py|sh|mjs|js))\b",
    re.MULTILINE,
)
_SKILL_NAMED = re.compile(_SKILL_DIR + r"([^/\s\"']+)")

#: Each pattern is anchored at the head of the result, so output that merely quotes the text does not count.
_WASTED = (
    ("unknown_tool", re.compile(r"<tool_use_error>Error: No such tool available")),
    ("invalid_call", re.compile(
        r"<tool_use_error>(?:InputValidationError|String to replace not found|File has not been read|Found \d+ )")),
    ("missing_path", re.compile(r"(?:<tool_use_error>)?(?:File|Path|Directory) does not exist")),
    ("timeout", re.compile(r"(?:Exit code \d+\s+)?Command timed out after ((?:\d+[hms]\s*)+)")),
    ("command_not_found", re.compile(r"Exit code 127\b")),
    ("shell_syntax", re.compile(
        r"Exit code \d+\s+\(eval\):\d+: (?:no matches found|unmatched|parse error|defining function)")),
)


@dataclass(frozen=True)
class Event:
    cause: str
    at: float
    #: Seconds lost; None means one model round trip.
    cost: float | None


def _blocks(path: Path) -> Iterator[tuple[float, Mapping[str, Any]]]:
    """The tool calls and tool results of one transcript, with their times."""
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if '"tool_use' not in line:
                continue
            try:
                row = json.loads(line)
                content = row["message"]["content"]
                at = parse_time(row.get("timestamp"))
            except (ValueError, KeyError, TypeError):
                continue
            if at is None or not isinstance(content, list):
                continue
            yield from ((at, block) for block in content if isinstance(block, dict))


def _result_text(content: object) -> str:
    if isinstance(content, list):
        return "\n".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    return str(content or "")


def wasted_call(text: str) -> tuple[str, float | None] | None:
    """The kind of a failed call that did nothing, with the seconds it waited when the message says so."""
    for kind, pattern in _WASTED:
        if found := pattern.match(text):
            if kind != "timeout":
                return kind, None
            units = {"h": 3600, "m": 60, "s": 1}
            return kind, float(sum(int(n) * units[u] for n, u in re.findall(r"(\d+)([hms])", found[1])))
    return None


def _session_prompt(state: Path, session: str) -> str:
    """The system prompt the session opened with, or empty when no manifest was kept."""
    try:
        data = json.loads((state / "system-prompts" / f"{session}.json").read_text(encoding="utf-8"))
        return str(data.get("system_prompt") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def _session_events(files: list[Path], seen: set[str], prompt: str = "") -> Iterator[Event]:
    """Events of one session; `seen` drops calls a resumed session copied from an earlier file.

    A script the session's prompt already spells out is not a skipped read of the skill.
    """
    opened: dict[str, float] = {}
    ran: dict[str, float] = {}
    for path in files:
        for at, block in _blocks(path):
            if block.get("type") == "tool_result" and block.get("is_error"):
                key = f"result:{block.get('tool_use_id')}"
                found = wasted_call(_result_text(block.get("content")))
                if found and key not in seen:
                    seen.add(key)
                    yield Event(f"tool_error/{found[0]}", at, found[1])
            elif block.get("type") == "tool_use":
                given = block.get("input") or {}
                text = str(given.get("command") or given.get("file_path") or "")
                names = []
                if block.get("name") == "Skill":
                    names = [str(given.get("skill") or "").rsplit(":", 1)[-1]]
                elif "SKILL.md" in text:
                    names = _SKILL_NAMED.findall(text)
                for name in names:
                    opened[name] = min(at, opened.get(name, at))
                if block.get("name") == "Bash" and f"call:{block.get('id')}" not in seen:
                    seen.add(f"call:{block.get('id')}")
                    #: A path written into a file through a heredoc is not a run.
                    for name, script in _SKILL_RUN.findall(strip_heredocs(text)):
                        if prompt and f"{name}/{script}" in prompt:
                            continue
                        ran[name] = min(at, ran.get(name, at))
    #: One event per skill and session: the first run is the one that skipped the instructions.
    yield from (
        Event("skill_unused/script_run", at, None) for name, at in ran.items() if at < opened.get(name, at + 1))


def transcript_events(state: Path, projects: Path, since: float) -> list[Event]:
    """Signals from the transcripts of the bot sessions that had a request turn after `since`."""
    audit = state / "audit.jsonl"
    sessions = {
        str(row["session_id"]) for row in (read_jsonl(audit) if audit.is_file() else ())
        if row.get("kind") == "request" and row.get("session_id") and (parse_time(row.get("at")) or 0) > since
    }
    files: dict[str, list[Path]] = {}
    for pattern, depth in (("*/*.jsonl", 0), ("*/*/subagents/**/*.jsonl", 1)):
        for path in sorted(projects.glob(pattern)):
            session = path.relative_to(projects).parts[1] if depth else path.stem
            if session in sessions:
                files.setdefault(session, []).append(path)
    seen: set[str] = set()
    return [
        e for session in sorted(files)
        for e in _session_events(files[session], seen, _session_prompt(state, session)) if e.at > since]


def correction_events(state: Path) -> list[Event]:
    """Stored labels; the latest label of a message counts. A correction costs the turn it asked for."""
    path = state / LABELS
    latest = {str(row.get("key")): row for row in (read_jsonl(path) if path.is_file() else ())}
    return [
        Event(f"user_correction/{_KIND_CODES[row['label']]}", float(row["at"]), float(row.get("elapsed") or 0) or None)
        for row in latest.values() if row.get("label") in _KIND_CODES
    ]


def caveat_events(state: Path, since: float) -> list[Event]:
    """One event per posted caution, and one per evaluation the current instructions failed."""
    path = state / ANSWER_EVAL
    failed = [r for r in (read_jsonl(path) if path.is_file() else ()) if r.get("status") == "failed"]
    return [
        *(Event(f"answer_caveat/{f.code}", f.at, None) for f in posted_findings(state, since)),
        *(Event("answer_caveat/eval_failed", float(r["at"]), None) for r in failed),
    ]


def conduct_events(state: Path, projects: Path, since: float) -> list[Event]:
    """One event per working rule a posted turn broke."""
    return [Event(f"{code}/turn", turn.at, None) for turn in turns(state, projects, since) for code in turn.broken]


def label_corrections(state: Path, since: float) -> int:
    """Labels the owner messages after `since` that have no label of the current judge version yet."""
    criteria = importlib.import_module("criteria-eval")
    audit = state / "audit.jsonl"
    if not audit.is_file():
        return 0
    rows = criteria.request_rows(audit)
    try:
        owner = criteria.owner_id(state.name.lstrip("."))
    except (OSError, KeyError, ValueError) as exc:
        print(f"owner corrections skipped: no owner id ({type(exc).__name__})")
        return 0
    version = criteria.judge_version(CORRECTION_MODEL)
    path = state / LABELS
    done = {row.get("key") for row in (read_jsonl(path) if path.is_file() else ()) if row.get("version") == version}
    turns = {f"{row.get('channel')}/{row.get('message_ts')}": row for row in rows}
    wanted = [
        message for message in criteria.owner_messages(rows, owner)
        if message.key not in done and float(turns[message.key]["at"]) > since
    ]
    if not wanted:
        return 0
    labels = criteria.classify(wanted, CORRECTION_MODEL, 6)
    found = [
        {"key": m.key, "at": float(turns[m.key]["at"]), "elapsed": turns[m.key].get("elapsed"),
         "version": version, "label": labels[m.key]}
        for m in wanted if labels[m.key] != criteria.FAILED
    ]
    path.parent.mkdir(exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.writelines(json.dumps(row, ensure_ascii=False) + "\n" for row in found)
    return len(found)
