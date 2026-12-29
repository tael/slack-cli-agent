"""Checks that an automatically filed issue was not closed with its cause found and nothing done about it.

    tools/issue_closure.py NUMBER    # exit 0 when the closing holds, 1 with the reason when it does not

A closed issue of the hourly audit or the improvement ranking needs a merged pull request that links it
with Refs or Closes, a comment that names the issue or pull request with the fix (_PREVENTION), or a
comment that finds no loss (_NO_LOSS) and names none either.
The issue manager runs this after each run and opens the issue again once.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable, Iterable, Sequence

from issue_claim import GhFailed, gh_or_fail
from owner_report import GH_REPO as REPO
from owner_report import TRUSTED

AUTO_TITLES = ("자가 감사: ", "개선 후보: ")
REOPEN_MARK = "<!-- sca-closure-reopen -->"
CLOSING_RULE = (
    "시간 손실이나 반복 실패의 원인이 나왔으면 설치물 결함이 아니어도 재발방지 PR 을 머지하거나, "
    "같은 일을 다루는 이슈를 찾거나 새로 만들어 `<!-- sca-prevention: #번호 -->` 로 댓글에 남긴 뒤 종결. "
    "손실이 없을 때만 `<!-- sca-loss: none -->` 로 종결"
)
_PREVENTION = re.compile(r"<!-- sca-prevention: #(\d+) -->")
_NO_LOSS = re.compile(r"<!-- sca-loss: none -->")
_LOSS = re.compile(
    r"timeout ?까지|정체|멈춘 채|시간 ?초과|제한 시간에 걸|(?:문법|셸) ?(?:오류|실패)|명령의 실수|모델의 (?:선택|실수)"
    r"|대기 루프|다시 호출|재시도|반복 (?:거부|실패)")
_LINK = r"\b(?:refs|close[sd]?|fix(?:e[sd])?|resolve[sd]?):?\s+(?:#\d+[\s,]+)*#{number}\b"

Gh = Callable[[list[str]], str]


def automatic(title: str) -> bool:
    return title.startswith(AUTO_TITLES)


def linked(body: str, number: int) -> bool:
    return bool(re.search(_LINK.replace("{number}", str(number)), body, re.IGNORECASE))


def unfounded(number: int, comments: Sequence[str], merged: bool, exists: Callable[[int], bool]) -> str:
    """Why this closing does not hold; empty when it does."""
    if merged:
        return ""
    named = [int(found) for body in comments for found in _PREVENTION.findall(body)]
    if any(other != number and exists(other) for other in named):
        return ""
    if named:
        return "재발방지로 적은 번호가 이 이슈이거나 없는 번호임"
    judged = [body for body in comments if _NO_LOSS.search(body)]
    if not judged:
        return "머지된 PR, 재발방지 이슈, 손실 없음 판정이 모두 없음"
    if loss := _LOSS.search(judged[-1]):
        return f"손실 없음으로 판정한 댓글이 손실을 적고 있음: {loss[0]}"
    return ""


def merged_for(pulls: Iterable[dict[str, object]], number: int) -> bool:
    return any(linked(str(pull.get("body") or ""), number) for pull in pulls)


def trusted_comments(gh: Gh, number: int) -> list[str]:
    pages = json.loads(gh(["api", "--paginate", "--slurp", f"repos/{REPO}/issues/{number}/comments?per_page=100"]))
    return [str(c.get("body") or "") for page in pages for c in page if c.get("author_association") in TRUSTED]


def verdict(gh: Gh, number: int) -> str:
    """Reads the issue; empty for an open one and for one a person filed."""
    issue = json.loads(gh(["api", f"repos/{REPO}/issues/{number}"]))
    if issue["state"] != "closed" or not automatic(str(issue.get("title") or "")):
        return ""
    pulls = json.loads(gh([
        "pr", "list", "--repo", REPO, "--state", "merged", "--search", f"{number} in:body", "--json", "number,body"]))

    def exists(other: int) -> bool:
        try:
            gh(["api", f"repos/{REPO}/issues/{other}"])
        except GhFailed:
            return False
        return True

    return unfounded(number, trusted_comments(gh, number), merged_for(pulls, number), exists)


def reopen(gh: Gh, number: int) -> str:
    """Opens an issue whose closing does not hold, at most once; returns the reason it did."""
    reason = verdict(gh, number)
    if not reason:
        return ""
    if any(REOPEN_MARK in body for body in trusted_comments(gh, number)):
        return ""
    gh(["issue", "comment", str(number), "--repo", REPO, "--body",
        f"{REOPEN_MARK}\n종결 기준을 채우지 않아 다시 연다. {reason}.\n\n{CLOSING_RULE}"])
    gh(["issue", "reopen", str(number), "--repo", REPO])
    return reason


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1 or not args[0].isdigit():
        print(__doc__)
        return 2
    reason = verdict(gh_or_fail, int(args[0]))
    print(f"NOT_SETTLED {reason}" if reason else "SETTLED")
    return 1 if reason else 0


if __name__ == "__main__":
    sys.exit(main())
