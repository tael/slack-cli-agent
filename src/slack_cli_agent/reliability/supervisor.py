"""Supervisor that carries out a turn's apply request.

A turn can't restart its own bot (reliability/restart.py), so it leaves an
apply-request marker. This loop runs as its own launchd job, outside any
turn's sandbox: it claims the marker by renaming it to apply-running,
runs the pre-restart check if one is configured, kickstarts every service,
and judges success by PID replacement. When nothing is left
serving it runs the rollback step, if one is configured, and starts the
services again. The outcome goes to the owner's DM.

It also writes the request itself when the install checkout moves on main,
since not every bot sharing an editable install restarts after an update.
That request waits until no job is running, so an update doesn't cut a turn
short; past a ceiling it is written anyway, so a busy bot still updates.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from ..storage.atomic_file import write_text_atomic
from .bootrecord import read_boot_record
from .canary import (
    STARTED,
    UNKNOWN,
    CanaryRecord,
    CanaryResult,
    canary_due,
    canary_warning,
    read_canary_record,
    write_canary_record,
)
from .deploytarget import read_deploy_target
from .gitcheckout import GitRunner, git_in, head_and_dirty
from .gitcheckout import install_root as install_root
from .restart import ApplyRequest, restart_confirmed, should_rollback

log = logging.getLogger(__name__)

#: A marker this young may still be mid-write.
APPLY_REQUEST_GRACE_SEC = 15.0
#: An apply-running older than this was left by a supervisor that died
#: mid-restart, and is claimed again.
APPLY_RUN_TTL_SEC = 900.0
#: kickstart -k makes the worker drain in-flight work before it exits, so this
#: exceeds launchd's ExitTimeOut.
CONFIRM_TIMEOUT_SEC = 400.0
CHECK_TAIL_LINES = 15
#: #: An ingress restart also ends that process's review threads. A row in the in-progress state
#: newer than this defers the restart.
REVIEW_ACTIVE_SEC = 1800.0
INSTALL_CHECK_SEC = 60.0
#: How long an install update waits for the worker to have no running job
#: before it asks for the restart anyway.
RESTART_IDLE_MAX_WAIT_SEC = 1800.0
#: Slack errors meaning the bot's token cannot post in the marker's thread at
#: all. Retrying or a traceback adds nothing: the thread belongs elsewhere.
UNREACHABLE_THREAD_ERRORS = frozenset(
    {"channel_not_found", "not_in_channel", "is_archived", "thread_not_found", "message_not_found"}
)


def _slack_error_code(exc: BaseException) -> str:
    """The `error` field of a Slack API error response, or "" for anything else."""
    getter = getattr(getattr(exc, "response", None), "get", None)
    if not callable(getter):
        return ""
    return str(getter("error") or "")


def _unreachable_thread(exc: BaseException) -> bool:
    return _slack_error_code(exc) in UNREACHABLE_THREAD_ERRORS

@dataclass(frozen=True)
class Service:
    label: str
    pid_path: Path
    boot_path: Path | None = None


def read_pid(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def active_reviews(db_path: Path, *, now: float, window_sec: float = REVIEW_ACTIVE_SEC) -> int:
    """Counts reviews still marked in progress. Read-only; a missing or
    unreadable database counts as none, so it never blocks a restart."""
    if not db_path.exists():
        return 0
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT result FROM reviews WHERE at >= ?", (now - window_sec,)
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return 0
    count = 0
    for (raw,) in rows:
        try:
            if json.loads(raw).get("status") == "진행":
                count += 1
        except (TypeError, ValueError, AttributeError):
            continue
    return count


def running_jobs(db_path: Path, *, now: float, stale_sec: float) -> int:
    """Counts jobs a worker is handling right now. Read-only.

    A RUNNING row whose heartbeat stopped belongs to a dead worker and is
    left to stale reclaim, so it does not hold an update back. A missing or
    unreadable database counts as none, the same as active_reviews.
    """
    if not db_path.exists():
        return 0
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status = 'RUNNING'"
                " AND COALESCE(heartbeat_ts, started_at, 0) >= ?",
                (now - stale_sec,),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return 0
    return int(row[0]) if row else 0


@dataclass
class _PendingUpdate:
    """An install update seen on main, waiting for an idle worker."""

    head: str
    since: float
    logged: bool = False


@dataclass(frozen=True)
class _UpdateNotes:
    """Patch notes worked out when the update request was written."""

    old: str
    new: str
    lines: tuple[str, ...]


class ApplySupervisor:
    def __init__(
        self,
        *,
        request_path: Path,
        running_path: Path,
        services: Sequence[Service],
        kickstart: Callable[[str], bool],
        alive: Callable[[str], bool],
        notify: Callable[[str], object],
        busy: Callable[[], int] = lambda: 0,
        rollback: Callable[[], bool] | None = None,
        check: Callable[[], tuple[bool, str]] | None = None,
        now: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        grace_sec: float = APPLY_REQUEST_GRACE_SEC,
        run_ttl_sec: float = APPLY_RUN_TTL_SEC,
        confirm_timeout_sec: float = CONFIRM_TIMEOUT_SEC,
        poll_sec: float = 1.0,
        install_dir: Path | None = None,
        auto_apply: bool = True,
        git: GitRunner | None = None,
        install_check_sec: float = INSTALL_CHECK_SEC,
        inflight: Callable[[], int] = lambda: 0,
        idle_max_wait_sec: float = RESTART_IDLE_MAX_WAIT_SEC,
        notify_thread: Callable[[str, str, str], object] | None = None,
        deploy_target_path: Path | None = None,
        dev_dir: Path | None = None,
        dev_git: GitRunner | None = None,
        canary: Callable[[str], CanaryResult] | None = None,
        canary_record_path: Path | None = None,
    ) -> None:
        self._request = request_path
        self._running = running_path
        self._services = tuple(services)
        self._kickstart = kickstart
        self._alive = alive
        self._notify = notify
        self._busy = busy
        self._rollback = rollback
        self._check = check
        self._check_tail = ""
        self._now = now
        self._sleep = sleep
        self._grace = grace_sec
        self._ttl = run_ttl_sec
        self._timeout = confirm_timeout_sec
        self._poll = poll_sec
        self._notify_thread = notify_thread
        # Separate from _git: confirming what a restart loaded must work with
        # auto_apply off.
        self._head_git: GitRunner | None = (
            (git or git_in(install_dir)) if install_dir is not None else None
        )
        self._expected_head = ""
        self._applied = ""
        self._target_path = deploy_target_path
        self._dev_dir = dev_dir
        self._dev_git: GitRunner | None = dev_git or (git_in(dev_dir) if dev_dir else None)
        self._warnings: list[str] = []
        self._canary = canary
        self._canary_record_path = canary_record_path
        self._deferred_told: float | None = None
        self._git = None
        if auto_apply and install_dir is not None:
            self._git = git or git_in(install_dir)
        self._install_every = install_check_sec
        self._install_checked = self._now()
        self._baseline = self._git(["rev-parse", "HEAD"]) if self._git else None
        self._inflight = inflight
        self._idle_max_wait = idle_max_wait_sec
        self._update: _PendingUpdate | None = None
        self._patch_notes: Callable[[GitRunner, str, str], list[str]] | None = None
        self._notes: _UpdateNotes | None = None

    def set_patch_notes(self, builder: Callable[[GitRunner, str, str], list[str]] | None) -> None:
        """Sets the patch note builder; kept out of __init__ to hold its argument count."""
        self._patch_notes = builder

    def tick(self) -> str | None:
        """One pass. Returns the outcome, or None when there was nothing to do."""
        self._watch_install()
        if not self._due():
            return None
        reviews = self._busy()
        if reviews:
            log.info("진행 중 점검 %d건. 재기동을 미룬다", reviews)
            self._tell_deferred()
            return "deferred"
        request = self._claim()
        if request is None:
            return None
        self._applied = ""
        self._warnings = []
        try:
            outcome = "check_failed" if not self._checked() else self._apply()
        finally:
            # Only apply-running: a request written while this ran is the next
            # restart, and deleting it would drop it silently.
            self._running.unlink(missing_ok=True)
        self._report(outcome, request)
        return outcome

    def run_forever(self, stopping: Callable[[], bool], interval_sec: float = 5.0) -> None:
        while not stopping():
            try:
                self.tick()
            except Exception:
                log.exception("재기동 감독 회차 실패")
            self._sleep(interval_sec)

    def _watch_install(self) -> None:
        """Requests a restart when the install checkout moved on main.

        Bots sharing one editable install don't all restart after an update;
        without this a worker keeps the code it booted with while hook
        scripts already run the new code. Off a main branch a turn may be
        editing the checkout, so nothing is requested and the baseline is
        kept until main is back.

        The request waits for a moment with no running job. Writing it makes
        the worker stop claiming, and the kickstart's TERM kills a turn that
        outlasts the shutdown grace, which then reruns from scratch.
        """
        if self._git is None:
            return
        if self._now() - self._install_checked >= self._install_every:
            self._install_checked = self._now()
            self._detect_install_change()
        if self._update is not None:
            self._request_when_idle()

    def _eligible_head(self) -> str | None:
        """HEAD when the checkout is on main with no tracked change, else None."""
        head = self._git(["rev-parse", "HEAD"]) if self._git else None
        if not head or self._git is None:
            return None
        if self._git(["rev-parse", "--abbrev-ref", "HEAD"]) != "main":
            return None
        if self._git(["status", "--porcelain", "--untracked-files=no"]) != "":
            return None
        return head

    def _markers_present(self) -> bool:
        return self._request.exists() or self._running.exists()

    def _detect_install_change(self) -> None:
        assert self._git is not None
        head = self._git(["rev-parse", "HEAD"])
        if not head:
            return
        if self._baseline is None:
            self._baseline = head
            return
        if head == self._baseline:
            if self._update is not None:
                log.info("설치본이 기동 때 HEAD 로 돌아와 갱신 재기동을 거둔다")
                self._update = None
            return
        if self._eligible_head() != head:
            # Off main or dirty: the same as before, nothing is requested
            # until main is back. The wait ceiling starts over from there.
            self._update = None
            return
        if self._markers_present():
            # That restart loads this HEAD too, unless it began before the
            # commit; a second restart for it would only drain the worker again.
            self._baseline = head
            self._update = None
            return
        if self._update is None:
            self._update = _PendingUpdate(head=head, since=self._now())
        else:
            self._update = _PendingUpdate(
                head=head, since=self._update.since, logged=self._update.logged
            )

    def _request_when_idle(self) -> None:
        update = self._update
        assert update is not None
        if self._markers_present():
            self._baseline = update.head
            self._update = None
            return
        try:
            running = self._inflight()
        except Exception:
            # Unknown counts as busy; the ceiling still bounds the wait.
            log.exception("진행 중 작업 수 조회 실패")
            running = 1
        waited = self._now() - update.since
        if running > 0 and waited < self._idle_max_wait:
            if not update.logged:
                log.info(
                    "진행 중 작업 %d건, 설치본 갱신 재기동을 유휴 때까지 미룬다 (최대 %.0f초)",
                    running, self._idle_max_wait,
                )
                update.logged = True
            return
        # Checked again here: the checkout may have left main since detection.
        head = self._eligible_head()
        if head is None or head == self._baseline:
            return
        assert self._baseline is not None
        note = f"설치본 갱신 {self._baseline[:7]} -> {head[:7]}"
        if running > 0:
            note += f" (진행 중 작업 {running}건, {waited:.0f}초 대기 상한 도달)"
        request = ApplyRequest(requested_at=self._now(), note=note)
        # Worked out before the marker so the restart report never waits on it.
        self._notes = self._make_notes(self._baseline, head)
        write_text_atomic(self._request, request.render())
        log.info("설치본 갱신 재기동 요청 : %s (%.0f초 대기)", note, waited)
        self._baseline = head
        self._update = None

    def _make_notes(self, old: str, new: str) -> _UpdateNotes | None:
        """Patch notes for old..new, or None; never raises."""
        if self._patch_notes is None or self._git is None:
            return None
        try:
            lines = self._patch_notes(self._git, old, new)
        except Exception:  # notes are optional; the restart goes on without them
            log.exception("패치노트 생성 실패, 기본 보고로 보낸다")
            return None
        return _UpdateNotes(old, new, tuple(lines)) if lines else None

    def _update_report(self, request: ApplyRequest, stamp: str) -> list[str] | None:
        """The patch-note report for a restarted install update, or None to use
        the plain report. Never raises."""
        notes = self._notes
        if notes is None or not request.note:
            return None
        first, _, _ = request.note.partition("\n")
        marker = f"설치본 갱신 {notes.old[:7]} -> {notes.new[:7]}"
        if not first.startswith(marker):
            return None
        try:
            lines = [f"*✨ 업데이트 완료 ({stamp[:11]})*", *(f"• {line}" for line in notes.lines)]
            lines.append("")
            if request.turn_id:
                lines.append(f"- 요청 턴 : {request.turn_id}")
            lines.append(f"- 변경 : {first.replace('->', '→')}")
        except Exception:  # fall back to the plain report
            log.exception("패치노트 보고 조립 실패")
            return None
        return lines

    def _age(self, path: Path) -> float | None:
        try:
            return self._now() - path.stat().st_mtime
        except OSError:
            return None

    def _changed_age(self, path: Path) -> float | None:
        """Time since the file was last written, renamed or touched.

        A rename keeps st_mtime, so a request another supervisor has just
        moved into apply-running still carries the request's age, which after
        a long review deferral exceeds the TTL.
        The rename does update st_ctime, so the newer of the two is used.
        """
        try:
            st = path.stat()
        except OSError:
            return None
        return self._now() - max(st.st_mtime, st.st_ctime)

    def _abandoned(self) -> bool:
        age = self._changed_age(self._running)
        return age is not None and age > self._ttl

    def _due(self) -> bool:
        if self._running.exists():
            return self._abandoned()
        request = self._age(self._request)
        return request is not None and request >= self._grace

    def _claim(self) -> ApplyRequest | None:
        """Renames atomically so two passes can't run the same restart.

        apply-running can appear between _due and here (another supervisor
        took the request while _busy ran). It is taken over only when it is
        still abandoned at this point; otherwise it is someone else's restart.
        """
        if self._running.exists():
            if not self._abandoned():
                return None
        else:
            try:
                self._request.replace(self._running)
            except OSError:
                return None
        try:
            text = self._running.read_text(encoding="utf-8")
        except OSError:
            return None
        stamp = self._now()
        os.utime(self._running, (stamp, stamp))
        return ApplyRequest.parse(text) or ApplyRequest(requested_at=stamp)

    def _tell_deferred(self) -> None:
        """Tells the requesting thread once per request that the restart waits."""
        if self._notify_thread is None:
            return
        try:
            request = ApplyRequest.parse(self._request.read_text(encoding="utf-8"))
        except OSError:
            return
        if request is None or self._deferred_told == request.requested_at:
            return
        target = request.requester()
        if target is None:
            return
        self._deferred_told = request.requested_at
        text = (
            "점검이 진행 중이라 재기동을 미뤘습니다. 끝나는 대로 재기동하고 결과를 알립니다. "
            "코드는 아직 반영되지 않았습니다."
        )
        try:
            self._notify_thread(target[0], target[1], text)
        except Exception as exc:
            if _unreachable_thread(exc):
                log.warning("재기동 지연 스레드 알림 건너뜀 : %s", _slack_error_code(exc))
                return
            log.exception("재기동 지연 스레드 알림 실패")

    def _commit_line(self, expected: str, dirty: bool) -> str:
        """One line on whether each restarted process booted the expected commit."""
        if not expected:
            return "적용 커밋 확인 불가 : 설치본 HEAD 를 알 수 없음"
        mismatched: list[str] = []
        unknown = ""
        changed = dirty
        for service in self._services:
            if service.boot_path is None:
                continue
            role = service.label.rsplit(".", 1)[-1]
            record = read_boot_record(service.boot_path)
            if record is None:
                unknown = unknown or f"{role} 기동 기록 없음"
            elif str(record.pid) != read_pid(service.pid_path):
                # A record of another process says nothing about this one.
                unknown = unknown or f"{role} 기동 기록이 현재 PID 와 다름"
            elif not record.head:
                unknown = unknown or f"{role} 기동 기록에 커밋 없음"
            elif record.head != expected:
                mismatched.append(f"{role}={record.head[:7]}")
            else:
                changed = changed or record.dirty
        if mismatched:
            log.warning("기동 커밋 불일치 : 기대 %s, %s", expected[:7], ", ".join(mismatched))
            return f"적용 커밋 불일치 : 기대 {expected[:7]}, 기동 {', '.join(mismatched)}"
        if unknown:
            return f"적용 커밋 확인 불가 : {unknown}"
        if not any(s.boot_path is not None for s in self._services):
            return "적용 커밋 확인 불가 : 기동 기록 경로 없음"
        return f"적용 커밋 : {expected[:7]}" + (" (작업 트리 변경 있음)" if changed else "")

    def _trunk_warning(self, booted: str) -> str:
        """One line when the commit that came up is not what the trunk has.

        main is the only branch a deploy takes, so what it points at is the
        code meant to be serving. The deploy target record only exists once a
        deploy has run; an install checkout left behind from the start is
        caught here and not by that one.
        """
        if self._dev_git is None or not booted:
            return ""
        basis = "main"
        head = self._dev_git(["rev-parse", "main"]) or ""
        if not head:
            basis = "origin/main"
            head = self._dev_git(["rev-parse", "origin/main"]) or ""
            if head:
                log.info(
                    "main 을 읽지 못해 마지막으로 받아 둔 origin/main 으로 비교한다 : %s",
                    self._dev_dir,
                )
        if not head:
            log.info("개발 체크아웃을 읽지 못해 main 비교를 건너뛴다 : %s", self._dev_dir)
            return ""
        if head == booted:
            return ""
        return (
            f"경고 : {basis} {head[:7]} 와 다른 커밋 {booted[:7]} 이 떴습니다."
            " scripts/deploy.sh 로 배포하세요"
        )

    def _target_warning(self, booted: str) -> str:
        """One line when what came up is not the commit the last deploy aimed
        at. The checkout and the process it started agree even when the
        checkout was never updated, so that pair cannot catch a skipped
        deploy on its own."""
        target = read_deploy_target(self._target_path)
        if target is None or not booted or target.head == booted:
            return ""
        where = f" ({target.source})" if target.source else ""
        return (
            f"경고 : 배포 대상 {target.head[:7]}{where} 과 다른 커밋이 떴습니다."
            " scripts/deploy.sh 로 배포합니다"
        )

    def _restart(self) -> bool:
        if self._head_git is not None:
            self._expected_head, expected_dirty = head_and_dirty(self._head_git)
        else:
            self._expected_head, expected_dirty = "", False
        before = {s.label: read_pid(s.pid_path) for s in self._services}
        for service in self._services:
            try:
                kicked = self._kickstart(service.label)
            except Exception:
                # Raising here would skip _report and drop the request silently.
                log.exception("kickstart 예외 : %s", service.label)
                kicked = False
            if not kicked:
                log.warning("kickstart 실패 : %s", service.label)
        deadline = self._now() + self._timeout
        while True:
            if all(
                restart_confirmed(
                    pid_before=before[s.label], pid_after=read_pid(s.pid_path), alive=self._alive
                )
                for s in self._services
            ):
                self._applied = self._commit_line(self._expected_head, expected_dirty)
                for warning in (
                    self._target_warning(self._expected_head),
                    self._trunk_warning(self._expected_head),
                ):
                    if warning:
                        self._warnings.append(warning)
                        log.warning("%s", warning)
                return True
            if self._now() >= deadline:
                return False
            self._sleep(self._poll)

    def _booted_expected(self, head: str) -> bool:
        """Whether every service that records its boot is running `head`."""
        records = [
            read_boot_record(s.boot_path) for s in self._services if s.boot_path is not None
        ]
        return bool(records) and all(r is not None and r.head == head for r in records)

    def _post_restart_canary(self) -> None:
        """Runs the post-deploy request once for a commit not checked before, and
        adds a warning line when it fails. Never raises and never changes the
        restart outcome: the restart already succeeded."""
        head, path = self._expected_head, self._canary_record_path
        if self._canary is None or path is None or not head:
            return
        if not self._booted_expected(head):
            log.info("기동 커밋이 기대와 달라 배포 뒤 시험 요청을 건너뛴다 : %s", head[:7])
            return
        if not canary_due(read_canary_record(path), head):
            return
        try:
            write_canary_record(path, CanaryRecord(head, STARTED, self._now()))
        except OSError:
            log.warning("배포 뒤 시험 요청 기록을 쓰지 못해 건너뛴다 : %s", path, exc_info=True)
            return
        try:
            result = self._canary(head)
        except Exception as exc:
            log.exception("배포 뒤 시험 요청 예외")
            result = CanaryResult(UNKNOWN, detail=f"{type(exc).__name__}")
        try:
            write_canary_record(path, CanaryRecord(head, result.status, self._now()))
        except OSError:
            log.warning("배포 뒤 시험 요청 결과 기록 실패 : %s", path, exc_info=True)
        log.info(
            "배포 뒤 시험 요청 : head=%s status=%s kind=%s elapsed=%.1f model=%s detail=%s",
            head[:7], result.status, result.kind, result.elapsed, result.model, result.detail,
        )
        warning = canary_warning(result, head)
        if warning:
            self._warnings.append(warning)
            log.warning("%s", warning)

    def _running_any(self) -> bool:
        return any(
            (pid := read_pid(s.pid_path)) is not None and self._alive(pid) for s in self._services
        )

    def _checked(self) -> bool:
        """Runs the check before anything is restarted. A failure leaves the
        running bot as it is: the new code has not been loaded yet."""
        self._check_tail = ""
        if self._check is None:
            return True
        try:
            ok, output = self._check()
        except Exception as exc:
            # Raising here would skip _report and drop the request silently.
            log.exception("재기동 전 점검 예외")
            ok, output = False, f"점검을 실행하지 못했습니다 : {exc}"
        if not ok:
            self._check_tail = "\n".join(output.strip().splitlines()[-CHECK_TAIL_LINES:])
        return ok

    def _apply(self) -> str:
        if self._restart():
            if self._expected_head:
                # This restart loaded that commit; leaving the baseline behind
                # would make the install watch ask for a second restart.
                self._baseline = self._expected_head
                self._update = None
            self._post_restart_canary()
            return "restarted"
        if not should_rollback(restarted=False, process_running=self._running_any()):
            return "failed_running"
        if self._rollback is None:
            return "failed_down"
        try:
            rolled = self._rollback()
        except Exception:
            # Same as kickstart: raising here would skip _report while the bot is down.
            log.exception("rollback 예외")
            rolled = False
        if not rolled:
            return "rollback_failed"
        return "rolled_back" if self._restart() else "rollback_failed"

    def _report(self, outcome: str, request: ApplyRequest) -> None:
        stamp = time.strftime("%m-%d %H:%M:%S", time.localtime(self._now()))
        head = {
            "check_failed": "점검 실패, 재기동하지 않았습니다",
            "restarted": "재기동 완료",
            "failed_running": "재기동 실패, 되돌리지 않았습니다",
            "failed_down": "재기동 실패, 되돌릴 수단이 없습니다",
            "rolled_back": "재기동 실패, 되돌렸습니다",
            "rollback_failed": "재기동 실패, 되돌려도 기동하지 못했습니다",
        }[outcome]
        detail = {
            "check_failed": "기존 프로세스가 그대로 돌고 있습니다. 점검 출력 끝부분을 붙입니다",
            "restarted": "새 PID 로 교체를 확인했습니다",
            "failed_running": "PID 가 바뀌지 않았고 기존 프로세스가 계속 돌고 있습니다",
            "failed_down": "돌고 있는 프로세스가 없습니다. 직접 확인이 필요합니다",
            "rolled_back": "되돌린 코드로 기동을 확인했습니다",
            "rollback_failed": "돌고 있는 프로세스가 없습니다. 직접 확인이 필요합니다",
        }[outcome]
        notes_lines = self._update_report(request, stamp) if outcome == "restarted" else None
        if notes_lines is not None:
            lines = notes_lines
        else:
            lines = [f"*{head}*", f"- 시각 : {stamp}", f"- 상태 : {detail}"]
            if request.turn_id:
                lines.append(f"- 요청 턴 : {request.turn_id}")
            if request.note:
                first, _, rest = request.note.partition("\n")
                lines.append(f"- 변경 : {first}")
                if rest.strip():
                    lines.append(rest.strip())
        if outcome == "check_failed" and self._check_tail:
            lines.append(f"```\n{self._check_tail}\n```")
        if self._applied:
            lines.append(f"- {self._applied}")
        lines.extend(f"- {warning}" for warning in self._warnings)
        try:
            self._notify("\n".join(lines))
        except Exception:
            log.exception("재기동 결과 알림 실패 : %s", outcome)
        self._report_thread(outcome, request, head, detail, stamp)
        log.info("재기동 결과 : %s", outcome)

    def _report_thread(
        self, outcome: str, request: ApplyRequest, head: str, detail: str, stamp: str
    ) -> None:
        """Posts the result where the request came from. request.note is left
        out: the marker's turn id is only conditionally trusted, so model-written
        text must not land in whatever channel it names."""
        target = request.requester()
        if self._notify_thread is None or target is None:
            return
        lines = [f"*재기동 요청 결과 : {head}*", f"- 시각 : {stamp}", f"- 상태 : {detail}"]
        if outcome == "rolled_back":
            lines.append("- 봇은 떴지만 요청한 변경은 적용되지 않았습니다")
        if self._applied:
            lines.append(f"- {self._applied}")
        lines.extend(f"- {warning}" for warning in self._warnings)
        try:
            self._notify_thread(target[0], target[1], "\n".join(lines))
        except Exception as exc:
            if _unreachable_thread(exc):
                # The marker named a thread this bot's token cannot see (another
                # bot's turn, a channel it left). The admin report already went out.
                log.warning(
                    "재기동 결과 스레드 알림 건너뜀 : %s (%s, %s:%s)",
                    outcome, _slack_error_code(exc), target[0], target[1],
                )
                return
            log.exception("재기동 결과 스레드 알림 실패 : %s", outcome)
