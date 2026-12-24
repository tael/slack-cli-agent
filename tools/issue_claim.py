#!/usr/bin/env python3
"""Claim a GitHub issue for one session, even when sessions share a login.

    tools/issue_claim.py claim N
    tools/issue_claim.py release N --next "<next step>" [--force]

The holder is the first trusted claim comment since the last release. Exit 0: go ahead.
Exit 3: stop, the issue is not yours to take. Exit 2: could not tell, do not start.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from typing import Any

from owner_report import BOT_NAME, GH_REPO, TRUSTED, WIP_LABEL, Gh, gh_command

OK, UNKNOWN, STOP = 0, 2, 3
LOCAL_WORKER = "claude-code"
WORKERS = (BOT_NAME, LOCAL_WORKER)
ASSIGNEE_PREFIX = "assignee:"
SESSION_ENV = "SCA_CLAIM_SESSION_ID"
_SESSION_ID = re.compile(r"[A-Za-z0-9._-]{4,64}")
# Matched at the start of a comment only, so a quoted marker does not count.
_MARKER = re.compile(r"<!-- sca-(claim|release): ([A-Za-z0-9._-]{4,64}) -->")

Issue = tuple[str, set[str]]


class GhFailed(Exception):
    """A gh call exited non-zero. Carries its stderr only: the command line can hold a whole comment."""


def gh_or_fail(cmd: list[str]) -> str:
    try:
        return gh_command(cmd)
    except subprocess.CalledProcessError as exc:
        raise GhFailed(str(exc.stderr).strip()[-300:]) from None


def session_id(env: Mapping[str, str]) -> str:
    """The override, else the head of the engine's ID, the same length a PR owner line carries."""
    value = env.get(SESSION_ENV) or env.get("CLAUDE_CODE_SESSION_ID", "")[:8]
    return value if _SESSION_ID.fullmatch(value) else ""


def worker_name(env: Mapping[str, str]) -> str:
    """A bot turn carries BOT_PROFILE; a local Claude Code shell carries only CLAUDECODE."""
    name = env.get("BOT_PROFILE") or (LOCAL_WORKER if env.get("CLAUDECODE") else "")
    return name if name in WORKERS else ""


def read_issue(gh: Gh, number: int) -> Issue:
    data = json.loads(gh(["api", f"repos/{GH_REPO}/issues/{number}"]))
    return data["state"], {label["name"] for label in data["labels"]}


def holder(gh: Gh, number: int) -> str:
    path = f"repos/{GH_REPO}/issues/{number}/comments?per_page=100"
    pages: list[list[dict[str, Any]]] = json.loads(gh(["api", "--paginate", "--slurp", path]))
    held = ""
    for comment in (c for page in pages for c in page):
        found = _MARKER.match(comment["body"] or "")
        if not found or comment["author_association"] not in TRUSTED:
            continue
        kind, sid = found.groups()
        if kind == "claim":
            held = held or sid
        elif sid == held:
            held = ""
    return held


def post(gh: Gh, number: int, body: str) -> None:
    gh(["issue", "comment", str(number), "--repo", GH_REPO, "--body", body])


def ensure_label(gh: Gh, name: str, description: str) -> None:
    # Fails when the label is already there; one that is truly missing fails the edit that follows.
    with contextlib.suppress(GhFailed):
        gh(["label", "create", name, "--repo", GH_REPO, "--color", "FBCA04", "--description", description])


def stop(number: int, why: str) -> int:
    print(f"중단: 이슈 #{number} 작업을 시작하거나 넘겨받지 않는다. {why}")
    return STOP


def refusal(state: str, labels: set[str]) -> str:
    if state != "open":
        return "닫힌 이슈다."
    if "epic" in labels:
        return "epic 은 맡지 않는다."
    if "status:blocked" in labels:
        return "status:blocked 이슈다."
    return ""


