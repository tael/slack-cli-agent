#!/usr/bin/env python3
"""Claim a GitHub issue for one session, even when sessions share a login.

    tools/issue_claim.py claim N [--lease] [--stalled]
    tools/issue_claim.py renew N
    tools/issue_claim.py check N
    tools/issue_claim.py release N --next "<next step>" [--force]

The holder is the first trusted claim comment since the last release. A bot claim is always a
lease. A lease claim left unrenewed expires, and the first takeover naming its comment becomes the holder.
Exit 0: go ahead. Exit 3: stop, the issue is not yours. Exit 2: could not tell, do not go on.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

from owner_report import GH_REPO, TRUSTED, WIP_LABEL, Gh, gh_command

OK, UNKNOWN, STOP = 0, 2, 3
LOCAL_WORKER = "claude-code"
_WORKER = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
ASSIGNEE_PREFIX = "assignee:"
SESSION_ENV = "SCA_CLAIM_SESSION_ID"
HOST_PREFIX = "host:"
# An alias, never the real hostname: the repository is public.
HOST_ENV = "SCA_HOST_ALIAS"
LEASE_TTL = timedelta(minutes=30)
_HOST_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,31}")
_SESSION_ID = re.compile(r"[A-Za-z0-9._-]{4,64}")
# Matched at the start of a comment only, so a quoted marker does not count.
_MARKER = re.compile(r"<!-- sca-(claim|release): ([A-Za-z0-9._-]{4,64}) -->")
# Second line of a claim comment.
_LEASE = re.compile(r"<!-- sca-lease: (on|off)(?: takeover=([0-9]+))? -->")
_HEARTBEAT = "갱신 표식: "

Issue = tuple[str, set[str]]


@dataclass(frozen=True)
class Claim:
    """The claim comment that holds an issue now."""

    sid: str
    comment_id: int
    lease: bool
    takeover: int | None
    body: str


@dataclass(frozen=True)
class Claimant:
    sid: str
    worker: str
    host: str
    lease: bool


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
    return name if _WORKER.fullmatch(name) else ""


def read_issue(gh: Gh, number: int) -> Issue:
    data = json.loads(gh(["api", f"repos/{GH_REPO}/issues/{number}"]))
    return data["state"], {label["name"] for label in data["labels"]}


def lease_marker(*, lease: bool, takeover: int | None) -> str:
    """Empty for a plain claim, which stays a single marker line."""
    if takeover is None:
        return "<!-- sca-lease: on -->" if lease else ""
    return f"<!-- sca-lease: {'on' if lease else 'off'} takeover={takeover} -->"


def parse_claim(sid: str, comment_id: int, body: str) -> Claim:
    lines = body.splitlines()
    found = _LEASE.fullmatch(lines[1].strip()) if len(lines) > 1 else None
    mode, target = found.groups() if found else ("off", None)
    return Claim(sid, comment_id, mode == "on", int(target) if target else None, body)


def holder(gh: Gh, number: int) -> Claim | None:
    path = f"repos/{GH_REPO}/issues/{number}/comments?per_page=100"
    pages: list[list[dict[str, Any]]] = json.loads(gh(["api", "--paginate", "--slurp", path]))
    held: Claim | None = None
    for comment in (c for page in pages for c in page):
        found = _MARKER.match(comment["body"] or "")
        if not found or comment["author_association"] not in TRUSTED:
            continue
        kind, sid = found.groups()
        if kind == "release":
            if held and held.sid == sid:
                held = None
            continue
        claim_ = parse_claim(sid, comment["id"], comment["body"])
        # A takeover counts only against the claim it names, so a later renewal cannot undo it.
        wanted = held.comment_id if held else None
        if claim_.takeover == wanted:
            held = claim_
    return held


def read_clock(gh: Gh, comment_id: int) -> tuple[datetime, datetime]:
    """The server's now and the comment's updated_at, from one response. The local clock is never read."""
    reply = gh(["api", "-i", f"repos/{GH_REPO}/issues/comments/{comment_id}"]).replace("\r\n", "\n")
    head, _, body = reply.partition("\n\n")
    dates = [line.partition(":")[2].strip() for line in head.splitlines() if line.lower().startswith("date:")]
    if not dates:
        raise ValueError("응답에 Date 헤더가 없다")
    return parsedate_to_datetime(dates[0]), datetime.fromisoformat(json.loads(body)["updated_at"])


def expired(gh: Gh, held: Claim) -> bool:
    if not held.lease:
        return False
    now, updated = read_clock(gh, held.comment_id)
    return now - updated >= LEASE_TTL


def heartbeat(gh: Gh, held: Claim) -> None:
    """Rewrite the claim comment as a lease. GitHub moves updated_at only when the body changes."""
    lines = [line for line in held.body.splitlines() if not line.startswith(_HEARTBEAT)]
    if len(lines) > 1 and _LEASE.fullmatch(lines[1].strip()):
        del lines[1]
    lines.insert(1, lease_marker(lease=True, takeover=held.takeover))
    lines.append(_HEARTBEAT + uuid.uuid4().hex[:12])
    body = "\n".join(lines)
    gh(["api", "-X", "PATCH", f"repos/{GH_REPO}/issues/comments/{held.comment_id}", "-f", f"body={body}"])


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


def write_claim(gh: Gh, number: int, who: Claimant, takeover: int | None) -> Claim:
    lines = [f"<!-- sca-claim: {who.sid} -->", lease_marker(lease=who.lease, takeover=takeover)]
    lines.append(f"작업 시작: {who.worker}, 세션 `{who.sid}`")
    post(gh, number, "\n".join(line for line in lines if line))
    # Comments keep their arrival order, so reading again settles a race.
    held = holder(gh, number)
    if not held:
        raise ValueError("남긴 표식 댓글이 조회되지 않는다")
    return held


def take_labels(gh: Gh, number: int, labels: set[str], who: Claimant, *, stalled: bool) -> None:
    mine = ASSIGNEE_PREFIX + who.worker
    ensure_label(gh, WIP_LABEL, "한 세션이 지금 맡아 작업 중")
    ensure_label(gh, mine, "지금 맡은 작업 주체")
    add = [WIP_LABEL, mine]
    if who.host:
        ensure_label(gh, HOST_PREFIX + who.host, "지금 맡은 장비 별칭")
        add.append(HOST_PREFIX + who.host)
    stale = (ASSIGNEE_PREFIX, HOST_PREFIX)
    dropped = {"status:triage", "status:blocked"} if stalled else {"status:triage"}
    drop = sorted(n for n in labels if n in dropped or (n.startswith(stale) and n not in add))
    # No GitHub assignee: sessions share the owner's login, and the Slack app pings an assignee.
    edit = ["issue", "edit", str(number), "--repo", GH_REPO, "--add-label", ",".join(add)]
    gh(edit + (["--remove-label", ",".join(drop)] if drop else []))


def claim(gh: Gh, number: int, who: Claimant, *, stalled: bool = False) -> int:
    """`stalled` also takes what nothing else would move; a live lease is refused either way."""
    state, labels = read_issue(gh, number)
    if why := refusal(state, labels - {"epic", "status:blocked"} if stalled else labels):
        return stop(number, why)
    held = holder(gh, number)
    if not held:
        if WIP_LABEL in labels and not stalled:
            return stop(number, f"`{WIP_LABEL}` 라벨은 있는데 세션 표식이 없다. 확인 뒤 release --force 로 푼다.")
        held = write_claim(gh, number, who, None)
    elif held.sid != who.sid and ((stalled and not held.lease) or expired(gh, held)):
        held = write_claim(gh, number, who, held.comment_id)
    elif held.sid == who.sid and who.lease:
        heartbeat(gh, held)
        held = holder(gh, number)
    if not held or held.sid != who.sid:
        other = held.sid if held else "없음"
        return stop(number, f"세션 {other} 이 맡고 있다 (현재 세션 {who.sid}).")
    take_labels(gh, number, labels, who, stalled=stalled)
    print(f"맡음: 이슈 #{number}, {who.worker} 세션 {who.sid}")
    return OK


def renew(gh: Gh, number: int, sid: str) -> int:
    held = holder(gh, number)
    if not held or held.sid != sid or not held.lease:
        return stop(number, f"현재 세션 {sid} 이 lease 로 맡고 있지 않다.")
    heartbeat(gh, held)
    # A takeover may have landed between the read and the write.
    after = holder(gh, number)
    if not after or after.comment_id != held.comment_id:
        return stop(number, f"갱신하는 사이에 넘어갔다 (현재 세션 {sid}).")
    print(f"갱신: 이슈 #{number}")
    return OK


def check(gh: Gh, number: int, sid: str) -> int:
    held = holder(gh, number)
    if not held or held.sid != sid:
        return stop(number, f"현재 세션 {sid} 이 맡고 있지 않다.")
    print(f"확인: 이슈 #{number} 를 세션 {sid} 이 맡고 있다")
    return OK


def release(gh: Gh, number: int, sid: str, next_step: str, *, force: bool) -> int:
    state, labels = read_issue(gh, number)
    if state == "open" and not next_step:
        print('열린 이슈는 --next "<다음 할 일>" 이 있어야 해제한다', file=sys.stderr)
        return UNKNOWN
    current = holder(gh, number)
    held = current.sid if current else ""
    if held and held != sid and not force:
        return stop(number, f"세션 {held} 의 것이다 (현재 세션 {sid}).")
    prefixes = (ASSIGNEE_PREFIX, HOST_PREFIX)
    present = sorted(n for n in labels if n == WIP_LABEL or n.startswith(prefixes))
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
    claiming = commands.add_parser("claim")
    claiming.add_argument("number", type=int)
    claiming.add_argument("--lease", action="store_true")
    claiming.add_argument("--stalled", action="store_true")
    for name in ("renew", "check"):
        commands.add_parser(name).add_argument("number", type=int)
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
        print("작업 주체를 정할 수 없다. BOT_PROFILE 에 32자 이하 영문 소문자·숫자·- 값을 주거나 "
            "Claude Code 셸에서 실행한다", file=sys.stderr)
        return UNKNOWN
    alias = env.get(HOST_ENV, "")
    host = alias if _HOST_ALIAS.fullmatch(alias) else ""
    if args.command == "claim" and args.lease and not host:
        print(f"--lease 는 장비 별칭이 필요하다. {HOST_ENV} 에 32자 이하 영문·숫자·- 값을 준다", file=sys.stderr)
        return UNKNOWN
    try:
        if args.command == "claim":
            # Nothing runs between bot turns, so a claim the last turn leaves behind has to expire.
            lease = args.lease or worker != LOCAL_WORKER
            return claim(gh, args.number, Claimant(sid, worker, host, lease), stalled=args.stalled)
        if args.command == "renew":
            return renew(gh, args.number, sid)
        if args.command == "check":
            return check(gh, args.number, sid)
        return release(gh, args.number, sid, args.next_step.strip(), force=args.force)
    except subprocess.TimeoutExpired:
        print("확인 실패: 명령 시간 초과", file=sys.stderr)
    except (GhFailed, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"확인 실패: {exc}", file=sys.stderr)
    return UNKNOWN


if __name__ == "__main__":
    sys.exit(run(None, gh_or_fail, os.environ))
