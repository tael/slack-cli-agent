"""Shared lite fast-path module: verdict re-check, promotion rules, shadow log and stats.

Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from slack_cli_agent.guard import lite_change
from slack_cli_agent.storage.atomic_file import write_text_atomic

LITE_OPEN_ENV = "SCA_LITE_OPEN"
LITE_TOOL_LIMIT = 2
LITE_ELAPSED_LIMIT_SEC = 60
#: A lite verdict matched when the turn really made at most this many tool calls.
SHADOW_MATCH_TOOLS = 3
SHADOW_THRESHOLD = 0.9
SHADOW_MIN_N = 30
STATE_DIR_ENV = "SCA_LITE_STATE_DIR"
COUNT_KINDS = ("tool", "worker", "write", "edit")

#: Any of these in the request demotes a lite verdict to branch, whatever the model said.
FORBIDDEN_WORDS = ("원인", "RCA", "설계", "구현", "PR", "배포", "결제", "삭제", "발송")
#: Latin words match on a word boundary so "prestart" and "pre-push" do not hit "PR".
_FORBIDDEN = re.compile(
    "|".join(
        rf"(?<![A-Za-z0-9_]){re.escape(w)}(?![A-Za-z0-9_])" if w.isascii() else re.escape(w) for w in FORBIDDEN_WORDS
    ),
    re.IGNORECASE,
)
#: A numbered ask: "1." "2)" "(3)" at a line start or after a space.
_NUMBERED = re.compile(r"(?:^|\s)\(?(\d{1,2})[.)]\s", re.MULTILINE)


def lite_open(env: Mapping[str, str] | None = None) -> bool:
    """Open gate: True only when the env var is "1"."""
    source = env if env is not None else os.environ
    return str(source.get(LITE_OPEN_ENV, "")).strip() == "1"


def path_open(plan: Mapping[str, Any] | None, env: Mapping[str, str] | None = None) -> bool:
    """The lite path runs for this plan: the gate is open, or the plan is an allowlisted change."""
    return lite_open(env) or lite_change.change_target(plan, env) is not None


def tool_limit(change: bool = False) -> int:
    return lite_change.CHANGE_TOOL_LIMIT if change else LITE_TOOL_LIMIT


def is_lite(plan: Mapping[str, Any] | None) -> bool:
    return isinstance(plan, Mapping) and plan.get("type") == "lite" and not plan.get("lite_promoted")


def should_promote(
    tool_count: int, worker_count: int, repo_write: bool, elapsed_sec: float, change: bool = False,
) -> str | None:
    """The promotion reason, or None.

    tool_count includes the call about to run (count before the call + 1), so the
    third tool call arrives as 3 and promotes. worker_count follows the same rule:
    the second worker call promotes. A change turn has the wider limits of lite_change and
    does not promote on worker calls: plan_scope_guard allows one worker and denies the rest.
    """
    limit = tool_limit(change)
    seconds = lite_change.CHANGE_ELAPSED_LIMIT_SEC if change else LITE_ELAPSED_LIMIT_SEC
    if tool_count > limit:
        return f"도구 {tool_count}회째 호출"
    if worker_count >= 2 and not change:
        return f"작업자 {worker_count}번째 호출"
    if repo_write:
        return "저장소 쓰기"
    if elapsed_sec > seconds:
        return f"경과 {seconds}초 초과"
    return None


def promote(plan: Mapping[str, Any], reason: str) -> dict[str, Any]:
    """A new plan with lite released: type branch, status pending so the planner runs again."""
    return {**plan, "type": "branch", "status": "pending", "lite_promoted": reason}


def keep_promoted(record: dict[str, Any], reason: Any) -> None:
    """A re-plan after promotion stays a branch plan: lite would be promoted again by the turn's old counts."""
    record["lite_promoted"] = reason
    if record.get("type") == "lite":
        record["type"] = "branch"
    record.pop("change", None)


def plan_file(transcript_path: str) -> Path:
    """The plan state file; same place as guard/plan_start.plan_path."""
    return Path(transcript_path + ".plan.json")


def promote_state(transcript_path: str, reason: str) -> dict[str, Any] | None:
    """Rewrite the plan state file as promoted; None when it is missing or not lite."""
    path = plan_file(transcript_path)
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not is_lite(plan):
        return None
    promoted = promote(plan, reason)
    _write_json(path, promoted)
    return promoted


def _write_json(path: Path, value: Mapping[str, Any]) -> None:
    write_text_atomic(path, json.dumps(value, ensure_ascii=False))


#: The head line of a conversation message, "[time speaker -> called]" (slack/transcript.transcript_head).
_MESSAGE_HEAD = re.compile(r"^\[[^\]\n]* -> [^\]\n]*\]\s*$", re.MULTILINE)


def current_request(prompt: str) -> str:
    """The text after the last message head, i.e. the current utterance without
    the channel history before it. The whole prompt when there is no head."""
    heads = list(_MESSAGE_HEAD.finditer(prompt))
    return prompt[heads[-1].end() :].strip() if heads else prompt


def forbidden_reason(request: str) -> str:
    """Why lite is barred for this request, or an empty string."""
    if match := _FORBIDDEN.search(request or ""):
        return f"금지어:{match.group(0)}"
    if len({m.group(1) for m in _NUMBERED.finditer(request or "")}) >= 2:
        return "번호 요구 2개 이상"
    return ""


