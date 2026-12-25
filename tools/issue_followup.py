"""What the issue manager does after a diagnosis: comment texts, the defect issue and the deferral."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

from owner_report import OWNER_ACTION

RESET_MARK = "<!-- sca-attempt-reset: "
RETRY_MARK = "<!-- sca-attempt-retry: "
BLOCK_MARK = "<!-- sca-attempt-block: "
BACKOFF_MARK = "<!-- sca-attempt-backoff: "
BACKOFF_BASE_SEC = 1800
BACKOFF_MAX_SEC = 24 * 3600
_WAIT = re.compile(r"<!-- sca-wait: (\d+) -->")
_DEFECT_KEY = re.compile(r"<!-- sca-defect: ([0-9a-f]{12}) -->")
_DEFER_MARK = re.compile(r"<!-- sca-defer: #(\d+) -->")
PRIORITIES = ("P1", "P2")


def blocked_by_failures(bodies: list[str]) -> bool:
    """The latest word on a blocked issue is the failure-count block, with no owner request after it."""
    for body in reversed(bodies):
        if body.startswith(BLOCK_MARK):
            return True
        if any(text.strip() for text in OWNER_ACTION.findall(body)):
            return False
    return False


def closing_comment(sid: str, ground: str) -> str:
    return f"{RESET_MARK}{sid} -->\n성공 기준을 충족한 것으로 진단해 종결한다. 근거: {ground}"


def retry_comment(sid: str, bodies: list[str], ground: str) -> str:
    """Empty once a retry was already spent since the last block."""
    spent = False
    for body in bodies:
        spent = False if body.startswith(BLOCK_MARK) else spent or body.startswith(RETRY_MARK)
    if spent:
        return ""
    return f"{RETRY_MARK}{sid} -->\n진단을 반영해 다른 접근으로 다시 시도한다. 근거: {ground}"


def is_defect(body: str) -> bool:
    return bool(_DEFECT_KEY.search(body))


def defect_tag(ground: str) -> str:
    return f"<!-- sca-defect: {hashlib.sha256(ground.encode('utf-8')).hexdigest()[:12]} -->"


def find_defect(issues: list[dict[str, Any]], number: int, ground: str) -> int:
    """An open issue other than `number` already filed for this defect; 0 when none."""
    tag = defect_tag(ground)
    return next((i["number"] for i in issues if i["number"] != number and tag in (i["body"] or "")), 0)


def file_defect(
    gh: Callable[[list[str]], str], repo: str, number: int, ground: str, labels: set[str],
) -> int:
    body = (
        f"{defect_tag(ground)}\n이슈 #{number} 의 자동 처리가 이 이슈 밖의 결함으로 실패했다.\n\n"
        f"진단 근거: {ground}\n\n성공 기준(DoD):\n- 근거에 적힌 결함의 원인을 찾아 고친다\n"
        f"- 고친 뒤 이슈 #{number} 가 같은 이유로 실패하지 않는지 확인한다"
    )
    title = f"이슈 #{number} 처리를 막은 결함을 찾아 고친다"
    cmd = ["issue", "create", "--repo", repo, "--title", title, "--body", body]
    for label in PRIORITIES:
        if label in labels:
            cmd += ["--label", label]
    return int(gh(cmd).strip().rsplit("/", 1)[1])


def defer_comment(sid: str, found: int, ground: str) -> str:
    why = f"이슈 #{found} 의 결함을 먼저 처리한 뒤 다시 맡는다. 근거: {ground}"
    return f"{RESET_MARK}{sid} -->\n<!-- sca-defer: #{found} -->\n{why}"


def deferred_to(bodies: list[str]) -> int:
    asked = [int(m[1]) for b in bodies if (m := _DEFER_MARK.search(b))]
    return asked[-1] if asked else 0


def backoff_wait(bodies: list[str]) -> int:
    """Seconds to wait after the next failed round: doubles with every backoff already posted, up to a day."""
    posted = sum(1 for b in bodies if b.startswith(BACKOFF_MARK))
    return min(BACKOFF_BASE_SEC * 2**posted, BACKOFF_MAX_SEC)


def backoff_comment(sid: str, seconds: int, ground: str) -> str:
    return (
        f"{BACKOFF_MARK}{sid} -->\n<!-- sca-wait: {seconds} -->\n"
        f"진단 뒤에도 실패해 {seconds // 60}분 뒤에 다시 시도한다. 다른 이슈는 계속 처리한다. 근거: {ground}"
    )


def retry_at(comments: list[dict[str, Any]]) -> float:
    """Epoch when the latest backoff ends; 0 when the latest word is not a backoff."""
    for comment in reversed(comments):
        body = comment["body"] or ""
        if body.startswith(BACKOFF_MARK) and (found := _WAIT.search(body)):
            start = datetime.fromisoformat(comment["created_at"])
            return start.timestamp() + int(found[1])
        if body.startswith("<!-- sca-attempt-"):
            return 0.0
    return 0.0
