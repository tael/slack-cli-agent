"""How the issue manager takes on a stalled issue: how often to try, what the run is told, and what follows."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import issue_claim
import issue_followup as followup
from owner_report import GH_REPO, OWNER_ACTION, STALL_END_RESULT, STALL_RESULT, TRUSTED, Gh

from slack_cli_agent.storage.atomic_file import write_text_atomic

MARK = "<!-- sca-stall: "
END_MARK = "<!-- sca-stall-end: "
_RETRY = "정지 재시도: "
# What differs between two stalls of one cause: issue and PR numbers, and who holds the claim.
_NUMBERS = re.compile(r" ?#\d+")
_SESSION = re.compile(r"세션 [^,)]+(?:, )?")
Comments = list[dict[str, Any]]
log = logging.getLogger("issue_manager")


def _key(reason: str) -> str:
    return hashlib.sha256(reason.encode("utf-8")).hexdigest()[:12]


def _body(comment: dict[str, Any]) -> str:
    return comment["body"] or ""


def unsettled(comments: Comments) -> Comments:
    """From the first try at the stall still being worked on; empty when none is."""
    ended = max((n for n, c in enumerate(comments) if _body(c).startswith(END_MARK)), default=-1)
    rest = comments[ended + 1:]
    return next((rest[n:] for n, c in enumerate(rest) if _body(c).startswith(MARK)), [])


def comment(sid: str, reason: str, before: Comments) -> str:
    """Only the first try at a stall is worded as a report, so the channel hears of it once."""
    head = _RETRY if unsettled(before) else STALL_RESULT
    return f"{MARK}{sid} {_key(reason)} -->\n{head}{reason}"


def due(comments: list[dict[str, Any]], reason: str, now: float) -> bool:
    """The same reason is tried again only after a wait that doubles each time, up to a day."""
    tail = f" {_key(reason)} -->"
    tried = [c for c in comments if (c["body"] or "").startswith(MARK) and c["body"].split("\n", 1)[0].endswith(tail)]
    if not tried:
        return True
    wait = min(followup.BACKOFF_BASE_SEC * 2 ** (len(tried) - 1), followup.BACKOFF_MAX_SEC)
    return now >= datetime.fromisoformat(tried[-1]["created_at"]).timestamp() + wait


def note(why: str) -> str:
    """The section added to the issue file of a run that was started for a stall."""
    return (
        f"## 정지 해소\n\n이 이슈는 정지로 판정돼 맡았다. {why}\n"
        "연결 PR, 원격 브랜치, 마지막 댓글, claim 상태를 조사해 막힌 원인을 풀고 이어서 처리한다. "
        "성공 기준을 이미 충족했거나 더 할 필요가 없으면 근거를 남기고 종결한다. "
        "막힌 원인과 푼 방법을 댓글로 남긴다. 재발을 막는 수정은 데몬이 따로 등록하는 이슈에서 한다."
    )


def cause_of(reason: str) -> str:
    return _SESSION.sub("", _NUMBERS.sub("", reason)).replace(" ()", "")


def cause_tag(cause: str) -> str:
    return f"<!-- sca-stall-cause: {_key(cause)} -->"


def _file_cause(gh: Gh, number: int, cause: str) -> int:
    body = (
        f"{cause_tag(cause)}\n이슈 #{number} 가 정지해 이슈 매니저가 맡아 풀었다. "
        "같은 원인으로 다시 정지하지 않게 고친다.\n\n"
        f"정지 이유: {cause}\n\n막힌 원인과 푼 방법은 이슈 #{number} 의 댓글과 연결 PR 에 있다.\n\n성공 기준(DoD):\n"
        "- 정지한 원인을 찾아 고친다. 이미 고쳐졌으면 근거를 남기고 종결한다\n"
        "- 같은 상태를 시험으로 재현해 정지하지 않는지 확인한다"
    )
    title = f"이슈 매니저가 정지한 원인을 고친다: {cause}"
    cmd = ["issue", "create", "--repo", GH_REPO, "--title", title, "--body", body, "--label", "P2"]
    return int(gh(cmd).strip().rsplit("/", 1)[1])


def _outcome(gh: Gh, number: int, tries: Comments) -> str:
    """How the stall ended; empty while the issue is still being worked on."""
    state, labels = issue_claim.read_issue(gh, number)
    if state != "open":
        return "이슈를 종결했다"
    asked = any(text.strip() for c in tries for text in OWNER_ACTION.findall(_body(c)))
    return "소유자 조치로 올렸다" if "status:blocked" in labels and asked else ""


def _prevent(gh: Gh, number: int, reason: str, issues: list[dict[str, Any]]) -> str:
    """Names the issue that fixes the cause, filing it unless one is open."""
    cause = cause_of(reason)
    tag = cause_tag(cause)
    own = json.loads(gh(["api", f"repos/{GH_REPO}/issues/{number}"]))
    if tag in (own["body"] or ""):
        # Fixing this cause is what the issue was for; filing it again would never end.
        return "이 이슈가 원인을 다룬다"
    same = (
        i["number"] for i in issues
        if i["number"] != number and i["author_association"] in TRUSTED and tag in (i["body"] or "")
    )
    if found := next(same, 0):
        return f"같은 원인의 이슈 #{found} 가 열려 있다"
    return f"원인을 고칠 이슈 #{_file_cause(gh, number, cause)} 를 등록했다"


def _pending(path: Path) -> list[int]:
    try:
        return [int(n) for n in json.loads(path.read_text(encoding="utf-8"))]
    except (OSError, ValueError, TypeError):
        return []


def remember(path: Path, number: int) -> None:
    write_text_atomic(path, json.dumps(sorted({*_pending(path), number})))


def settle(
    path: Path, gh: Gh, sid: str, read: Callable[[int], Comments], open_issues: Callable[[], list[dict[str, Any]]],
) -> None:
    """Closes the record of every stall this host took on that has ended. One failure leaves the others alone."""
    pending = _pending(path)
    left = []
    for number in pending:
        try:
            if not _settle_one(gh, sid, number, read(number), open_issues):
                left.append(number)
        except (issue_claim.GhFailed, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
            log.exception("이슈 #%s 의 정지 해소 결과를 남기지 못했다", number)
            left.append(number)
    if left != pending:
        write_text_atomic(path, json.dumps(left))


def _settle_one(
    gh: Gh, sid: str, number: int, comments: Comments, open_issues: Callable[[], list[dict[str, Any]]],
) -> bool:
    """True once nothing is left to do here. The host that tried last is the only one to report."""
    tries = unsettled(comments)
    last = next((_body(c) for c in reversed(tries) if _body(c).startswith(MARK)), "")
    if not last.startswith(f"{MARK}{sid} "):
        return True
    outcome = _outcome(gh, number, tries)
    if not outcome:
        return False
    reason = last.split("\n", 1)[1].partition(": ")[2]
    # Filed before the end mark, so a run cut short finds the open issue instead of losing it.
    followed = _prevent(gh, number, reason, open_issues())
    issue_claim.post(gh, number, f"{END_MARK}{sid} -->\n{STALL_END_RESULT}{outcome}. {followed}")
    log.info("이슈 #%s 의 정지를 풀었다: %s. %s", number, outcome, followed)
    return True