def claim(gh: Gh, number: int, sid: str, worker: str) -> int:
    state, labels = read_issue(gh, number)
    if why := refusal(state, labels):
        return stop(number, why)
    held = holder(gh, number)
    if not held:
        if WIP_LABEL in labels:
            return stop(number, f"`{WIP_LABEL}` 라벨은 있는데 세션 표식이 없다. 확인 뒤 release --force 로 푼다.")
        post(gh, number, f"<!-- sca-claim: {sid} -->\n작업 시작: {worker}, 세션 `{sid}`")
        # Comments keep their arrival order, so reading again settles a race.
        held = holder(gh, number)
        if not held:
            raise ValueError("남긴 표식 댓글이 조회되지 않는다")
    if held != sid:
        return stop(number, f"세션 {held} 이 맡고 있다 (현재 세션 {sid}).")
    mine = ASSIGNEE_PREFIX + worker
    ensure_label(gh, WIP_LABEL, "한 세션이 지금 맡아 작업 중")
    ensure_label(gh, mine, "지금 맡은 작업 주체")
    drop = sorted(n for n in labels if n == "status:triage" or (n.startswith(ASSIGNEE_PREFIX) and n != mine))
    edit = ["issue", "edit", str(number), "--repo", GH_REPO, "--add-assignee", "@me"]
    edit += ["--add-label", f"{WIP_LABEL},{mine}"]
    gh(edit + (["--remove-label", ",".join(drop)] if drop else []))
    print(f"맡음: 이슈 #{number}, {worker} 세션 {sid}")
    return OK


def release(gh: Gh, number: int, sid: str, next_step: str, *, force: bool) -> int:
    state, labels = read_issue(gh, number)
    if state == "open" and not next_step:
        print('열린 이슈는 --next "<다음 할 일>" 이 있어야 해제한다', file=sys.stderr)
        return UNKNOWN
    held = holder(gh, number)
    if held and held != sid and not force:
        return stop(number, f"세션 {held} 의 것이다 (현재 세션 {sid}).")
    present = sorted(n for n in labels if n == WIP_LABEL or n.startswith(ASSIGNEE_PREFIX))
    if not held and not present:
        print(f"이슈 #{number} 는 맡은 세션이 없다")
        return OK
    if not held and not force:
        return stop(number, "라벨은 있는데 세션 표식이 없다. 확인 뒤 --force 를 붙인다.")
    # Labels go first: if the comment then fails, the marker still names the holder and a rerun finishes.
    if present:
        gh(["issue", "edit", str(number), "--repo", GH_REPO, "--remove-label", ",".join(present)])
    body = f"<!-- sca-release: {held or sid} -->\n작업 해제: 세션 `{held or sid}`"
    post(gh, number, f"{body}\n다음 할 일: {next_step}" if next_step else body)
    print(f"해제: 이슈 #{number}")
    return OK


def run(argv: list[str] | None, gh: Gh, env: Mapping[str, str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = ap.add_subparsers(dest="command", required=True)
    commands.add_parser("claim").add_argument("number", type=int)
    releasing = commands.add_parser("release")
    releasing.add_argument("number", type=int)
    releasing.add_argument("--next", dest="next_step", default="")
    releasing.add_argument("--force", action="store_true")
    args = ap.parse_args(argv)

    sid = session_id(env)
    if not sid:
        print(f"세션 ID 를 정할 수 없다. {SESSION_ENV} 에 4자에서 64자의 영문·숫자·._- 값을 준다", file=sys.stderr)
        return UNKNOWN
    worker = worker_name(env)
    if args.command == "claim" and not worker:
        print(f"작업 주체를 정할 수 없다. 허용 값: {', '.join(WORKERS)}", file=sys.stderr)
        return UNKNOWN
    try:
        if args.command == "claim":
            return claim(gh, args.number, sid, worker)
        return release(gh, args.number, sid, args.next_step.strip(), force=args.force)
    except subprocess.TimeoutExpired:
        print("확인 실패: 명령 시간 초과", file=sys.stderr)
    except (GhFailed, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"확인 실패: {exc}", file=sys.stderr)
    return UNKNOWN


if __name__ == "__main__":
    sys.exit(run(None, gh_or_fail, os.environ))
