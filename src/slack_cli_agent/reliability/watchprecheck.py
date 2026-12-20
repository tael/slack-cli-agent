"""Deterministic pre-check for watches whose whole condition is one PR's merge.

A condition is free text, so the check is deliberately narrow: it acts only
when the text names exactly one pull request explicitly (full URL, or
`owner/repo#N`) and every other word is on a short list of merge-status
phrases. Anything else, including any extra clause this module cannot
evaluate, returns None and the caller falls back to the engine check.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum, auto

log = logging.getLogger(__name__)

GH_TIMEOUT_SEC = 20.0

_REPO = r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+"
_URL_RE = re.compile(rf"https?://github\.com/({_REPO})/pull/(\d+)(?:/[\w./-]*)?")
_SHORT_RE = re.compile(rf"(?<![\w/.-])({_REPO})#(\d+)")
_WORD_SPLIT_RE = re.compile(r"[\s,.;:!?()\[\]'\"`]+")

#: The only words a merge-only condition may still contain once the PR
#: reference is removed. A digit, a time or any other word means a clause that
#: this module cannot judge.
_ALLOWED_WORDS = frozenset({
    "pr", "pr이", "pr가", "pr을", "pr의", "pull", "request",
    "머지", "머지되면", "머지됐는지", "머지되었는지", "머지됐으면", "머지됐나", "머지가",
    "머지여부", "여부", "머지됐는지를", "병합", "병합되면", "병합됐는지",
    "merged", "merge", "merged인지", "merged가",
    "이", "가", "을", "를", "의", "인지", "되면", "됐는지", "되었는지",
    "확인", "확인해", "확인한다", "확인하고", "조회", "조회해", "상태", "state",
    "감시", "지켜보다가", "알려줘", "알림", "보고", "보고한다", "그",
    "성공", "성공이면", "성공으로", "실패", "실패이면", "실패로", "닫히면", "닫혔으면", "closed",
})


class PrState(Enum):
    MERGED = auto()
    CLOSED_UNMERGED = auto()
    OPEN = auto()


@dataclass(frozen=True)
class PrTarget:
    repo: str
    number: int

    @property
    def label(self) -> str:
        return f"{self.repo}#{self.number}"


@dataclass(frozen=True)
class GhResult:
    returncode: int
    stdout: str


GhRunner = Callable[[Sequence[str], float], GhResult]


def run_gh(args: Sequence[str], timeout: float) -> GhResult:
    """Runs `gh` without a shell. A missing binary or a timeout reads as a
    failed call so the caller falls back to the engine."""
    try:
        done = subprocess.run(
            ["gh", *args], capture_output=True, text=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("gh 호출 실패 : %s", type(exc).__name__)
        return GhResult(returncode=-1, stdout="")
    return GhResult(returncode=done.returncode, stdout=done.stdout)


def extract_pr_target(condition: str) -> PrTarget | None:
    """The single explicit PR the text names, or None when there is none or
    more than one distinct one."""
    found = {(m.group(1), int(m.group(2))) for m in _URL_RE.finditer(condition)}
    found |= {(m.group(1), int(m.group(2))) for m in _SHORT_RE.finditer(condition)}
    if len(found) != 1:
        return None
    repo, number = next(iter(found))
    return PrTarget(repo=repo, number=number)


def is_merge_only(condition: str) -> bool:
    """True when nothing but the PR reference and merge-status phrases remain."""
    rest = _SHORT_RE.sub(" ", _URL_RE.sub(" ", condition))
    words = [w for w in _WORD_SPLIT_RE.split(rest.lower()) if w]
    if not words or not any(w.startswith(("머지", "병합", "merge")) for w in words):
        return False
    return all(w in _ALLOWED_WORDS for w in words)


@dataclass(frozen=True)
class PrPrecheck:
    target: PrTarget
    state: PrState


class GhPrPrecheck:
    def __init__(self, runner: GhRunner = run_gh, timeout: float = GH_TIMEOUT_SEC) -> None:
        self._runner = runner
        self._timeout = timeout

    def decide(self, condition: str) -> PrPrecheck | None:
        """None means "not decidable here": no unambiguous merge-only target,
        or the lookup failed or returned something unexpected."""
        target = extract_pr_target(condition)
        if target is None or not is_merge_only(condition):
            return None
        result = self._runner(
            ["pr", "view", str(target.number), "--repo", target.repo,
             "--json", "state,mergedAt"],
            self._timeout,
        )
        if result.returncode != 0:
            return None
        state = _parse_state(result.stdout)
        return None if state is None else PrPrecheck(target=target, state=state)


def _parse_state(stdout: str) -> PrState | None:
    try:
        data = json.loads(stdout)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    state = data.get("state")
    merged = bool(data.get("mergedAt"))
    if state == "MERGED" and merged:
        return PrState.MERGED
    if state == "CLOSED" and not merged:
        return PrState.CLOSED_UNMERGED
    if state == "OPEN" and not merged:
        return PrState.OPEN
    return None


def precheck_report(check: PrPrecheck) -> str:
    """The first line decides how the thread treats the report: only a merge
    opens with the closing word."""
    if check.state is PrState.MERGED:
        return f"종결\n\n{check.target.label} 이 머지됐습니다."
    return (
        f"실패 : {check.target.label} 이 머지되지 않은 채 닫혔습니다.\n\n"
        "지켜보던 PR 이 머지 없이 닫혀 감시를 끝냅니다."
    )
