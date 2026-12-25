#!/usr/bin/env python3
"""Run one GitHub issue at a time through a fresh claude session, forever.

    tools/issue_manager.py [--dry-run] [--once] [--state-dir DIR]

One round: check, resume an issue this host still holds, else look over what is new (issue_triage.py), pick
and claim one, run claude while renewing the claim, judge the result from GitHub, rest. Needs SCA_HOST_ALIAS.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import issue_claim
import issue_followup as followup
import issue_host
import issue_linger
import issue_stall
import issue_triage
import issue_waiting
import outside_text
from issue_claim import HOST_ENV, HOST_PREFIX, SESSION_ENV, GhFailed, gh_or_fail
from issue_diagnosis import DIAG_MARK, FAIL_LINE, diagnose, report
from issue_host import FetchFailed, GitWorkspace, child_record, private_file, read_record, single_instance, start_time
from issue_prompt import PROMPT
from issue_prs import THREADS_QUERY, is_waiting, linked_issues, pr_notes, pr_progress, waiting_issues
from issue_waiting import Wait
from owner_report import GH_REPO, MANAGER_HEARTBEAT, OWNER_ACTION, TRUSTED, WIP_LABEL, Gh

from slack_cli_agent.core.oneshot_claude import claude_executable
from slack_cli_agent.core.timezones import KST
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.claude_limit_reset import reset_epoch
from slack_cli_agent.engine.claude_result import result_event
from slack_cli_agent.storage.atomic_file import write_text_atomic

RENEW_SEC = 600
RENEW_RETRY_SEC = 60
# Short of the 30 minute lease, so the run ends before another host may take over.
RENEW_GIVE_UP_SEC = 25 * 60
RUN_CAP_SEC = 3 * 3600
TRIAGE_CAP_SEC = 15 * 60
POLL_SEC = 2
GRACE_SEC = 30
MIN_GAP_SEC = 60
IDLE_SEC = 300
MAX_BACKOFF_SEC = 1800
JITTER_SEC = 60
STAMP_SEC = 60
WIP_CAP = 5
MAX_FAILURES = 3

BLOCKED = "status:blocked"
PRIORITIES = ("P1", "P2")
_DEPLOY_MARK = re.compile(r"<!-- sca-after-deploy: #(\d+) -->")
NEEDS_PREFIX = "needs-host:"
_LACK_MARK = re.compile(r"<!-- sca-no-record: ([A-Za-z0-9-]+) -->")
_FAIL_MARK = "<!-- sca-attempt-fail: "
_BLOCK_MARK = followup.BLOCK_MARK
followup.RESET_MARK = "<!-- sca-attempt-reset: "
followup.RETRY_MARK = "<!-- sca-attempt-retry: "
# A user settings file is not loaded, so attribution is turned off here.
CLAUDE_SETTINGS = json.dumps(
    {"attribution": {"commit": "", "pr": "", "sessionUrl": False}, "includeCoAuthoredBy": False},
)
# Inherited from a surrounding session, these would change which worker and session the child is.
_DROPPED_ENV = ("BOT_PROFILE", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT")

NEXT_RETRY = "다음 회차에 다시 시도한다"
NEXT_CAP = "동시 진행 상한에 자리가 나면 다시 맡는다"
NEXT_BLOCKED = "소유자 조치 뒤 status:blocked 를 떼면 다시 맡는다"
NEXT_PR = "열린 PR 이 머지되거나 검사가 실패하면 다시 맡는다"
NEXT_DEPLOY = "머지한 변경이 운영 체크아웃에 반영되면 다시 맡는다"
NEXT_ELSEWHERE = "기록이 있는 다른 장비가 맡는다"
NEXT_DEFECT = "결함 이슈가 닫히면 다시 맡는다"
NEXT_BACKOFF = "재시도 간격이 지나면 다시 맡는다"
NEXT_DEFERRED = "일시 장애가 풀리면 이어서 한다"
log = logging.getLogger("issue_manager")


class Deferred(Exception):
    """A round that ends without counting against the issue: retry after `until`, else back off."""

    def __init__(self, reason: str, until: float | None = None) -> None:
        super().__init__(reason)
        self.until = until


@dataclass(frozen=True)
class Config:
    alias: str
    checkout: Path
    state_dir: Path
    claude: str
    env: Mapping[str, str]

    @property
    def sid(self) -> str:
        return f"im-{self.alias}"


@dataclass(frozen=True)
class Ports:
    """Everything outside the process that tests replace."""

    gh: Gh
    clock: Callable[[], float]
    time: Callable[[], float]
    sleep: Callable[[float], None]
    wait: Callable[[subprocess.Popen[bytes], float], None]
    head: Callable[[], str]
    contains: Callable[[str, str], bool]
    workspace: Callable[[int, str], Path]
    jitter: Callable[[float], float]
    triage: Callable[[outside_text.Ask, Callable[[], bool]], set[int]]
    sweep: Callable[[set[int]], object] = lambda _open: None


@dataclass(frozen=True)
class Run:
    """How one claude run ended: exited, stopped, timeout, lost, renew_dead or lingering."""

    end: str
    stdout: str = ""
    stderr: str = ""
    returncode: int = 0


def names(issue: Mapping[str, Any]) -> set[str]:
    return {label["name"] for label in issue["labels"]}


def wip_count(issues: list[dict[str, Any]]) -> int:
    return sum(1 for i in issues if WIP_LABEL in names(i) and "epic" not in names(i))


def priority(issue: Mapping[str, Any]) -> int:
    found = names(issue)
    return next((rank for rank, label in enumerate(PRIORITIES) if label in found), len(PRIORITIES))


def candidates(
    issues: list[dict[str, Any]], waiting: set[int], revivable: Collection[int] = (),
) -> list[dict[str, Any]]:
    """Issues that may be claimed, in the order to try them. `revivable` are blocked only by failure count."""
    return _in_order([i for i in issues if WIP_LABEL not in names(i)], waiting, revivable)


def abandonable(issues: list[dict[str, Any]], waiting: set[int], own_host: str) -> list[dict[str, Any]]:
    """Issues another host holds, in the order to try taking them over.."""
    held = [
        i for i in issues
        if WIP_LABEL in names(i) and any(n.startswith(HOST_PREFIX) and n != own_host for n in names(i))
    ]
    return _in_order(held, waiting)


def _in_order(
    issues: list[dict[str, Any]], waiting: set[int], revivable: Collection[int] = (),
) -> list[dict[str, Any]]:
    workable = [
        i for i in issues
        if i["author_association"] in TRUSTED and "epic" not in names(i) and i["number"] not in waiting
        and (BLOCKED not in names(i) or i["number"] in revivable)
    ]
    return sorted(workable, key=lambda i: (priority(i), i["created_at"], i["number"]))


class Manager:
    def __init__(self, config: Config, ports: Ports) -> None:
        self.config, self.ports = config, ports
        self.stopping = False
        self._held: int | None = None
        self._stdout = Path(os.devnull)
        # The issue this round took on for a stall, and why.
        self._stall: tuple[int, str] | None = None
        self._backoff = 0.0
        self._stamping = False
        self._stamped = float("-inf")
        self._stalls_file = config.state_dir / "stalls.json"
        self._claim_env = {"CLAUDECODE": "1", SESSION_ENV: config.sid, HOST_ENV: config.alias}

    # -- loop

    def stop(self) -> None:
        self.stopping = True

    def serve(self) -> int:
        """Loops until stopped, or until the checkout moves so that the supervisor starts the new code."""
        self._count_crash(self.reap_orphan())
        started_at = self.ports.head()
        self._stamping = True
        while not self.stopping:
            try:
                if self.ports.head() != started_at:
                    log.info("체크아웃이 바뀌었다. 새 코드로 뜨도록 끝낸다")
                    return 0
                delay = self.round()
            except Exception:
                log.exception("회차 실패")
                delay = self._next_backoff()
            self._pause(delay)
        return 0

    def _count_crash(self, number: int) -> None:
        """A daemon that died with a run in flight counts as a failed attempt; a signal or a new checkout never does."""
        if number and issue_claim.read_issue(self.ports.gh, number)[0] == "open":
            self._fail(number, "데몬 비정상 종료")

    def _pause(self, seconds: float) -> None:
        """Sleeps in slices, since a signal does not cut a sleep short."""
        deadline = self.ports.clock() + seconds
        while not self.stopping and (left := deadline - self.ports.clock()) > 0:
            self._stamp()
            self.ports.sleep(min(1.0, left))

    def _stamp(self) -> None:
        """Written between runs only, so a run that outlasts the report's limit shows as silent."""
        now = self.ports.clock()
        if not self._stamping or now - self._stamped < STAMP_SEC:
            return
        at = datetime.fromtimestamp(self.ports.time(), KST).isoformat(timespec="seconds")
        write_text_atomic(self.config.state_dir / MANAGER_HEARTBEAT.name, json.dumps({"at": at}))
        self._stamped = now

    def _next_backoff(self) -> float:
        self._backoff = min(max(self._backoff * 2, MIN_GAP_SEC), MAX_BACKOFF_SEC)
        return self._backoff

    def round(self) -> float:
        """One round; returns the seconds to rest before the next one."""
        self._stamped = float("-inf")
        self._stamp()
        self._stall = None
        try:
            return self._round()
        except (Deferred, FetchFailed, GhFailed, subprocess.TimeoutExpired) as exc:
            until = exc.until if isinstance(exc, Deferred) else None
            delay = max(until - self.ports.time(), MIN_GAP_SEC) if until else self._next_backoff()
            log.warning("회차를 미룬다 (%s), %d초 뒤 다시 한다", type(exc).__name__ if not str(exc) else exc, delay)
            if self._held is not None:
                self._release(self._held, NEXT_DEFERRED)
            return delay

    def _round(self) -> float:
        if not shutil.which(self.config.claude):
            raise Deferred("claude 실행 파일이 없다")
        issue_stall.settle(self._stalls_file, self.ports.gh, self.config.sid, self._comments, self.open_issues)
        issue_host.sweep_quietly(self.ports.sweep, lambda: {int(i["number"]) for i in self.open_issues()})
        issue = self._resume()
        if issue is None:
            busy = self._triage()
            if self.stopping:
                return 0
            issue, rest = self._claim_next(busy)
            if issue is None:
                return rest
        return self._work(issue)

    # -- triage

    def _triage(self) -> set[int]:
        """Issues to leave alone this round. A failure here never stops the issue work."""
        try:
            return self.ports.triage(self._ask, lambda: self.stopping)
        except (GhFailed, subprocess.TimeoutExpired, OSError, ValueError, KeyError, TypeError):
            log.exception("점검을 마치지 못했다")
            return set()

    def _ask(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any] | None:
        """One answer from a claude without tools, settings or project files; None when it gave none."""
        self._stamp()
        room = self.config.state_dir / "triage"
        room.mkdir(parents=True, exist_ok=True)
        question = self.config.state_dir / "context" / "triage.md"
        with os.fdopen(private_file(question), "w", encoding="utf-8") as handle:
            handle.write(prompt)
        cmd = [
            self.config.claude, "-p", "--output-format", "json", "--safe-mode", "--tools", "",
            "--strict-mcp-config", "--no-session-persistence", "--json-schema", json.dumps(schema),
        ]
        run = self._spawn(cmd, room, f"triage-{uuid.uuid4()}", self._watch_triage, question)
        if run.end != "exited":
            return None
        event = result_event(run.stdout) or {}
        answer = event.get("structured_output")
        if run.returncode == 0 and not event.get("is_error") and isinstance(answer, dict):
            return answer
        self._raise_if_interrupted(run)
        return None

    def _watch_triage(self, proc: subprocess.Popen[bytes]) -> str:
        deadline = self.ports.clock() + TRIAGE_CAP_SEC
        while True:
            self.ports.wait(proc, POLL_SEC)
            if proc.poll() is not None:
                return "exited"
            if self.stopping:
                return "stopped"
            if self.ports.clock() >= deadline:
                return "timeout"

    # -- GitHub

    def open_issues(self) -> list[dict[str, Any]]:
        path = f"repos/{GH_REPO}/issues?state=open&per_page=100"
        pages = json.loads(self.ports.gh(["api", "--paginate", "--slurp", path]))
        return [i for page in pages for i in page if "pull_request" not in i]

    def _open_prs(self) -> list[dict[str, Any]]:
        fields = "number,body,headRefName,headRefOid,isCrossRepository,autoMergeRequest,mergeable,statusCheckRollup"
        cmd = ["pr", "list", "--repo", GH_REPO, "--state", "open", "--limit", "200", "--json", fields]
        found: list[dict[str, Any]] = json.loads(self.ports.gh(cmd))
        unresolved = self._unresolved_threads() if found else {}
        return [{**pr, "unresolved": unresolved.get(pr["number"], [])} for pr in found]

    def _unresolved_threads(self) -> dict[int, list[dict[str, Any]]]:
        """Open review threads by PR number; `pr list` cannot report them and main requires them resolved."""
        owner, name = GH_REPO.split("/")
        cmd = ["api", "graphql", "-f", f"query={THREADS_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}"]
        nodes = json.loads(self.ports.gh(cmd))["data"]["repository"]["pullRequests"]["nodes"]
        return {pr["number"]: [t for t in pr["reviewThreads"]["nodes"] if not t["isResolved"]] for pr in nodes}

    def _comments(self, number: int) -> list[dict[str, Any]]:
        path = f"repos/{GH_REPO}/issues/{number}/comments?per_page=100"
        pages = json.loads(self.ports.gh(["api", "--paginate", "--slurp", path]))
        return [c for page in pages for c in page if c["author_association"] in TRUSTED]

    def _claim_tool(self, *args: str) -> int:
        return issue_claim.run(list(args), self.ports.gh, self._claim_env)

    def _release(self, number: int, next_step: str) -> None:
        if self._claim_tool("release", str(number), "--next", next_step) == issue_claim.UNKNOWN:
            log.warning("이슈 #%s 를 release 하지 못했다. 다음 회차에 이어서 확인한다", number)
        self._held = None

    # -- picking

    def _mine(self, issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
        wanted = {WIP_LABEL, HOST_PREFIX + self.config.alias}
        return [i for i in issues if names(i) >= wanted and i["author_association"] in TRUSTED]

    def _resume(self) -> dict[str, Any] | None:
        for issue in self._mine(self.open_issues()):
            number = issue["number"]
            code = self._claim_tool("check", str(number))
            if code == issue_claim.UNKNOWN:
                raise Deferred(f"이슈 #{number} 를 누가 맡는지 확인하지 못했다")
            if code != issue_claim.OK:
                continue
            if BLOCKED in names(issue):
                self._release(number, NEXT_BLOCKED)
            elif self._awaits_deploy(number, self.ports.head()):
                self._release(number, NEXT_DEPLOY)
            elif number in waiting_issues(self._open_prs(), self.ports.time()):
                self._release(number, NEXT_PR)
            # An epic is only ever held for a stall.
            elif self._claim(number, *(["--stalled"] if "epic" in names(issue) else [])):
                log.info("이슈 #%s 를 이어서 한다", number)
                return issue
        return None

    def _claim(self, number: int, *flags: str) -> bool:
        code = self._claim_tool("claim", str(number), "--lease", *flags)
        if code == issue_claim.UNKNOWN:
            raise Deferred(f"이슈 #{number} claim 결과를 확인하지 못했다")
        if code == issue_claim.OK:
            self._held = number
        return code == issue_claim.OK

    def _unsuited(self, issue: Mapping[str, Any]) -> bool:
        """The issue names other hosts as holding its records, or this host already said it has none."""
        needs = {n[len(NEEDS_PREFIX):] for n in names(issue) if n.startswith(NEEDS_PREFIX)}
        if needs and self.config.alias not in needs:
            return True
        return self.config.alias in self._lacking(issue["number"])

    def _lacking(self, number: int) -> set[str]:
        found = (_LACK_MARK.match(c["body"] or "") for c in self._comments(number))
        return {m[1] for m in found if m}

    def _known_hosts(self) -> set[str]:
        path = f"repos/{GH_REPO}/labels?per_page=100"
        pages = json.loads(self.ports.gh(["api", "--paginate", "--slurp", path]))
        return {n[len(HOST_PREFIX):] for page in pages for lab in page if (n := lab["name"]).startswith(HOST_PREFIX)}

    def _take_over(self, issues: list[dict[str, Any]], waiting: set[int]) -> dict[str, Any] | None:
        """An issue whose holder stopped renewing. The claim tool refuses any other kind of holder."""
        for issue in abandonable(issues, waiting, HOST_PREFIX + self.config.alias):
            if self._unsuited(issue) or self._awaits_deploy(issue["number"], self.ports.head()):
                continue
            if self._claim(issue["number"]):
                log.info("이슈 #%s 를 다른 장비에서 이어받는다", issue["number"])
                return issue
        return None

    def _claim_next(self, busy: set[int]) -> tuple[dict[str, Any] | None, float]:
        issues = self.open_issues()
        prs = self._open_prs()
        waiting = waiting_issues(prs, self.ports.time()) | busy | issue_triage.held_back(issues)
        # Before the cap: a takeover does not add to the count.
        if left := self._take_over(issues, waiting):
            return left, 0
        if wip_count(issues) >= WIP_CAP:
            log.info("wip 가 상한 %d건이다", WIP_CAP)
            stalled = self._log_waits(issues, prs, busy)
            if front := self._take_stalled(issues, stalled, busy):
                return front, 0
            return None, IDLE_SEC
        for issue in candidates(issues, waiting, self._revivable(issues)):
            number = issue["number"]
            if self._unsuited(issue) or self._awaits_deploy(number, self.ports.head()):
                continue
            opened = {i["number"] for i in issues}
            if self._awaits_defect(number, opened) or self._awaits_issue(number, opened) or self._backing_off(number):
                continue
            if BLOCKED in names(issue):
                self._revive(number)
                return None, 0
            if not self._claim(number):
                continue
            if wip_count(self.open_issues()) > WIP_CAP:
                self._release(number, NEXT_CAP)
                self._log_waits(self.open_issues(), prs, busy)
                return None, self.ports.jitter(JITTER_SEC)
            return issue, 0
        stalled = self._log_waits(issues, prs, busy)
        if front := self._take_stalled(issues, stalled, busy):
            return front, 0
        return None, IDLE_SEC

    def _revivable(self, issues: list[dict[str, Any]]) -> set[int]:
        """Blocked issues whose latest word is the old failure-count block, not an owner request."""
        blocked = [i["number"] for i in issues if BLOCKED in names(i)]
        return {n for n in blocked if followup.blocked_by_failures([c["body"] or "" for c in self._comments(n)])}

    def _revive(self, number: int) -> None:
        """Takes the failure-count label off and goes through the diagnosis the failure ladder now uses."""
        self.ports.gh(["issue", "edit", str(number), "--repo", GH_REPO, "--remove-label", BLOCKED])
        log.info("이슈 #%s 는 실패 횟수로 막혀 있어 진단부터 다시 처리한다", number)
        if self._claim(number):
            self._block(number)

    def _awaits_deploy(self, number: int, head: str) -> bool:
        """A run asked to come back once a merged PR is deployed, and `head` does not have it yet."""
        asked = [found[1] for c in self._comments(number) if (found := _DEPLOY_MARK.match(c["body"] or ""))]
        if not asked:
            return False
        # Listed, not read by number: a wrong number must not fail every round.
        cmd = ["pr", "list", "--repo", GH_REPO, "--state", "merged", "--base", "main", "--limit", "200"]
        merged = json.loads(self.ports.gh([*cmd, "--json", "number,mergeCommit"]))
        commit = next((p["mergeCommit"]["oid"] for p in merged if p["number"] == int(asked[-1])), "")
        return bool(commit) and not self.ports.contains(head, commit)

    # -- waiting

    def _log_waits(
        self, issues: list[dict[str, Any]], prs: list[dict[str, Any]], busy: set[int],
    ) -> dict[int, tuple[str, str]]:
        """Logs every open issue of a round that found nothing to claim, then every stall.

        Returns the reason and the finding of each stall.
        """
        waits = {i["number"]: self._why_left(i, issues, prs, busy) for i in issues}
        verdicts = issue_waiting.settle(waits)
        for number, verdict in verdicts.items():
            log.info("대기 #%d: %s", number, issue_waiting.describe(number, waits[number], verdict))
        now = self.ports.time()
        progress = {i["number"]: [i["updated_at"], pr_progress(i["number"], prs)] for i in issues}
        since = issue_waiting.track(self.config.state_dir / "waits.json", waits, progress, now)
        found = issue_waiting.stalls(waits, verdicts, since, now)
        for number, why in found.items():
            log.warning("정지 #%d: %s", number, why)
        return {number: (waits[number].reason, why) for number, why in found.items()}

    def _take_stalled(
        self, issues: list[dict[str, Any]], stalled: dict[int, tuple[str, str]], busy: set[int],
    ) -> dict[str, Any] | None:
        """Claims the first front of a stall this host may work on, so that a run can look into it."""
        full = wip_count(issues) >= WIP_CAP
        fronts = [
            i for i in issues
            if i["number"] in stalled and i["number"] not in busy and i["author_association"] in TRUSTED
        ]
        for issue in sorted(fronts, key=lambda i: (priority(i), i["created_at"], i["number"])):
            number, holds_slot = issue["number"], WIP_LABEL in names(issue)
            reason, why = stalled[number]
            if (full and not holds_slot) or self._unsuited(issue) or self._backing_off(number):
                continue
            comments = self._comments(number)
            if not issue_stall.due(comments, reason, self.ports.time()):
                continue
            if not self._claim(number, "--stalled"):
                continue
            # Posted first, so that a try given up or cut short still counts.
            issue_stall.remember(self._stalls_file, number)
            issue_claim.post(self.ports.gh, number, issue_stall.comment(self.config.sid, reason, comments))
            if not holds_slot and wip_count(self.open_issues()) > WIP_CAP:
                self._release(number, NEXT_CAP)
                continue
            self._stall = (number, why)
            log.info("이슈 #%s 의 정지를 해소한다", number)
            return issue
        return None

    def _why_outside(self, number: int) -> Wait:
        fixes = tuple(sorted(issue_triage.replacements(c["body"] or "" for c in self._comments(number))))
        return Wait("외부 작성자, 점검이 처리한다", ends=True, blockers=fixes)

    def _why_blocked(self, issue: dict[str, Any]) -> Wait:
        """The latest word counts. The line left after failed attempts asks nothing only an owner can do."""
        bodies = [issue["body"] or "", *(c["body"] or "" for c in self._comments(issue["number"]))]
        if followup.blocked_by_failures(bodies):
            return Wait(f"{BLOCKED}, 실패 횟수로 막혀 진단부터 다시 처리한다", ends=True)
        for body in reversed(bodies):
            if any(text.strip() for text in OWNER_ACTION.findall(body)):
                return Wait(f"{BLOCKED}, 소유자 조치 대기", owner=True)
        return Wait(BLOCKED)

    def _why_wip(self, held: issue_claim.Claim | None) -> Wait | None:
        """None when the lease ran out, so the rest of the reasons still apply."""
        if held is None:
            return Wait("wip 라벨만 있고 세션 표식이 없다")
        if not held.lease:
            return Wait(f"진행 중 (세션 {held.sid}, 만료 없는 claim)", ends=True, state=held.body)
        if not issue_claim.expired(self.ports.gh, held):
            return Wait(f"진행 중 (세션 {held.sid})", ends=True, state=held.body)
        return None

    def _why_waits_on(self, issue: dict[str, Any], still_open: set[int]) -> Wait | None:
        number = issue["number"]
        part = issue_triage.part_of(issue)
        if part and (first := tuple(sorted(part[2] & still_open))):
            return Wait(f"선행 이슈 {' '.join(f'#{n}' for n in first)} 대기", blockers=first)
        if defect := self._awaits_defect(number, still_open):
            return Wait(f"결함 이슈 #{defect} 처리 대기", blockers=(defect,))
        if target := self._awaits_issue(number, still_open):
            return Wait(f"이슈 #{target} 대기", blockers=(target,))
        return None

    def _why_left(
        self, issue: dict[str, Any], issues: list[dict[str, Any]], prs: list[dict[str, Any]], busy: set[int],
    ) -> Wait:
        number, labels = issue["number"], names(issue)
        if issue["author_association"] not in TRUSTED:
            return self._why_outside(number)
        if BLOCKED in labels:
            return self._why_blocked(issue)
        if "epic" in labels:
            return issue_waiting.epic_wait(number, issues)
        held = issue_claim.holder(self.ports.gh, number)
        wip = WIP_LABEL in labels
        if wip and (running := self._why_wip(held)):
            return running
        if number in busy:
            return Wait("점검 중", ends=True)
        now = self.ports.time()
        if merging := [p["number"] for p in prs if number in linked_issues(p) and is_waiting(p, now)]:
            return Wait(f"PR #{merging[0]} 머지 대기", ends=True)
        still_open = {i["number"] for i in issues}
        if waiting := self._why_waits_on(issue, still_open):
            return waiting
        if self._awaits_deploy(number, self.ports.head()):
            return Wait("운영 반영 대기", ends=True)
        if self._backing_off(number):
            return Wait("재시도 간격 대기", ends=True)
        if self._unsuited(issue):
            return Wait("필요한 기록이 있는 다른 장비를 기다린다", ends=True)
        if wip:
            return Wait("lease 가 만료됐는데 넘겨받지 못한다")
        if wip_count(issues) >= WIP_CAP:
            busy_slots = tuple(i["number"] for i in issues if WIP_LABEL in names(i) and "epic" not in names(i))
            return Wait(f"동시 진행 상한 {WIP_CAP}건", blockers=busy_slots, any_one=True)
        if held and held.sid != self.config.sid:
            # Only a lease runs out.
            return Wait(f"남은 claim 표식 (세션 {held.sid})", ends=held.lease)
        return Wait("알 수 없는 이유")

    # -- running

    def _work(self, issue: dict[str, Any]) -> float:
        number = issue["number"]
        if self._failures(number) >= MAX_FAILURES:
            self._block(number)
            return MIN_GAP_SEC
        prs = self._open_prs()
        branch = next((p["headRefName"] for p in prs if number in linked_issues(p)), "")
        try:
            workdir = self.ports.workspace(number, branch)
        except (OSError, subprocess.CalledProcessError):
            log.exception("이슈 #%s 작업 공간 준비 실패", number)
            self._fail(number, "작업 공간 준비 실패")
            return MIN_GAP_SEC
        context = self._write_context(issue, prs)
        if self.stopping:
            return 0
        head = self.ports.head()
        run = self._execute(number, workdir, context)
        # The claim is kept on a stop: the next start resumes it.
        if self.stopping:
            return 0
        self._judge(number, run, head)
        self._backoff = 0.0
        return MIN_GAP_SEC

    def _write_context(self, issue: dict[str, Any], prs: list[dict[str, Any]]) -> Path:
        number = issue["number"]
        parts = [f"# 이슈 #{number}", issue.get("body") or ""]
        parts += [f"---\n{c['body']}" for c in self._comments(number)]
        parts += pr_notes(number, prs, self.ports.time())
        if self._stall and self._stall[0] == number:
            parts.append(issue_stall.note(self._stall[1]))
        path = self.config.state_dir / "context" / f"issue-{number}.md"
        with os.fdopen(private_file(path), "w", encoding="utf-8") as handle:
            handle.write("\n\n".join(parts) + "\n")
        return path

    def _execute(self, number: int, workdir: Path, context: Path) -> Run:
        session = str(uuid.uuid4())
        cmd = [
            self.config.claude, "-p", "--output-format", "json", "--permission-mode", "bypassPermissions",
            "--setting-sources", "project", "--settings", CLAUDE_SETTINGS, "--session-id", session,
            PROMPT.format(number=number, context=context, alias=self.config.alias),
        ]
        log.info("이슈 #%s claude 실행", number)
        run = self._spawn(cmd, workdir, f"issue-{number}-{session}", lambda proc: self._watch(number, proc))
        log.info("이슈 #%s claude 종료 (%s, 종료 코드 %s)", number, run.end, run.returncode)
        return run

    def _spawn(
        self, cmd: list[str], cwd: Path, name: str, watch: Callable[[subprocess.Popen[bytes]], str],
        stdin: Path = Path(os.devnull),
    ) -> Run:
        env = {k: v for k, v in self.config.env.items() if k not in _DROPPED_ENV}
        tmp = issue_host.run_tmp(self.config.state_dir, name)
        env |= {SESSION_ENV: self.config.sid, HOST_ENV: self.config.alias, "TMPDIR": str(tmp)}
        base = self.config.state_dir / "logs" / name
        out, err = base.with_suffix(".json"), base.with_suffix(".err")
        record = self.config.state_dir / "child.json"
        with (
            stdin.open("rb") as given, os.fdopen(private_file(out), "wb") as stdout,
            os.fdopen(private_file(err), "wb") as stderr,
        ):
            proc = subprocess.Popen(
                cmd, cwd=cwd, env=env, stdin=given, stdout=stdout, stderr=stderr,
                start_new_session=True,
            )
            try:
                write_text_atomic(record, json.dumps(child_record(proc.pid, name)))
                self._stdout = out
                end = watch(proc)
            finally:
                self._terminate_group(proc.pid, proc)
                record.unlink(missing_ok=True)
                shutil.rmtree(tmp, ignore_errors=True)
        return Run(end, out.read_text(errors="replace"), err.read_text(errors="replace"), proc.returncode)

    def _watch(self, number: int, proc: subprocess.Popen[bytes]) -> str:
        """Waits for the child while renewing the claim; returns why the wait ended."""
        started = renewed = self.ports.clock()
        next_renew = started + RENEW_SEC
        answered_at = 0.0
        while True:
            self.ports.wait(proc, POLL_SEC)
            if proc.poll() is not None:
                return "exited"
            if self.stopping:
                return "stopped"
            now = self.ports.clock()
            if not answered_at and issue_linger.answered(self._stdout):
                answered_at = now
            if answered_at and now - answered_at >= issue_linger.AFTER_ANSWER_SEC:
                return "lingering"
            if now - started >= RUN_CAP_SEC:
                return "timeout"
            if now >= next_renew:
                code = self._claim_tool("renew", str(number))
                if code == issue_claim.STOP:
                    return "lost"
                now = self.ports.clock()
                if code == issue_claim.OK:
                    renewed = now
                next_renew = now + (RENEW_SEC if code == issue_claim.OK else RENEW_RETRY_SEC)
            if now - renewed >= RENEW_GIVE_UP_SEC:
                return "renew_dead"

    def _terminate_group(self, pgid: int, proc: subprocess.Popen[bytes] | None) -> None:
        """TERM, a grace period, then KILL, for everything the child started in its session."""

        def alive() -> bool:
            if proc:
                proc.poll()
            try:
                os.killpg(pgid, 0)
            except (ProcessLookupError, PermissionError):
                return False
            return True

        if not alive():
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, signal.SIGTERM)
        deadline = self.ports.clock() + GRACE_SEC
        while alive() and self.ports.clock() < deadline:
            self.ports.sleep(0.2)
        if alive():
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pgid, signal.SIGKILL)
        if proc:
            proc.wait(timeout=30)

    def reap_orphan(self) -> int:
        """Ends a child a killed daemon left, guarding against a reused pid. Returns its issue, 0 if none."""
        record = self.config.state_dir / "child.json"
        pgid, started, number = read_record(record)
        name = issue_host.record_name(record)
        if pgid > 1 and started and start_time(pgid) == started:
            log.warning("남아 있던 claude 프로세스 그룹을 끝낸다")
            self._terminate_group(pgid, None)
        record.unlink(missing_ok=True)
        alive = pgid > 1 and bool(started) and start_time(pgid) == started
        issue_host.sweep_run_tmp(self.config.state_dir, keep=name if alive else "")
        return number

    # -- judging

    def _judge(self, number: int, run: Run, head: str) -> None:
        """GitHub state decides; the claude output only tells a limit or login failure apart."""
        state, labels = issue_claim.read_issue(self.ports.gh, number)
        if state != "open":
            log.info("이슈 #%s 종결", number)
            self._release(number, "")
        elif BLOCKED in labels:
            self._release(number, NEXT_BLOCKED)
        elif run.end == "lost" and WIP_LABEL in labels:
            log.warning("이슈 #%s 는 더 이상 이 세션의 것이 아니다", number)
            self._held = None
        elif run.end == "renew_dead":
            raise Deferred("claim 갱신에 계속 실패했다")
        else:
            self._judge_open(number, run, head, labels)

    def _judge_open(self, number: int, run: Run, head: str, labels: set[str]) -> None:
        if run.end == "exited":
            self._raise_if_interrupted(run)
        if number in waiting_issues(self._open_prs(), self.ports.time()):
            log.info("이슈 #%s 는 PR 머지를 기다린다", number)
            self._release(number, NEXT_PR)
            return
        if target := self._awaits_issue(number, {i["number"] for i in self.open_issues()}):
            log.info("이슈 #%s 는 이슈 #%s 가 닫히기를 기다린다", number, target)
            self._release(number, issue_linger.NEXT_ISSUE)
            return
        if self._lacks_record(number, labels):
            return
        # Judged against the head the run started with, so asking again after the deploy counts as a failure.
        if self._awaits_deploy(number, head):
            log.info("이슈 #%s 는 운영 반영을 기다린다", number)
            self._release(number, NEXT_DEPLOY)
            return
        if run.end == "lingering":
            log.warning("이슈 #%s 는 최종 답 뒤 남은 프로세스로 데몬이 끝냈다(실패로 세지 않음)", number)
            self._release(number, NEXT_RETRY)
            return
        exited = "실행 오류" if run.returncode else "미종결"
        category = {"timeout": "시간 초과", "lost": "스스로 해제"}.get(run.end, exited)
        self._fail(number, category)

    def _lacks_record(self, number: int, labels: set[str]) -> bool:
        """This host said it lacks the records: not a failure. Closes when no host is left to hold them."""
        lacking = self._lacking(number)
        if self.config.alias not in lacking:
            return False
        needs = {n[len(NEEDS_PREFIX):] for n in labels if n.startswith(NEEDS_PREFIX)}
        remaining = (needs or self._known_hosts()) - lacking
        if not remaining:
            why = "모든 장비에 필요한 기록이 없어 확인할 수 없다. 근거는 위 장비별 댓글에 있다."
            issue_claim.post(self.ports.gh, number, why)
            self.ports.gh(["issue", "close", str(number), "--repo", GH_REPO, "--reason", "not planned"])
            log.info("이슈 #%s 는 모든 장비에 기록이 없어 종결", number)
            self._release(number, "")
            return True
        log.info("이슈 #%s 는 이 장비에 기록이 없어 다른 장비에 넘긴다", number)
        self._release(number, NEXT_ELSEWHERE)
        return True

    def _raise_if_interrupted(self, run: Run) -> None:
        # Parsing and both detectors read only the output, so no bot profile is involved.
        unused: Any = None
        engine = ClaudeEngine(unused, unused)
        response = engine.parse(run.stdout, run.stderr, run.returncode)
        if limit := engine.detect_usage_limit(response):
            raise Deferred("claude 사용 한도", reset_epoch(limit.detail, self.ports.time()))
        if engine.detect_auth_failure(response):
            raise Deferred("claude 로그인 실패")

    def _failures(self, number: int) -> int:
        count = 0
        for comment in self._comments(number):
            body = comment["body"] or ""
            if body.startswith((_BLOCK_MARK, followup.RESET_MARK, followup.RETRY_MARK, followup.BACKOFF_MARK)):
                count = 0
            elif body.startswith(_FAIL_MARK):
                count += 1
        return count

    def _fail(self, number: int, category: str) -> None:
        body = f"{_FAIL_MARK}{self.config.sid} -->\n이슈 매니저 시도 실패: {category}"
        issue_claim.post(self.ports.gh, number, body)
        log.warning("이슈 #%s 시도 실패: %s", number, category)
        if self._failures(number) >= MAX_FAILURES:
            self._block(number)
        else:
            self._release(number, NEXT_RETRY)

    def _diagnose(self, number: int, bodies: list[str]) -> tuple[str, str]:
        """Posts why the attempts failed, once per block, from the failure records, comments and linked PRs."""
        causes = [b.split(FAIL_LINE, 1)[1].strip() for b in bodies if b.startswith(_FAIL_MARK) and FAIL_LINE in b]
        causes = causes[-MAX_FAILURES:]
        others = sum(1 for b in bodies if not b.startswith("<!-- sca-"))
        try:
            prs = [p for p in self._linked_prs() if number in linked_issues(p)]
        except (GhFailed, subprocess.TimeoutExpired, ValueError):
            log.exception("이슈 #%s 연결 PR 을 읽지 못해 PR 없이 진단한다", number)
            prs = []
        found = diagnose(causes, prs)
        kinds = (_FAIL_MARK, _BLOCK_MARK, followup.RESET_MARK, followup.RETRY_MARK, followup.BACKOFF_MARK, DIAG_MARK)
        marked = [b for b in bodies if b.startswith(kinds)]
        if not (marked and marked[-1].startswith(DIAG_MARK)):
            lines = report(self.config.sid, found, causes, others, len(prs))
            issue_claim.post(self.ports.gh, number, "\n".join(lines))
            log.warning("이슈 #%s 진단: %s", number, found[0])
        return found

    def _linked_prs(self) -> list[dict[str, Any]]:
        fields = "number,state,body,headRefName,isCrossRepository,statusCheckRollup"
        cmd = ["pr", "list", "--repo", GH_REPO, "--state", "all", "--limit", "200", "--json", fields]
        found: list[dict[str, Any]] = json.loads(self.ports.gh(cmd))
        return found

    def _block(self, number: int) -> None:
        bodies = [c["body"] or "" for c in self._comments(number)]
        verdict, ground = self._diagnose(number, bodies)
        if verdict == "성공 기준 충족 가능":
            self._close_met(number, ground)
            return
        handled = {
            "방법 오류": lambda: self._retry_once(number, bodies, ground),
            "다른 결함": lambda: self._defer_to_defect(number, ground),
        }
        if not handled.get(verdict, lambda: False)():
            self._stop(number, ground)

    def _stop(self, number: int, ground: str) -> None:
        """Failing after the diagnosis is no owner matter: wait longer each time and let other issues go on."""
        seconds = followup.backoff_wait([c["body"] or "" for c in self._comments(number)])
        issue_claim.post(self.ports.gh, number, followup.backoff_comment(self.config.sid, seconds, ground))
        log.warning("이슈 #%s 는 %d초 뒤에 다시 시도", number, seconds)
        self._release(number, NEXT_BACKOFF)

    def _backing_off(self, number: int) -> bool:
        return followup.retry_at(self._comments(number)) > self.ports.time()

    def _close_met(self, number: int, ground: str) -> None:
        issue_claim.post(self.ports.gh, number, followup.closing_comment(self.config.sid, ground))
        self.ports.gh(["issue", "close", str(number), "--repo", GH_REPO, "--reason", "completed"])
        log.info("이슈 #%s 는 진단에 따라 종결", number)
        self._release(number, "")

    def _retry_once(self, number: int, bodies: list[str], ground: str) -> bool:
        """A wrong method is retried once per block, with the diagnosis in the issue file."""
        if not (body := followup.retry_comment(self.config.sid, bodies, ground)):
            return False
        issue_claim.post(self.ports.gh, number, body)
        log.info("이슈 #%s 는 진단을 반영해 다시 시도", number)
        self._release(number, NEXT_RETRY)
        return True

    def _defer_to_defect(self, number: int, ground: str) -> bool:
        """Files the defect as its own issue unless one is open, and holds this issue until it closes."""
        issues = self.open_issues()
        own = next((i for i in issues if i["number"] == number), {})
        if followup.is_defect(own.get("body") or ""):
            return False
        found = followup.find_defect(issues, number, ground)
        found = found or followup.file_defect(self.ports.gh, GH_REPO, number, ground, names(own))
        issue_claim.post(self.ports.gh, number, followup.defer_comment(self.config.sid, found, ground))
        log.info("이슈 #%s 는 결함 이슈 #%s 를 기다린다", number, found)
        self._release(number, NEXT_DEFECT)
        return True

    def _awaits_defect(self, number: int, open_numbers: set[int]) -> int:
        """The latest deferral of this issue names a defect issue that is still open; 0 when none."""
        found = followup.deferred_to([c["body"] or "" for c in self._comments(number)])
        return found if found in open_numbers else 0

    def _awaits_issue(self, number: int, open_numbers: set[int]) -> int:
        return issue_linger.awaited(number, open_numbers, lambda n: [c["body"] or "" for c in self._comments(n)])

    # -- preview

    def dry_run(self) -> None:
        """Prints what a round would pick. Reads only."""
        issues = self.open_issues()
        mine = [i["number"] for i in self._mine(issues)]
        waiting = waiting_issues(self._open_prs(), self.ports.time()) | issue_triage.held_back(issues)
        head = self.ports.head()
        open_numbers = {i["number"] for i in issues}
        order = [
            i["number"] for i in candidates(issues, waiting, self._revivable(issues))
            if not self._awaits_deploy(i["number"], head) and not self._awaits_defect(i["number"], open_numbers)
        ]
        new = [t.number for t in issue_triage.Triage(self.ports.gh, self.config.sid).unmarked(issues)]
        print(f"[예행] wip {wip_count(issues)}/{WIP_CAP}")
        print("[예행] 재개 대상: " + (" ".join(f"#{n}" for n in mine) or "없음"))
        print("[예행] 점검 대상: " + (" ".join(f"#{n}" for n in new) or "없음"))
        print("[예행] 고를 순서: " + (" ".join(f"#{n}" for n in order) or "없음"))