def settle_type(
    plan: dict[str, Any], record: dict[str, Any], request: str, env: Mapping[str, str] | None = None,
) -> None:
    """Re-check the model's lite verdict and fit it to the gate; edits plan["type"] in place.

    A forbidden word or numbered asks demote it to branch. While the gate is closed the
    verdict is only recorded (lite_shadow) and the real path runs as branch.
    """
    lite_change.settle(plan, record, env, request)
    if plan.get("type") != "lite":
        return
    if reason := forbidden_reason(request):
        plan["type"] = "branch"
        plan.pop("change", None)
        record["lite_demoted"] = reason
        return
    if not path_open(plan, env):
        plan["type"] = "branch"
        record["lite_shadow"] = True


def state_dir() -> Path:
    override = os.environ.get(STATE_DIR_ENV)
    return Path(override) if override else Path.home() / ".shinji" / "state"


def shadow_path() -> Path:
    return state_dir() / "lite-shadow.jsonl"


def _rows(path: Path) -> list[dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def shadow_record(
    turn_id: str, lite_judged: bool, tool_count: int, elapsed_sec: float, path: Path | None = None,
) -> bool:
    """Append one turn's shadow row; False without writing when the turn_id is already there."""
    return _append_row(turn_id, (lite_judged, False), tool_count, elapsed_sec, path)


def opened_record(turn_id: str, tool_count: int, elapsed_sec: float, path: Path | None = None) -> bool:
    """Same as shadow_record for a lite turn that ran on the open path."""
    return _append_row(turn_id, (True, True), tool_count, elapsed_sec, path)


def _append_row(
    turn_id: str, flags: tuple[bool, bool], tool_count: int, elapsed_sec: float, path: Path | None,
) -> bool:
    lite_judged, opened = flags
    target = path or shadow_path()
    if any(row.get("turn_id") == turn_id for row in _rows(target)):
        return False
    row = {
        "t": time.time(), "turn_id": turn_id, "lite": bool(lite_judged),
        "tools": int(tool_count), "elapsed_sec": round(float(elapsed_sec), 1),
        "opened": bool(opened),
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return True


def shadow_stats(path: Path | None = None, days: float | None = None) -> dict[str, Any]:
    """Denominator: lite verdicts. Matched: those with at most SHADOW_MATCH_TOOLS real tool calls."""
    cutoff = time.time() - days * 86400 if days is not None else 0.0
    lite = [r for r in _rows(path or shadow_path()) if r.get("lite") and float(r.get("t") or 0) >= cutoff]
    matched = sum(1 for r in lite if int(r.get("tools") or 0) <= SHADOW_MATCH_TOOLS)
    return {
        "n_lite": len(lite), "matched": matched, "rate": matched / len(lite) if lite else 0.0,
        "elapsed_p50": _p50(lite),
        "elapsed_p50_opened": _p50([r for r in lite if r.get("opened")]),
        "elapsed_p50_shadow": _p50([r for r in lite if not r.get("opened")]),
    }


def _p50(rows: list[dict[str, Any]]) -> float | None:
    elapsed = [float(r["elapsed_sec"]) for r in rows if isinstance(r.get("elapsed_sec"), (int, float))]
    return statistics.median(elapsed) if elapsed else None


def ready_to_open(stats: Mapping[str, Any], threshold: float = SHADOW_THRESHOLD, min_n: int = SHADOW_MIN_N) -> bool:
    return int(stats.get("n_lite") or 0) >= min_n and float(stats.get("rate") or 0.0) >= threshold


def count_path(turn_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", turn_id or "noturn")
    return state_dir() / f"lite-count-{safe}.json"


def read_count(turn_id: str) -> dict[str, int]:
    try:
        data = json.loads(count_path(turn_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data = data if isinstance(data, dict) else {}
    return {kind: int(data.get(kind) or 0) for kind in COUNT_KINDS}


def bump_count(turn_id: str, kind: str) -> int:
    """Add 1 to the kind and return the new value. No lock: PreToolUse calls run one at a time."""
    if kind not in COUNT_KINDS:
        raise ValueError(f"알 수 없는 횟수 종류: {kind}")
    counts = read_count(turn_id)
    counts[kind] += 1
    path = count_path(turn_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_json(path, counts)
    return counts[kind]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m slack_cli_agent.guard.lite")
    sub = parser.add_subparsers(dest="cmd", required=True)
    stats_cmd = sub.add_parser("stats")
    stats_cmd.add_argument("--days", type=float, default=None)
    stats_cmd.add_argument("--path", type=Path, default=None)
    args = parser.parse_args(argv)
    result = shadow_stats(args.path, args.days)
    p50 = result["elapsed_p50"]
    print(f"n={result['n_lite']}")
    print(f"matched={result['matched']}")
    print(f"rate={result['rate']:.3f}")
    print(f"elapsed_p50={'-' if p50 is None else f'{p50:.1f}'}")
    for name in ("opened", "shadow"):
        value = result[f"elapsed_p50_{name}"]
        print(f"elapsed_p50_{name}={'-' if value is None else f'{value:.1f}'}")
    print(f"ready={ready_to_open(result)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
