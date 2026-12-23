"""The `supervise` subcommand and the service, rollback and Slack hooks it hands the supervisor."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar, TextIO

from .cli_base import ProfileAwareCommand
from .config.profile import Profile
from .core.errors import AgentError
from .core.lifecycle import SignalRegister
from .core.source_state import installed_commit
from .reliability.gitcheckout import git_in, head_and_dirty, install_root
from .reliability.patch_notes import build_patch_notes
from .slack.credentials import (
    resolver_for,
)
from .slack.web_client import web_client

#: The supervisor holds apply-running while this runs; a marker older than APPLY_RUN_TTL_SEC
#: is claimed by another pass, so the run stays well under it.
CANARY_MAX_SEC = 240.0
CANARY_START_SLACK_SEC = 30.0


def _service_restart_argv(label: str) -> list[str]:
    # systemd has no label namespace, so the launchd label doubles as the unit
    # name and the units must be installed under that exact name.
    if sys.platform == "darwin":
        return ["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{label}"]
    return ["systemctl", "restart", f"{label}.service"]


def _kickstart(label: str) -> bool:
    import subprocess

    # A hung kickstart (worker drain, stuck launchd) or a missing service
    # manager is a failed kickstart: the supervisor then judges by PID and
    # reports it.
    argv = _service_restart_argv(label)
    try:
        done = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=420,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        logging.getLogger(__name__).warning("%s 재기동 실행 실패 : %s (%s)", argv[0], label, exc)
        return False
    return done.returncode == 0


def _run_rollback(argv: list[str]) -> bool:
    import subprocess

    # A hung or missing rollback command is a failed rollback, so the supervisor
    # still reports while nothing is serving.
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, timeout=600, check=False)
    except (subprocess.TimeoutExpired, OSError) as exc:
        logging.getLogger(__name__).warning("rollback 명령 실행 실패 : %s (%s)", argv, exc)
        return False
    return done.returncode == 0


def _run_check(argv: list[str]) -> tuple[bool, str]:
    import subprocess

    # A hung or missing check command fails the check, and the bot keeps
    # running the code it already loaded.
    try:
        done = subprocess.run(
            argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=600, check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"점검 명령 실행 실패 : {exc}"
    return done.returncode == 0, (done.stdout or "") + (done.stderr or "")


def _canary_runner(profile: Profile, args: argparse.Namespace, settings: Any) -> Callable[[str], Any] | None:
    """The post-deploy request as a child process, or None when the option is off."""
    if not settings.post_deploy_canary:
        return None
    from .reliability.canary import run_canary_process

    timeout = min(max(settings.post_deploy_canary_timeout_sec, 10.0), CANARY_MAX_SEC)
    argv = [sys.executable, "-m", "slack_cli_agent.cli", "canary", "--profile", profile.name,
            "--timeout", str(timeout), "--model", settings.post_deploy_canary_model]
    for directory in args.profile_dir or []:
        argv += ["--profile-dir", directory]

    def run(head: str) -> Any:
        # The sim refreshes its state copy before the request, so the child gets slack beyond its own timeout.
        return run_canary_process(argv, timeout_sec=timeout + CANARY_START_SLACK_SEC)

    return run


def _pid_alive(pid: str) -> bool:
    try:
        os.kill(int(pid), 0)
    except (ValueError, ProcessLookupError):
        return False
    except PermissionError:
        return True
    return True


def _owner_dm_sender(profile: Profile) -> Callable[[str], object]:
    """Posts with the bot token from outside the bot process."""

    def send(text: str) -> None:
        client = web_client(resolver_for(profile).bot_token())
        channel = profile.owner_dm
        if not channel:
            opened = client.conversations_open(users=profile.owner_user_id)
            channel = str((opened.get("channel") or {}).get("id") or "")
        if not channel:
            raise AgentError("소유자 DM 방을 찾지 못했다")
        client.chat_postMessage(channel=channel, text=text)

    return send


def _thread_sender(profile: Profile) -> Callable[[str, str, str], object]:
    """Posts into an existing thread with the bot token, from outside the bot process."""

    def send(channel: str, thread_ts: str, text: str) -> None:
        web_client(resolver_for(profile).bot_token()).chat_postMessage(
            channel=channel, thread_ts=thread_ts, text=text
        )

    return send


def _installed_head() -> tuple[str, bool]:
    """HEAD and dirtiness of the checkout this package runs from."""
    import slack_cli_agent

    package_dir = Path(slack_cli_agent.__file__).resolve().parent
    head = installed_commit(package_dir)
    root = install_root(package_dir)
    dirty = root is not None and head_and_dirty(git_in(root))[1]
    return (head, dirty)


def _admin_sender(profile: Profile) -> Callable[[str], object]:
    """Posts the restart report to audit_channel, then troubleshoot_channel,
    falling back to the owner DM when neither is set or every post fails."""
    owner = _owner_dm_sender(profile)

    def send(text: str) -> None:
        # dict.fromkeys: the same channel in both keys is tried only once.
        for channel in dict.fromkeys((profile.audit_channel, profile.troubleshoot_channel)):
            if not channel:
                continue
            try:
                web_client(resolver_for(profile).bot_token()).chat_postMessage(
                    channel=channel, text=text
                )
                return
            except Exception:  # try the next target so the report is not lost
                logging.getLogger(__name__).exception("재기동 보고 게시 실패 : %s", channel)
        owner(text)

    return send


def _default_supervisor(profile: Profile, args: argparse.Namespace) -> Any:
    import shlex
    import time

    from .config.settings import RuntimeSettings
    from .reliability.supervisor import (
        ApplySupervisor,
        Service,
        active_reviews,
        install_root,
        running_jobs,
    )

    paths = profile.paths
    settings = RuntimeSettings().override(profile.settings_override)
    request, running = paths.apply_requests
    rollback = None
    if args.rollback_command:
        argv = shlex.split(args.rollback_command)

        def rollback() -> bool:
            return _run_rollback(argv)

    check = None
    if args.check_command:
        check_argv = shlex.split(args.check_command)

        def check() -> tuple[bool, str]:
            return _run_check(check_argv)

    supervisor = ApplySupervisor(
        request_path=request,
        running_path=running,
        services=[
            Service(
                f"{profile.launch_label}.{role}",
                paths.pid_file(role),
                paths.boot_record(role),
            )
            for role in ("worker", "ingress")
        ],
        kickstart=_kickstart,
        alive=_pid_alive,
        notify=_admin_sender(profile),
        notify_thread=_thread_sender(profile),
        busy=lambda: active_reviews(paths.database, now=time.time()),
        rollback=rollback,
        check=check,
        install_dir=install_root(Path(__file__).resolve().parent),
        auto_apply=settings.supervisor_auto_apply,
        inflight=lambda: running_jobs(
            paths.database, now=time.time(), stale_sec=settings.heartbeat_stale_sec
        ),
        idle_max_wait_sec=settings.restart_idle_max_wait_sec,
        deploy_target_path=paths.deploy_target,
        canary=_canary_runner(profile, args, settings),
        canary_record_path=paths.post_deploy_canary,
        dev_dir=Path(settings.dev_checkout_dir).expanduser() if settings.dev_checkout_dir else None,
    )
    supervisor.set_patch_notes(build_patch_notes)
    return supervisor


class SuperviseCommand(ProfileAwareCommand):
    """Carries out apply requests from outside any turn's sandbox.

    Runs as its own launchd job, not inside the worker: a kickstart from a
    turn's descendant is refused by
    the sandbox, and the worker can't restart itself while it drains.
    """

    name: ClassVar[str] = "supervise"
    help: ClassVar[str] = "재기동 요청 표식을 집어 봇을 재기동하고 결과를 소유자 DM 으로 알린다"

    def __init__(
        self,
        supervisor_factory: Callable[[Profile, argparse.Namespace], Any] | None = None,
        signal_register: SignalRegister = signal.signal,
    ) -> None:
        self._factory = supervisor_factory or _default_supervisor
        self._signal_register = signal_register

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--once", action="store_true", help="한 번만 확인하고 끝난다")
        parser.add_argument("--interval", type=float, default=5.0, help="확인 간격(초)")
        parser.add_argument(
            "--rollback-command",
            default=None,
            help="재기동 뒤 아무 프로세스도 안 돌 때 실행할 되돌리기 명령. 없으면 되돌리지 않는다",
        )
        parser.add_argument(
            "--check-command",
            default=None,
            help="재기동 전에 실행할 점검 명령(예 pytest). 실패하면 재기동하지 않고 DM 으로 알린다",
        )

    def execute_with_profile(
        self, profile: Profile, args: argparse.Namespace, stdout: TextIO
    ) -> int:
        supervisor = self._factory(profile, args)
        if args.once:
            outcome = supervisor.tick()
            print(f"결과 : {outcome or '할 일 없음'}", file=stdout)
            return 0
        stopping = {"flag": False}

        def stop(signum: int, frame: object) -> None:
            stopping["flag"] = True

        for sig in (signal.SIGTERM, signal.SIGINT):
            self._signal_register(sig, stop)
        supervisor.run_forever(lambda: stopping["flag"], args.interval)
        return 0