def wait_child(proc: subprocess.Popen[bytes], seconds: float) -> None:
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=seconds)


def checkout_head(checkout: Path) -> str:
    cmd = ["git", "-C", str(checkout), "rev-parse", "HEAD"]
    return subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60).stdout.strip()


def checkout_contains(checkout: Path, head: str, commit: str) -> bool:
    """False also for a commit this checkout has not fetched."""
    cmd = ["git", "-C", str(checkout), "merge-base", "--is-ancestor", commit, head]
    return subprocess.run(cmd, capture_output=True, check=False, timeout=60).returncode == 0


def install_signals(manager: Manager) -> None:
    def handle(_signum: int, _frame: object) -> None:
        manager.stop()

    signal.signal(signal.SIGTERM, handle)
    signal.signal(signal.SIGINT, handle)


def build_manager(state_dir: Path, env: Mapping[str, str]) -> Manager:
    checkout = Path(__file__).resolve().parents[1]
    config = Config(
        alias=env.get(HOST_ENV, ""), checkout=checkout, state_dir=state_dir,
        claude=claude_executable(None, env), env=env,
    )
    ports = Ports(
        gh=gh_or_fail, clock=time.monotonic, time=time.time, sleep=time.sleep, wait=wait_child,
        head=lambda: checkout_head(checkout), contains=lambda head, commit: checkout_contains(checkout, head, commit),
        workspace=(ws := GitWorkspace(checkout, state_dir / "worktrees")), sweep=ws.sweep,
        jitter=lambda limit: random.uniform(0, limit),
        triage=issue_triage.Triage(gh_or_fail, config.sid).run,
    )
    return Manager(config, ports)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--state-dir", type=Path, default=MANAGER_HEARTBEAT.parent)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [issue-manager] %(message)s")

    manager = build_manager(args.state_dir, os.environ)
    if args.dry_run:
        manager.dry_run()
        return 0
    if not issue_claim._HOST_ALIAS.fullmatch(manager.config.alias):
        print(f"{HOST_ENV} 에 32자 이하 영문·숫자·- 값을 준다", file=sys.stderr)
        return 2
    with single_instance(args.state_dir) as alone:
        if not alone:
            print("다른 이슈 매니저가 이미 돌고 있다", file=sys.stderr)
            return 1
        install_signals(manager)
        if not args.once:
            return manager.serve()
        manager.reap_orphan()
        manager.round()
        return 0


if __name__ == "__main__":
    sys.exit(main())
