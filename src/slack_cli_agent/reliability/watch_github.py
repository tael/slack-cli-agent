"""PR and issue state the watch runner reads for a read-only check turn.

The check turn has no shell, so a condition about a merge or a closed issue
could never be confirmed. Only state fields are read: titles, bodies and
comments are outsiders' text and must not enter the prompt. A check's name is
too, so it is written only when the condition itself already names that check.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from collections import Counter
from collections.abc import Callable
from typing import Any

from ..auth.principal import TrustLevel

log = logging.getLogger(__name__)

_URL = re.compile(r"github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]*[A-Za-z0-9_-])(?:/(pull|issues)/(\d{1,7}))?")
_SLUG = re.compile(
    r"(?<![A-Za-z0-9_./:~-])([A-Za-z0-9][A-Za-z0-9-]*)/([A-Za-z0-9_.-]*[A-Za-z0-9_-])(?![A-Za-z0-9_/-])"
)
#: ``#12``, and a number after a PR or issue word without the mark.
#: Only the unmarked form can be a count, a version or a clock time.
#: The group holds the whole list when more numbers follow, as in ``12·13``.
NUMBER = re.compile(
    r"(?:(?<![&\d])#(?=\d+(?![0-9A-Za-z]))"
    r"|(?<![A-Za-z])(?:PR|pull request|issue|이슈)[ \t]+(?=\d+(?![0-9A-Za-z]|[.:]\d|[ \t]*[건개])))"
    r"(\d{1,6}(?:·\d{1,6}(?![0-9A-Za-z]|[.:]\d|[ \t]*[건개]))*)(?!\d)",
    re.IGNORECASE,
)
#: What stands between a repository and the number it owns, as in ``o/r PR #1``.
_ANCHOR = re.compile(
    r"[ \t]*(?:#|(?:의[ \t]*)?(?:PR|pull request|issue|이슈)[ \t]*#?)(?=\d)", re.IGNORECASE,
)
# Branch and directory heads that look like an owner name.
_NOT_OWNERS = frozenset({
    "assets", "bugfix", "chore", "data", "docs", "eval", "evals", "feat", "feature", "fix", "hotfix",
    "logs", "loop", "origin", "out", "refs", "release", "runs", "scripts", "src", "tests", "tmp",
    "tools", "upstream", "watch-out",
})
_FILE_SUFFIX = re.compile(r"\.(?:py|md|json|jsonl|ya?ml|toml|sh|txt|log|lock|pid|out|html|csv)$")
_MEASURE = re.compile(r"[A-Za-z]?\d+")
_STATE = re.compile(r"[A-Z_]+")
_STAMP = re.compile(r"[0-9T:.+Z-]+")
_OID = re.compile(r"[0-9a-f]{7,40}")

_CHECK_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}")

_PR_FIELDS = "state,isDraft,mergedAt,closedAt,headRefOid,mergeCommit,statusCheckRollup"
_ISSUE_FIELDS = "state,closedAt"
_MAX_REFS = 6
_CALL_TIMEOUT_SEC = 8
_TOTAL_SEC = 30.0

# gh arguments -> stdout, or None when the command failed.
GhRunner = Callable[[list[str]], str | None]


def _gh(args: list[str]) -> str | None:
    try:
        done = subprocess.run(
            ["gh", *args], capture_output=True, text=True, timeout=_CALL_TIMEOUT_SEC,
            check=False, env={**os.environ, "GH_PROMPT_DISABLED": "1"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("감시 GitHub 조회 실패 : %s", type(exc).__name__)
        return None
    return done.stdout if done.returncode == 0 else None


def _refs(condition: str) -> list[tuple[str, str, str]]:
    """(repo, number, kind) the condition names. A number right after a repository
    belongs to it; any other number needs exactly one candidate repository, which
    is never guessed."""
    refs: dict[tuple[str, str], str] = {}
    repos: dict[str, None] = {}
    for owner, name, kind, number in _URL.findall(condition):
        repos[f"{owner}/{name}"] = None
        if number:
            refs[(f"{owner}/{name}", number)] = kind
    text = _URL.sub(" ", condition)
    anchors: dict[int, str] = {}
    for slug in _SLUG.finditer(text):
        owner, name = slug.groups()
        if owner.lower() in _NOT_OWNERS or _FILE_SUFFIX.search(name):
            continue
        # CI/CD and the like, and measures such as 90/90 or p50/p90.
        if (owner.isupper() and name.isupper()) or (_MEASURE.fullmatch(owner) and _MEASURE.fullmatch(name)):
            continue
        repos[f"{owner}/{name}"] = None
        if anchor := _ANCHOR.match(text, slug.end()):
            anchors[anchor.end()] = f"{owner}/{name}"
    only = next(iter(repos)) if len(repos) == 1 else ""
    for found in NUMBER.finditer(text):
        if repo := anchors.get(found.start(1), only):
            for number in found.group(1).split("·"):
                refs.setdefault((repo, number), "")
    return [(repo, number, kind) for (repo, number), kind in refs.items()][:_MAX_REFS]


def _safe(value: object, shape: re.Pattern[str]) -> str:
    return value if isinstance(value, str) and shape.fullmatch(value) else ""


def _load(out: str | None) -> dict[str, Any] | None:
    try:
        data = json.loads(out) if out else None
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _named_in(condition: str, name: str) -> bool:
    return bool(re.search(rf"(?<![A-Za-z0-9_.-]){re.escape(name)}(?![A-Za-z0-9_-])", condition))


def _describe(data: dict[str, Any], condition: str) -> str:
    parts = [_safe(data.get("state"), _STATE) or "상태 불명"]
    if data.get("isDraft") is True:
        parts.append("초안")
    for key in ("mergedAt", "closedAt"):
        if stamp := _safe(data.get(key), _STAMP):
            parts.append(f"{key} {stamp}")
    if oid := _safe(data.get("headRefOid"), _OID):
        parts.append(f"headRefOid {oid}")
    merge = data.get("mergeCommit")
    if oid := _safe(merge.get("oid") if isinstance(merge, dict) else None, _OID):
        parts.append(f"mergeCommit {oid}")
    checks: Counter[str] = Counter()
    named: list[str] = []
    for item in data.get("statusCheckRollup") or []:
        if not isinstance(item, dict):
            continue
        value = item.get("conclusion") or item.get("status") or item.get("state")
        state = _safe(value, _STATE) or "UNKNOWN"
        checks[state] += 1
        name = _safe(item.get("name") or item.get("context"), _CHECK_NAME)
        if name and _named_in(condition, name):
            named.append(f"{name} {state}")
    if checks:
        parts.append("체크 " + " / ".join(f"{k} {v}" for k, v in sorted(checks.items())))
    if named:
        parts.append("조건에 적힌 체크 " + " / ".join(named))
    return ", ".join(parts)


def _lookup(repo: str, number: str, kind: str, condition: str, gh: GhRunner) -> str:
    if kind != "issues":
        data = _load(gh(["pr", "view", number, "-R", repo, "--json", _PR_FIELDS]))
        if data is not None:
            return f"- {repo} PR #{number} : {_describe(data, condition)}"
    if kind != "pull":
        data = _load(gh(["issue", "view", number, "-R", repo, "--json", _ISSUE_FIELDS]))
        if data is not None:
            return f"- {repo} 이슈 #{number} : {_describe(data, condition)}"
    label = {"pull": "PR", "issues": "이슈"}.get(kind, "PR 또는 이슈")
    return f"- {repo} {label} #{number} : 조회 실패"


def github_status_note(
    condition: str, trust: TrustLevel, gh: GhRunner = _gh, *, trusted_delegate: bool = False,
) -> str:
    """Prompt section with the state of the PRs and issues the condition names.
    Watches of the owner or a trusted delegate bot only: the lookup runs with
    the bot's own GitHub login."""
    if trust is not TrustLevel.OWNER and not trusted_delegate:
        return ""
    refs = _refs(condition)
    if not refs:
        return ""
    deadline = time.monotonic() + _TOTAL_SEC
    lines = ["", "", "GitHub 조회 (감시 실행기가 이 확인 직전에 gh 로 조회한 값)"]
    for repo, number, kind in refs:
        if time.monotonic() >= deadline:
            lines.append(f"- {repo} #{number} : 조회 실패")
            continue
        lines.append(_lookup(repo, number, kind, condition, gh))
    return "\n".join(lines)
