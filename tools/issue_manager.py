#!/usr/bin/env python3
"""Run GitHub issues, each through a fresh claude session, forever.

    tools/issue_manager.py [--dry-run] [--once] [--state-dir DIR]

One round: check, resume an issue this host still holds, else look over what is new (issue_triage.py), pick
and claim one, run claude while renewing the claim, judge the result from GitHub, rest. Up to SCA_CONCURRENT_RUNS
claimed issues run side by side (issue_slots.py). Needs SCA_HOST_ALIAS.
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
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

import issue_claim
import issue_closure
import issue_followup as followup
import issue_host
import issue_linger
import issue_prs
import issue_slots
import issue_stall
import issue_triage
import issue_waiting
from issue_claim import HOST_ENV, HOST_PREFIX, SESSION_ENV, GhFailed, gh_or_fail
from issue_diagnosis import DIAG_MARK, FAIL_LINE, diagnose, report
from issue_host import FetchFailed, GitWorkspace, child_record, private_file, read_record, single_instance, start_time
from issue_pick import (
    BLOCKED,
    PRIORITIES,
    abandonable,
    candidates,
    names,
    overlap_note,
    overlaps,
    priority,
    scope_files,
    wip_count,
)
from issue_ports import Config, Deferred, Ports, Run, Unit
from issue_prompt import PROMPT
from issue_prs import THREADS_QUERY, is_waiting, linked_issues, pr_notes, pr_progress, waiting_issues
from issue_waiting import Wait
from owner_report import GH_REPO, MANAGER_HEARTBEAT, OWNER_ACTION, TRUSTED, WIP_LABEL
from pytest_workers import RUNS_ENV, concurrent_runs

from slack_cli_agent.core.oneshot_claude import claude_executable
from slack_cli_agent.core.timezones import KST
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.claude_limit_reset import MAX_COOLDOWN_SEC, reset_epoch
from slack_cli_agent.engine.claude_result import result_event
from slack_cli_agent.storage.atomic_file import write_text_atomic

# Moved to issue_pick and issue_ports; tests and callers still read them here.
__all__ = [
    "BLOCKED", "PRIORITIES", "Config", "Deferred", "Manager", "Ports", "Run", "Unit",
    "abandonable", "candidates", "names", "priority", "wip_count",
]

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
# Ends a pick or a run without counting against the issue.
_DEFERRALS = (Deferred, FetchFailed, GhFailed, subprocess.TimeoutExpired)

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


class Manager:
    def __init__(self, config: Config, ports: Ports) -> None:
        self.config, self.ports = config, ports
        self.stopping = False
        # Claims this process holds, and the units made from them that have not ended.
        self._claims: set[int] = set()
        self._running: dict[int, Unit] = {}
        # The issue the latest pick took on for a stall, and why.
        self._stall: tuple[int, str] | None = None
        # Whether the latest pick was put off by a failure or a limit, not just empty.
        self._put_off = False
        self._backoff = 0.0
        self._stamping = False
        self._stamped = float("-inf")
        self._stalls_file = config.state_dir / "stalls.json"
        self._claim_env = {"CLAUDECODE": "1", SESSION_ENV: config.sid, HOST_ENV: config.alias}

    # -- loop

    def stop(self) -> None:
        self.stopping = True

    def serve(self) -> int:
        self._count_crash(self.reap_orphan())
        self._stamping = True
        return issue_slots.serve(issue_slots.Daemon(
            self.config, self.ports, stopping=lambda: self.stopping, next_unit=self.next_unit,
            run_unit=self.run_unit, backoff=self._next_backoff, stamp=self._stamp, put_off=lambda: self._put_off,
        ))

    def _count_crash(self, numbers: list[int]) -> None:
        """A daemon that died with a run in flight counts as a failed attempt; a signal or a new checkout never does."""
        for number in numbers:
            try:
                if issue_claim.read_issue(self.ports.gh, number)[0] == "open":
                    self._fail(number, "데몬 비정상 종료")
            except (GhFailed, subprocess.TimeoutExpired):
                log.exception("이슈 #%s 의 비정상 종료를 기록하지 못했다", number)

    def _stamp(self) -> None:
        """Tells the report that the serving loop is alive, however long the runs in flight take."""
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
        unit, rest = self.next_unit()
        return rest if unit is None else self.run_unit(unit)

    def next_unit(self) -> tuple[Unit | None, float]:
        """Claims the next issue to work on; without one, the seconds to rest."""
        self._stamped = float("-inf")
        self._stamp()
        self._stall = None
        self._put_off = False
        try:
            issue, rest = self._next_issue()
        except _DEFERRALS as exc:
            # A stop keeps every claim for the next start, also those of runs that have already ended.
            if self.stopping:
                return None, 0
            self._put_off = True
            return None, self._postpone(exc, self._claims.copy() - set(self._running))
        if issue is None:
            return None, rest
        number = issue["number"]
        stall = self._stall[1] if self._stall and self._stall[0] == number else ""
        unit = self._running[number] = Unit(issue, stall)
        return unit, rest

    def run_unit(self, unit: Unit) -> float:
        """Runs one claimed issue to its judgement; returns the seconds to rest. Touches no other unit."""
        try:
            return self._work(unit)
        except _DEFERRALS as exc:
            return self._postpone(exc, self._claims & {unit.number})
        finally:
            self._running.pop(unit.number, None)

    def _postpone(self, exc: Exception, claimed: set[int]) -> float:
        until = exc.until if isinstance(exc, Deferred) else None
        delay = max(until - self.ports.time(), MIN_GAP_SEC) if until else self._next_backoff()
        log.warning("회차를 미룬다 (%s), %d초 뒤 다시 한다", type(exc).__name__ if not str(exc) else exc, delay)
        for number in claimed:
            self._release(number, NEXT_DEFERRED)
        return delay

    def _next_issue(self) -> tuple[dict[str, Any] | None, float]:
        if not shutil.which(self.config.claude):
            raise Deferred("claude 실행 파일이 없다")
        issue_host.guard_quietly(self.ports.ensure_hooks)
        issue_stall.settle(self._stalls_file, self.ports.gh, self.config.sid, self._comments, self.open_issues)
        # A run may close its issue before it ends, so its worktree is kept as if the issue were open.
        issue_host.sweep_quietly(
            self.ports.sweep, lambda: {int(i["number"]) for i in self.open_issues()} | set(self._running),
        )
        if issue := self._resume():
            return issue, 0
        busy = self._triage()
        if self.stopping:
            return None, 0
        return self._claim_next(busy)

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
        fields = "number,body,headRefName,headRefOid,isCrossRepository,isDraft,autoMergeRequest,mergeable"
        cmd = ["pr", "list", "--repo", GH_REPO, "--state", "open", "--limit", "200"]
        cmd += ["--json", f"{fields},statusCheckRollup"]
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
        self._claims.discard(number)

    # -- picking

    def _mine(self, issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
        wanted = {WIP_LABEL, HOST_PREFIX + self.config.alias}
        return [i for i in issues if names(i) >= wanted and i["author_association"] in TRUSTED]

    def _resume(self) -> dict[str, Any] | None:
        for issue in self._mine(self.open_issues()):
            number = issue["number"]
            if number in self._running:
                continue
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
            self._claims.add(number)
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
        for issue in abandonable(issues, waiting):
            if self._unsuited(issue) or self._awaits_deploy(issue["number"], self.ports.head()):
                continue
            if self._claim(issue["number"]):
                log.info("이슈 #%s 를 갱신이 끊긴 세션에서 이어받는다", issue["number"])
                return issue
        return None

    def _claim_next(self, busy: set[int]) -> tuple[dict[str, Any] | None, float]:
        # Memory only gates a run beside others: a small host must still get its single run.
        if issue_host.short_of_disk(self.ports.free_bytes()) or (
            self._running and issue_host.short_of_memory(self.ports.available_memory())
        ):
            return None, IDLE_SEC
        issues = self.open_issues()
        prs = self._open_prs()
        waiting = waiting_issues(prs, self.ports.time()) | busy | issue_triage.held_back(issues) | set(self._running)
        # Before the cap: a takeover does not add to the count.
        if left := self._take_over(issues, waiting):
            return left, 0
        if wip_count(issues) >= WIP_CAP:
            log.info("wip 가 상한 %d건이다", WIP_CAP)
            stalled = self._log_waits(issues, prs, busy)
            if front := self._take_stalled(issues, stalled, busy):
                return front, 0
            return None, IDLE_SEC
        for issue in self._apart_first(candidates(issues, waiting, self._revivable(issues)), issues, prs):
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

    def _apart_first(
        self, found: list[dict[str, Any]], issues: list[dict[str, Any]], prs: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Within one priority, issues that share no file with work in progress come first."""
        files = self._changed_files(found, prs)
        return sorted(found, key=lambda i: (priority(i), bool(overlaps(i, issues, prs, files))))

    def _changed_files(self, wanted: list[dict[str, Any]], prs: list[dict[str, Any]]) -> dict[int, set[str]]:
        """Empty when it cannot be read: overlap only orders the work and never stops it."""
        if not prs or not any(scope_files(i["body"]) for i in wanted):
            return {}
        try:
            return issue_prs.changed_files(self.ports.gh)
        except (GhFailed, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as exc:
            log.warning("열린 PR 의 변경 파일을 읽지 못해 겹침 판정에서 뺀다: %s", exc)
            return {}

    def _overlap_notes(self, issue: dict[str, Any], prs: list[dict[str, Any]]) -> list[str]:
        if not scope_files(issue["body"]):
            return []
        try:
            issues = self.open_issues()
        except (GhFailed, subprocess.TimeoutExpired, ValueError) as exc:
            log.warning("진행 중인 이슈를 읽지 못해 겹침 판정에서 뺀다: %s", exc)
            issues = []
        found = overlaps(issue, issues, prs, self._changed_files([issue], prs))
        if not found:
            return []
        shared = "; ".join(f"{who} ({', '.join(paths)})" for who, paths in found.items())
        log.info("이슈 #%s 와 같은 파일을 고치는 작업: %s", issue["number"], shared)
        return [overlap_note(found)]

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
            if i["number"] in stalled and i["number"] not in busy | set(self._running)
            and i["author_association"] in TRUSTED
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
            # It ran out after this round tried to take it over; the next round takes it.
            return Wait("lease 가 만료돼 다음 회차의 이어받기를 기다린다", ends=True)
        if wip_count(issues) >= WIP_CAP:
            busy_slots = tuple(i["number"] for i in issues if WIP_LABEL in names(i) and "epic" not in names(i))
            return Wait(f"동시 진행 상한 {WIP_CAP}건", blockers=busy_slots, any_one=True)
        if held and held.sid != self.config.sid:
            # Only a lease runs out.
            return Wait(f"남은 claim 표식 (세션 {held.sid})", ends=held.lease)
        return Wait("알 수 없는 이유")

    # -- running

    def _work(self, unit: Unit) -> float:
        number = unit.number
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
        context = self._write_context(unit, prs)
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

    def _write_context(self, unit: Unit, prs: list[dict[str, Any]]) -> Path:
        issue, number = unit.issue, unit.number
        parts = [f"# 이슈 #{number}", issue.get("body") or ""]
        parts += [f"---\n{c['body']}" for c in self._comments(number)]
        parts += pr_notes(number, prs, self.ports.time())
        parts += self._overlap_notes(issue, prs)
        if unit.stall:
            parts.append(issue_stall.note(unit.stall))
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
        name = f"issue-{number}-{session}"
        out = self._log_file(name, ".json")
        run = self._spawn(cmd, workdir, name, lambda proc: self._watch(number, proc, out))
        log.info("이슈 #%s claude 종료 (%s, 종료 코드 %s)", number, run.end, run.returncode)
        return run

    def _log_file(self, name: str, suffix: str) -> Path:
        return (self.config.state_dir / "logs" / name).with_suffix(suffix)

    def _spawn(
        self, cmd: list[str], cwd: Path, name: str, watch: Callable[[subprocess.Popen[bytes]], str],
        stdin: Path = Path(os.devnull),
    ) -> Run:
        env = {k: v for k, v in self.config.env.items() if k not in _DROPPED_ENV}
        tmp = issue_host.run_tmp(self.config.state_dir, name)
        env |= {SESSION_ENV: self.config.sid, HOST_ENV: self.config.alias, "TMPDIR": str(tmp)}
        env[RUNS_ENV] = str(self.config.runs)
        out, err = self._log_file(name, ".json"), self._log_file(name, ".err")
        record = issue_host.record_path(self.config.state_dir, name)
        with (
            stdin.open("rb") as given, os.fdopen(private_file(out), "wb") as stdout,
            os.fdopen(private_file(err), "wb") as stderr,
        ):
            proc = subprocess.Popen(
                cmd, cwd=cwd, env=env, stdin=given, stdout=stdout, stderr=stderr, start_new_session=True,
            )
            try:
                write_text_atomic(record, json.dumps(child_record(proc.pid, name)))
                end = watch(proc)
            finally:
                self._terminate_group(proc.pid, proc)
                issue_host.finish_run(record, tmp)
        return Run(end, out.read_text(errors="replace"), err.read_text(errors="replace"), proc.returncode)

    def _watch(self, number: int, proc: subprocess.Popen[bytes], stdout: Path) -> str:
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
            if not answered_at and issue_linger.answered(stdout):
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

    def reap_orphan(self) -> list[int]:
        """Ends the children a killed daemon left, guarding against a reused pid. Returns their issues."""
        numbers, alive = [], set()
        for record in issue_host.child_records(self.config.state_dir):
            pgid, started, number = read_record(record)
            if pgid > 1 and started and start_time(pgid) == started:
                log.warning("남아 있던 claude 프로세스 그룹을 끝낸다")
                self._terminate_group(pgid, None)
            if pgid > 1 and start_time(pgid) == started:
                alive.add(issue_host.run_name(record))
            record.unlink(missing_ok=True)
            if number:
                numbers.append(number)
        issue_host.sweep_run_tmp(self.config.state_dir, alive)
        return numbers

    def _terminate_group(self, pgid: int, proc: subprocess.Popen[bytes] | None) -> None:
        issue_host.terminate_group(pgid, proc, self.ports.clock, self.ports.sleep, GRACE_SEC)

    # -- judging

    def _judge(self, number: int, run: Run, head: str) -> None:
        """GitHub state decides; the claude output only tells a limit or login failure apart."""
        state, labels = issue_claim.read_issue(self.ports.gh, number)
        if state != "open":
            reason = issue_closure.reopen(self.ports.gh, number)
            log.info("이슈 #%s %s", number, f"다시 엶: {reason}" if reason else "종결")
            self._release(number, NEXT_RETRY if reason else "")
        elif BLOCKED in labels:
            self._release(number, NEXT_BLOCKED)
        elif run.end == "lost" and WIP_LABEL in labels:
            log.warning("이슈 #%s 는 더 이상 이 세션의 것이 아니다", number)
            self._claims.discard(number)
        elif run.end == "renew_dead":
            raise Deferred("claim 갱신에 계속 실패했다")
        else:
            self._judge_open(number, run, head, labels)

    def _judge_open(self, number: int, run: Run, head: str, labels: set[str]) -> None:
        if run.end == "exited":
            self._raise_if_interrupted(run)
        prs = self._open_prs()
        if run.end in ("exited", "lingering"):
            prs = [self._armed(number, pr) for pr in prs]
        if number in waiting_issues(prs, self.ports.time()):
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

    def _armed(self, number: int, pr: dict[str, Any]) -> dict[str, Any]:
        """Sets auto merge on a PR the run left without it, else nothing would ever merge it."""
        own = pr["headRefName"] == f"{issue_host.BRANCH_PREFIX}{number}" and not pr["isCrossRepository"]
        if not own or not issue_prs.is_unarmed(pr) or self._claim_tool("check", str(number)) != issue_claim.OK:
            return pr
        try:
            issue_prs.arm(self.ports.gh, pr)
        except (GhFailed, subprocess.TimeoutExpired) as exc:
            log.warning("PR #%s 에 자동 머지를 걸지 못했다: %s", pr["number"], exc)
            return pr
        log.info("PR #%s 에 자동 머지가 꺼져 있어 다시 걸었다", pr["number"])
        return {**pr, "autoMergeRequest": {"enabledAt": datetime.fromtimestamp(self.ports.time(), UTC).isoformat()}}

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
            now = self.ports.time()
            reset = reset_epoch(limit.detail, now)
            # A weekly reset days away would sleep through an account swap made by hand.
            if reset is not None and reset - now > MAX_COOLDOWN_SEC:
                reset = None
            raise Deferred("claude 사용 한도", reset)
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


def install_signals(manager: Manager) -> None:
    def handle(_signum: int, _frame: object) -> None:
        manager.stop()

    signal.signal(signal.SIGTERM, handle)
    signal.signal(signal.SIGINT, handle)


def build_manager(state_dir: Path, env: Mapping[str, str]) -> Manager:
    checkout = Path(__file__).resolve().parents[1]
    config = Config(
        alias=env.get(HOST_ENV, ""), checkout=checkout, state_dir=state_dir,
        claude=claude_executable(None, env), env=env, runs=concurrent_runs(env),
    )
    ports = Ports(
        gh=gh_or_fail, clock=time.monotonic, time=time.time, sleep=time.sleep, wait=wait_child,
        head=lambda: issue_host.checkout_head(checkout), contains=partial(issue_host.checkout_contains, checkout),
        workspace=(ws := GitWorkspace(checkout, state_dir / "worktrees", gh_or_fail)), sweep=ws.sweep,
        free_bytes=lambda: issue_host.free_bytes(state_dir), available_memory=issue_host.available_memory,
        ensure_hooks=partial(issue_host.ensure_hooks_path, checkout),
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
